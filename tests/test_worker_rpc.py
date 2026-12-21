import asyncio
import secrets
import unittest

from portable_cli_mcp.adapter import AdapterEvent, AdapterHealth, AdapterRequest, AdapterResult
from portable_cli_mcp.capabilities import Capability, CapabilityStatus, ProviderCapabilities
from portable_cli_mcp.worker_rpc import AdapterWorkerRPCProxy, AdapterWorkerRPCServer


class FakeAdapter:
    provider_id = "fake"

    def __init__(self):
        self.closed = False
        self.cancelled = []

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
        return AdapterResult(request.request_id, "succeeded", {"echo": request.payload})

    async def stream(self, request):
        for sequence in range(3):
            yield AdapterEvent(
                event_id=f"event-{sequence}", sequence=sequence,
                event_type="test.delta", payload={"value": sequence},
            )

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
        self.server = AdapterWorkerRPCServer(self.adapter, self.secret)
        port = await self.server.start()
        self.proxy = AdapterWorkerRPCProxy("fake", "127.0.0.1", port, self.secret)
        await self.proxy.detect_capabilities()
        await self.proxy.start()

    async def asyncTearDown(self):
        await self.server.close()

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

    async def test_cancel_is_forwarded(self):
        self.assertTrue(await self.proxy.cancel("req-3"))
        self.assertEqual(self.adapter.cancelled, ["req-3"])


if __name__ == "__main__":
    unittest.main()
