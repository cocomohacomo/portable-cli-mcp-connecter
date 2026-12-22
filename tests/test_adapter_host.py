import asyncio
import unittest

from portable_cli_mcp.adapter import (
    AdapterError,
    AdapterEvent,
    AdapterHealth,
    AdapterHost,
    AdapterRequest,
    AdapterResult,
    AdapterUnavailable,
)
from portable_cli_mcp.capabilities import Capability, CapabilityStatus, CapabilityUnavailable, ProviderCapabilities


class FakeAdapter:
    provider_id = "fake"

    def __init__(self, status=CapabilityStatus.AVAILABLE, mismatch=False):
        self.status = status
        self.mismatch = mismatch
        self.closed = False

    async def detect_capabilities(self):
        return ProviderCapabilities(
            provider_id="fake",
            provider_version="1.0",
            adapter_version="test",
            primary_interface="fake-native",
            capabilities=(Capability("session.send", "Send", status=self.status),),
        )

    async def start(self):
        return None

    async def invoke(self, request):
        return AdapterResult("wrong" if self.mismatch else request.request_id, "succeeded")

    async def stream(self, request):
        yield AdapterEvent("e1", 0, "started")
        yield AdapterEvent("e2", 1, "completed")

    async def cancel(self, request_id):
        return True

    async def health(self):
        return AdapterHealth("healthy", True, "1.0")

    async def close(self):
        self.closed = True


class AdapterHostTests(unittest.IsolatedAsyncioTestCase):
    async def test_invoke_requires_detected_available_capability(self):
        host = AdapterHost()
        await host.start_adapter(FakeAdapter(CapabilityStatus.UNKNOWN))
        with self.assertRaises(CapabilityUnavailable):
            await host.invoke("fake", AdapterRequest("r1", "session.send"))
        await host.close()

    async def test_invoke_preserves_request_correlation(self):
        host = AdapterHost()
        await host.start_adapter(FakeAdapter(mismatch=True))
        with self.assertRaises(AdapterError):
            await host.invoke("fake", AdapterRequest("r1", "session.send"))
        await host.close()

    async def test_stream_enforces_monotonic_sequence(self):
        host = AdapterHost()
        await host.start_adapter(FakeAdapter())
        events = [event async for event in host.stream("fake", AdapterRequest("r1", "session.send"))]
        self.assertEqual([event.sequence for event in events], [0, 1])
        await host.close()

    async def test_failed_start_closes_partial_adapter(self):
        class BrokenAdapter(FakeAdapter):
            async def start(self):
                raise RuntimeError("startup failed")

        host = AdapterHost()
        adapter = BrokenAdapter()
        with self.assertRaises(RuntimeError):
            await host.start_adapter(adapter)
        self.assertTrue(adapter.closed)
        self.assertEqual(host.capabilities.list_providers(), ())

    async def test_closed_host_rejects_new_adapter(self):
        host = AdapterHost()
        await host.close()
        with self.assertRaises(AdapterUnavailable):
            await host.start_adapter(FakeAdapter())


    async def test_invoke_timeout_is_enforced(self):
        class SlowAdapter(FakeAdapter):
            async def invoke(self, request):
                await asyncio.sleep(0.2)
                return await super().invoke(request)

        host = AdapterHost()
        await host.start_adapter(SlowAdapter())
        with self.assertRaises(TimeoutError):
            await host.invoke("fake", AdapterRequest("r-timeout", "session.send", timeout_seconds=0.05))
        await host.close()

    async def test_close_waits_for_active_invocation(self):
        entered = asyncio.Event()
        release = asyncio.Event()

        class BlockingAdapter(FakeAdapter):
            async def invoke(self, request):
                entered.set()
                await release.wait()
                return await super().invoke(request)

        host = AdapterHost()
        adapter = BlockingAdapter()
        await host.start_adapter(adapter)
        invocation = asyncio.create_task(host.invoke("fake", AdapterRequest("r-close", "session.send")))
        await entered.wait()
        closing = asyncio.create_task(host.close())
        await asyncio.sleep(0.01)
        self.assertFalse(closing.done())
        release.set()
        await invocation
        await closing
        self.assertTrue(adapter.closed)

    async def test_close_unregisters_provider(self):
        host = AdapterHost()
        adapter = FakeAdapter()
        await host.start_adapter(adapter)
        await host.close()
        self.assertTrue(adapter.closed)
        self.assertEqual(host.capabilities.list_providers(), ())


    async def test_successful_invoke_records_operation_evidence(self):
        host = AdapterHost()
        await host.start_adapter(FakeAdapter())
        await host.invoke("fake", AdapterRequest("r-evidence", "session.send"))
        capability = host.capabilities.resolve("fake", "session.send")
        self.assertIn(
            "runtime-success:invoke:session.send:request_id=r-evidence",
            capability.evidence,
        )
        await host.close()

    async def test_completed_stream_records_operation_evidence(self):
        host = AdapterHost()
        await host.start_adapter(FakeAdapter())
        events = [event async for event in host.stream(
            "fake", AdapterRequest("r-stream-evidence", "session.send")
        )]
        self.assertEqual(events[-1].event_type, "completed")
        capability = host.capabilities.resolve("fake", "session.send")
        self.assertIn(
            "runtime-success:stream:session.send:request_id=r-stream-evidence",
            capability.evidence,
        )
        await host.close()

    async def test_evidence_store_failure_does_not_fail_completed_invoke(self):
        class FailAfterStartupStore:
            def __init__(self):
                self.calls = 0

            def save_capability_manifest(self, manifest):
                self.calls += 1
                if self.calls > 1:
                    raise OSError("disk unavailable")

        host = AdapterHost(store=FailAfterStartupStore())
        await host.start_adapter(FakeAdapter())
        result = await host.invoke("fake", AdapterRequest("r-store-failure", "session.send"))
        self.assertEqual(result.status, "succeeded")
        self.assertIn(
            "runtime-success:invoke:session.send:request_id=r-store-failure",
            host.capabilities.resolve("fake", "session.send").evidence,
        )
        await host.close()


if __name__ == "__main__":
    unittest.main()
