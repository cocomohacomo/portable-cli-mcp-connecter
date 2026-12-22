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
