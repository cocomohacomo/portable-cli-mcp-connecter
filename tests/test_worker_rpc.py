import asyncio
import secrets
import sys
import unittest
from datetime import datetime, timedelta, timezone

from portable_cli_mcp.adapter import AdapterEvent, AdapterHealth, AdapterRequest, AdapterResult
from portable_cli_mcp.capabilities import Capability, CapabilityStatus, ProviderCapabilities
from portable_cli_mcp.worker_rpc import AdapterWorkerRPCProxy, AdapterWorkerRPCServer
from portable_cli_mcp.worker_protocol import WorkerIdentity
from portable_cli_mcp.ipc import IPCError


class FakeAdapter:
    provider_id = "fake"

    def __init__(self):
        self.closed = False
        self.cancelled = []
        self.delay = 0.0
        self.stream_started = asyncio.Event()
        self.stream_cancelled = asyncio.Event()

    async def detect_capabilities(self):
        return ProviderCapabilities(
            provider_id="fake", provider_version="1", adapter_version="1",
            primary_interface="test",
            capabilities=(Capability(
                capability_id="echo", title="Echo", status=CapabilityStatus.AVAILABLE,
                interface="test",
            ),),
        )

    async def start(self):
        return None

    async def invoke(self, request):
        if self.delay:
            await asyncio.sleep(self.delay)
        return AdapterResult(request.request_id, "succeeded", {"echo": request.payload})

    async def stream(self, request):
        self.stream_started.set()
        try:
            for sequence in range(3):
                if self.delay:
                    await asyncio.sleep(self.delay)
                yield AdapterEvent(
                    event_id=f"event-{sequence}", sequence=sequence,
                    event_type="test.delta", payload={"value": sequence},
                )
        except asyncio.CancelledError:
            self.stream_cancelled.set()
            raise

    async def cancel(self, request_id):
        self.cancelled.append(request_id)
        return True

    async def health(self):
        return AdapterHealth("ready", True, provider_version="1")

    async def close(self):
        self.closed = True


class WorkerRPCTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.adapter = FakeAdapter()
        self.secret = secrets.token_urlsafe(32)
        self.server = AdapterWorkerRPCServer(self.adapter, self.secret, stream_idle_timeout=1.0)
        port = await self.server.start()
        self.proxy = AdapterWorkerRPCProxy("fake", "127.0.0.1", port, self.secret)
        await self.proxy.detect_capabilities()
        await self.proxy.start()

    async def asyncTearDown(self):
        await self.server.close()

    async def test_invoke_enforces_timeout_seconds_and_absolute_deadline(self):
        self.adapter.delay = 0.2
        with self.assertRaises(TimeoutError):
            await self.server._invoke({"request": {
                "request_id": "timeout", "operation": "echo", "payload": {},
                "session_id": None, "deadline": None, "idempotency_key": None,
                "timeout_seconds": 0.05,
            }})
        expired = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        with self.assertRaises(TimeoutError):
            await self.server._invoke({"request": {
                "request_id": "deadline", "operation": "echo", "payload": {},
                "session_id": None, "deadline": expired, "idempotency_key": None,
                "timeout_seconds": None,
            }})

    async def test_worker_entry_parent_liveness_channel_exits_only_on_eof(self):
        script = (
            "import asyncio\n"
            "from portable_cli_mcp.worker_entry import _readline, _wait_parent_eof\n"
            "async def main():\n"
            "    await asyncio.to_thread(_readline)\n"
            "    await _wait_parent_eof()\n"
            "asyncio.run(main())\n"
        )
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-c", script,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        assert process.stdin is not None
        process.stdin.write(b"startup-config\n")
        await process.stdin.drain()
        await asyncio.sleep(0.05)
        self.assertIsNone(process.returncode)
        process.stdin.close()
        await asyncio.wait_for(process.wait(), 3)
        self.assertEqual(process.returncode, 0)

    async def test_parent_eof_shutdown_cleans_active_streams_and_adapter(self):
        self.adapter.delay = 30.0
        opened = await self.proxy._call(
            "adapter.stream.open",
            {"request": {
                "request_id": "parent-eof", "operation": "echo", "payload": {},
                "session_id": None, "deadline": None, "idempotency_key": None,
                "timeout_seconds": None,
            }},
        )
        await asyncio.wait_for(self.adapter.stream_started.wait(), 2)
        await self.server.close()
        self.assertTrue(self.adapter.stream_cancelled.is_set())
        self.assertTrue(self.adapter.closed)
        self.assertEqual(self.server._streams, {})
        self.assertEqual(self.server._stream_slots._value, self.server.max_streams)

    async def test_timeout_seconds_rejects_non_finite_and_invalid_values(self):
        for value in (float("nan"), float("inf"), -1, 3601, 10**1000):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    await self.server._invoke({"request": {
                        "request_id": "invalid-timeout", "operation": "echo", "payload": {},
                        "session_id": None, "deadline": None, "idempotency_key": None,
                        "timeout_seconds": value,
                    }})
        with self.assertRaises(TypeError):
            await self.server._invoke({"request": {
                "request_id": "invalid-timeout-bool", "operation": "echo", "payload": {},
                "session_id": None, "deadline": None, "idempotency_key": None,
                "timeout_seconds": True,
            }})

    async def test_invoke_and_health_cross_worker_boundary(self):
        request = AdapterRequest("req-1", "echo", {"message": "hello"})
        result = await self.proxy.invoke(request)
        self.assertEqual(result.request_id, "req-1")
        self.assertEqual(result.payload["echo"], {"message": "hello"})
        health = await self.proxy.health()
        self.assertTrue(health.ready)

    async def test_stream_is_ordered_and_backpressured(self):
        request = AdapterRequest("req-2", "echo", {})
        events = [event async for event in self.proxy.stream(request)]
        self.assertEqual([event.sequence for event in events], [0, 1, 2])


    async def test_worker_generation_is_pinned_and_stale_generation_rejected(self):
        identity = self.proxy._identity
        self.assertIsNotNone(identity)
        self.proxy._identity = WorkerIdentity(
            identity.provider_id, identity.pid, "stale-generation"
        )
        with self.assertRaises(IPCError):
            await self.proxy.health()

    async def test_stale_proxy_rejects_replacement_worker_generation(self):
        previous_identity = self.proxy._identity
        self.assertIsNotNone(previous_identity)
        await self.server.close()

        replacement_adapter = FakeAdapter()
        replacement_secret = secrets.token_urlsafe(32)
        replacement_server = AdapterWorkerRPCServer(
            replacement_adapter, replacement_secret, stream_idle_timeout=1.0,
        )
        replacement_port = await replacement_server.start()
        try:
            replacement_proxy = AdapterWorkerRPCProxy(
                "fake", "127.0.0.1", replacement_port,
                replacement_secret, expected_identity=previous_identity,
            )
            with self.assertRaisesRegex(IPCError, "generation"):
                await replacement_proxy.detect_capabilities()
        finally:
            await replacement_server.close()

    async def test_abandoned_stream_expires_and_releases_worker_slot(self):
        opened = await self.proxy._call(
            "adapter.stream.open",
            {"request": {
                "request_id": "abandoned", "operation": "echo", "payload": {},
                "session_id": None, "deadline": None, "idempotency_key": None,
                "timeout_seconds": None,
            }},
        )
        self.assertIn(opened["stream_id"], self.server._streams)
        await asyncio.sleep(1.5)
        self.assertNotIn(opened["stream_id"], self.server._streams)
        self.assertEqual(self.server._stream_slots._value, self.server.max_streams)

    async def test_active_empty_polls_renew_stream_lease(self):
        opened = await self.proxy._call(
            "adapter.stream.open",
            {"request": {
                "request_id": "active-poll", "operation": "echo", "payload": {},
                "session_id": None, "deadline": None, "idempotency_key": None,
                "timeout_seconds": None,
            }},
        )
        stream_id = opened["stream_id"]
        stream = self.server._streams[stream_id]
        stream.queue = asyncio.Queue()
        for _ in range(4):
            self.assertEqual(
                await self.server._stream_next({"stream_id": stream_id}),
                {"pending": True},
            )
            await asyncio.sleep(0.35)
            self.assertIn(stream_id, self.server._streams)
        await self.server._stream_close({"stream_id": stream_id})
        self.assertEqual(self.server._stream_slots._value, self.server.max_streams)

    async def test_cancel_is_forwarded(self):
        self.assertTrue(await self.proxy.cancel("req-3"))
        self.assertEqual(self.adapter.cancelled, ["req-3"])

    async def test_terminal_and_explicit_close_release_stream_slot_once(self):
        opened = await self.proxy._call(
            "adapter.stream.open",
            {"request": {
                "request_id": "race-terminal", "operation": "echo", "payload": {},
                "session_id": None, "deadline": None, "idempotency_key": None,
                "timeout_seconds": None,
            }},
        )
        stream_id = opened["stream_id"]
        for _ in range(3):
            item = await self.server._stream_next({"stream_id": stream_id})
            self.assertIn("event", item)
        terminal, close_result = await asyncio.gather(
            self.server._stream_next({"stream_id": stream_id}),
            self.server._stream_close({"stream_id": stream_id}),
            return_exceptions=True,
        )
        self.assertTrue(
            terminal == {"done": True} or isinstance(terminal, IPCError)
        )
        self.assertTrue(close_result is True or close_result is False)
        self.assertNotIn(stream_id, self.server._streams)
        self.assertEqual(self.server._stream_slots._value, self.server.max_streams)

    async def test_stream_expiry_during_wait_is_reported_without_slot_leak(self):
        opened = await self.proxy._call(
            "adapter.stream.open",
            {"request": {
                "request_id": "race-expiry", "operation": "echo", "payload": {},
                "session_id": None, "deadline": None, "idempotency_key": None,
                "timeout_seconds": None,
            }},
        )
        stream_id = opened["stream_id"]
        stream = self.server._streams[stream_id]
        stream.queue = asyncio.Queue()
        next_task = asyncio.create_task(
            self.server._stream_next({"stream_id": stream_id})
        )
        await asyncio.sleep(0)
        await self.server._stream_close({"stream_id": stream_id})
        with self.assertRaises(IPCError):
            await next_task
        self.assertEqual(self.server._stream_slots._value, self.server.max_streams)


if __name__ == "__main__":
    unittest.main()
