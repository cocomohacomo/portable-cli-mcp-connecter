"""P0 acceptance tests: adversarial HTTP framing and sustained worker RPC load."""
from __future__ import annotations

import asyncio
import secrets
import unittest
from collections import Counter

from portable_cli_mcp.adapter import (
    AdapterEvent, AdapterHealth, AdapterRequest, AdapterResult,
)
from portable_cli_mcp.capabilities import Capability, CapabilityStatus, ProviderCapabilities
from portable_cli_mcp.http_transport import (
    _mcp_header_parameters, _read_http_body, _validate_mcp_parameter_headers,
)
from portable_cli_mcp.worker_rpc import AdapterWorkerRPCProxy, AdapterWorkerRPCServer


class LoadAdapter:
    provider_id = "load-test"

    def __init__(self):
        self.active = 0
        self.max_active = 0
        self.completed = 0
        self.closed = False

    async def detect_capabilities(self):
        return ProviderCapabilities(
            provider_id=self.provider_id, provider_version="test", adapter_version="test",
            primary_interface="synthetic",
            capabilities=(Capability(
                capability_id="echo", title="Echo", status=CapabilityStatus.AVAILABLE,
                interface="synthetic",
            ),),
        )

    async def start(self):
        return None

    async def invoke(self, request):
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            await asyncio.sleep(0.002)
            self.completed += 1
            return AdapterResult(request.request_id, "succeeded", {"ordinal": self.completed})
        finally:
            self.active -= 1

    async def stream(self, request):
        for index in range(3):
            await asyncio.sleep(0)
            yield AdapterEvent(
                event_id=f"{request.request_id}-{index}", sequence=index,
                event_type="load.delta", payload={"index": index},
            )

    async def cancel(self, request_id):
        return True

    async def health(self):
        return AdapterHealth("ready", True, provider_version="test")

    async def close(self):
        self.closed = True


class P0WorkerLoadTests(unittest.IsolatedAsyncioTestCase):
    async def test_sustained_concurrent_rpc_load_has_no_lost_or_duplicate_results(self):
        adapter = LoadAdapter()
        secret = secrets.token_urlsafe(32)
        server = AdapterWorkerRPCServer(adapter, secret, max_streams=8, stream_queue_size=4)
        port = await server.start()
        proxy = AdapterWorkerRPCProxy(adapter.provider_id, "127.0.0.1", port, secret)
        try:
            await proxy.detect_capabilities()
            await proxy.start()
            requests = [
                AdapterRequest(f"load-{index}", "echo", {"index": index})
                for index in range(512)
            ]
            gate = asyncio.Semaphore(32)

            async def invoke_bounded(request):
                async with gate:
                    return await proxy.invoke(request)

            results = await asyncio.gather(*(invoke_bounded(request) for request in requests))
            self.assertEqual(len(results), 512)
            self.assertEqual(
                Counter(item.request_id for item in results),
                Counter(item.request_id for item in requests),
            )
            self.assertTrue(all(item.status == "succeeded" for item in results))
            self.assertEqual(adapter.completed, 512)
            self.assertEqual(adapter.active, 0)
            self.assertGreaterEqual(adapter.max_active, 2)
            self.assertTrue((await proxy.health()).ready)
        finally:
            await server.close()
        self.assertTrue(adapter.closed)

    async def test_stream_admission_is_bounded_and_slot_is_reusable(self):
        adapter = LoadAdapter()
        secret = secrets.token_urlsafe(32)
        server = AdapterWorkerRPCServer(
            adapter, secret, max_streams=2, stream_queue_size=2, stream_idle_timeout=2,
        )
        port = await server.start()
        proxy = AdapterWorkerRPCProxy(adapter.provider_id, "127.0.0.1", port, secret)
        try:
            await proxy.detect_capabilities()
            await proxy.start()
            first = await proxy._call("adapter.stream.open", {"request": {
                "request_id": "slot-1", "operation": "echo", "payload": {},
                "session_id": None, "deadline": None, "idempotency_key": None,
                "timeout_seconds": None,
            }})
            second = await proxy._call("adapter.stream.open", {"request": {
                "request_id": "slot-2", "operation": "echo", "payload": {},
                "session_id": None, "deadline": None, "idempotency_key": None,
                "timeout_seconds": None,
            }})
            blocked = asyncio.create_task(proxy._call("adapter.stream.open", {"request": {
                "request_id": "slot-3", "operation": "echo", "payload": {},
                "session_id": None, "deadline": None, "idempotency_key": None,
                "timeout_seconds": None,
            }}))
            await asyncio.sleep(0.05)
            self.assertFalse(blocked.done(), "third stream bypassed the configured admission bound")
            await proxy._call("adapter.stream.close", {"stream_id": first["stream_id"]})
            third = await asyncio.wait_for(blocked, timeout=2)
            self.assertIn(third["stream_id"], server._streams)
            await proxy._call("adapter.stream.close", {"stream_id": second["stream_id"]})
            await proxy._call("adapter.stream.close", {"stream_id": third["stream_id"]})
            self.assertEqual(len(server._streams), 0)
            self.assertEqual(server._stream_slots._value, 2)
        finally:
            await server.close()
        self.assertTrue(adapter.closed)

    async def test_worker_rpc_soak_preserves_results_and_health(self):
        metrics = await run_worker_rpc_soak(duration_seconds=6.0, concurrency=8)
        self.assertGreater(metrics["completed_requests"], 0)
        self.assertGreater(metrics["health_probes"], 1)
        self.assertEqual(metrics["active_after_soak"], 0)
        self.assertTrue(metrics["all_request_ids_unique"])


async def run_worker_rpc_soak(duration_seconds: float, concurrency: int) -> dict:
    """Run an authenticated synthetic-worker soak and return bounded metrics."""
    import statistics
    import time

    if not 0.5 <= duration_seconds <= 3600:
        raise ValueError("duration_seconds must be between 0.5 and 3600")
    if not 1 <= concurrency <= 32:
        raise ValueError("concurrency must be between 1 and 32")

    adapter = LoadAdapter()
    secret = secrets.token_urlsafe(32)
    server = AdapterWorkerRPCServer(adapter, secret, max_streams=8, stream_queue_size=4)
    port = await server.start()
    proxy = AdapterWorkerRPCProxy(adapter.provider_id, "127.0.0.1", port, secret)
    latencies: list[float] = []
    request_ids: set[str] = set()
    sequence = 0
    health_probes = 0
    started = time.monotonic()
    deadline = started + duration_seconds
    stop_health = asyncio.Event()

    async def invoke_loop():
        nonlocal sequence
        while time.monotonic() < deadline:
            sequence += 1
            request_id = f"soak-{sequence}"
            if request_id in request_ids:
                raise AssertionError("duplicate request id generated")
            request_ids.add(request_id)
            request = AdapterRequest(request_id, "echo", {"sequence": sequence})
            call_started = time.perf_counter()
            result = await proxy.invoke(request)
            latencies.append(time.perf_counter() - call_started)
            if result.request_id != request_id or result.status != "succeeded":
                raise AssertionError(f"invalid RPC result for {request_id}")

    async def health_loop():
        nonlocal health_probes
        while not stop_health.is_set():
            health = await proxy.health()
            if not health.ready:
                raise AssertionError("worker health became not-ready during soak")
            health_probes += 1
            try:
                await asyncio.wait_for(stop_health.wait(), timeout=1.0)
            except TimeoutError:
                pass

    try:
        await proxy.detect_capabilities()
        await proxy.start()
        health_task = asyncio.create_task(health_loop())
        workers = [asyncio.create_task(invoke_loop()) for _ in range(concurrency)]
        try:
            await asyncio.wait_for(
                asyncio.gather(*workers), timeout=duration_seconds + 30,
            )
        except BaseException:
            for worker in workers:
                if not worker.done():
                    worker.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
            raise
        finally:
            stop_health.set()
            await asyncio.gather(health_task, return_exceptions=False)

        final_health = await proxy.health()
        elapsed = time.monotonic() - started
        if not final_health.ready:
            raise AssertionError("worker did not remain healthy after soak")
        if not latencies:
            raise AssertionError("soak completed no RPC calls")
        if adapter.completed != len(request_ids):
            raise AssertionError("worker completion count differs from unique request count")
        if adapter.active != 0:
            raise AssertionError("worker retained active invocations after soak")
        ordered = sorted(latencies)

        def percentile(value: float) -> float:
            index = min(len(ordered) - 1, int((len(ordered) - 1) * value))
            return ordered[index] * 1000

        return {
            "duration_seconds": round(elapsed, 3),
            "concurrency": concurrency,
            "completed_requests": len(request_ids),
            "requests_per_second": round(len(request_ids) / elapsed, 2),
            "latency_ms_p50": round(statistics.median(ordered) * 1000, 3),
            "latency_ms_p95": round(percentile(0.95), 3),
            "latency_ms_p99": round(percentile(0.99), 3),
            "health_probes": health_probes,
            "max_adapter_concurrency": adapter.max_active,
            "active_after_soak": adapter.active,
            "all_request_ids_unique": len(request_ids) == len(set(request_ids)),
        }
    finally:
        stop_health.set()
        await server.close()


class P0HTTPAdversarialTests(unittest.IsolatedAsyncioTestCase):
    async def _read(self, raw: bytes, headers: dict[str, str], limit: int = 1024):
        reader = asyncio.StreamReader()
        reader.feed_data(raw)
        reader.feed_eof()
        return await _read_http_body(reader, headers, limit)

    async def test_rejects_ambiguous_transfer_encoding_and_content_length(self):
        with self.assertRaises(ValueError):
            await self._read(b"0\r\n\r\n", {
                "transfer-encoding": "chunked", "content-length": "0",
            })

    async def test_rejects_malformed_chunk_size_and_terminator(self):
        with self.assertRaises(ValueError):
            await self._read(b"not-hex\r\n", {"transfer-encoding": "chunked"})
        with self.assertRaises(ValueError):
            await self._read(b"1\r\naX0\r\n\r\n", {"transfer-encoding": "chunked"})

    async def test_rejects_chunked_body_over_limit_and_invalid_trailer(self):
        with self.assertRaises(OverflowError):
            await self._read(b"401\r\n" + b"x" * 1025, {"transfer-encoding": "chunked"})
        with self.assertRaises(ValueError):
            await self._read(b"0\r\ninvalid-trailer\r\n\r\n", {"transfer-encoding": "chunked"})

    def test_rejects_header_annotations_outside_object_properties(self):
        invalid = {
            "type": "object",
            "properties": {
                "items": {
                    "type": "array",
                    "items": {"type": "string", "x-mcp-header": "Unsafe"},
                },
            },
        }
        with self.assertRaises(ValueError):
            _mcp_header_parameters(invalid)

    def test_rejects_duplicate_header_names_case_insensitively(self):
        invalid = {
            "type": "object",
            "properties": {
                "first": {"type": "string", "x-mcp-header": "X-Region"},
                "second": {"type": "string", "x-mcp-header": "x-region"},
            },
        }
        with self.assertRaises(ValueError):
            _mcp_header_parameters(invalid)

    def test_rejects_unexpected_or_mismatched_header_values(self):
        schema = {
            "type": "object",
            "properties": {"region": {"type": "string", "x-mcp-header": "Region"}},
        }
        with self.assertRaises(ValueError):
            _validate_mcp_parameter_headers(schema, {}, {"mcp-param-region": "west"})
        with self.assertRaises(ValueError):
            _validate_mcp_parameter_headers(
                schema, {"region": "east"}, {"mcp-param-region": "west"}
            )
        with self.assertRaises(ValueError):
            _validate_mcp_parameter_headers(
                schema, {"region": "east"}, {"mcp-param-region": "=?base64?%%%?="}
            )


if __name__ == "__main__":
    unittest.main()
