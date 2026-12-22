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

    async def test_successful_invoke_records_operation_level_evidence(self):
        host = AdapterHost()
        await host.start_adapter(FakeAdapter())
        await host.invoke("fake", AdapterRequest("r-evidence", "session.send"))
        capability = host.capabilities.resolve("fake", "session.send")
        self.assertTrue(any(
            "behavioral-verification:invoke:session.send:request_id=r-evidence" in item
            for item in capability.evidence
        ))
        await host.close()

    async def test_non_successful_invoke_does_not_record_success_evidence(self):
        class RejectedAdapter(FakeAdapter):
            async def invoke(self, request):
                return AdapterResult(request.request_id, "failed")

        host = AdapterHost()
        await host.start_adapter(RejectedAdapter())
        await host.invoke("fake", AdapterRequest("r-failed", "session.send"))
        capability = host.capabilities.resolve("fake", "session.send")
        self.assertFalse(any("behavioral-verification:invoke:" in item for item in capability.evidence))
        await host.close()

    async def test_completed_stream_records_operation_level_evidence(self):
        host = AdapterHost()
        await host.start_adapter(FakeAdapter())
        events = [event async for event in host.stream(
            "fake", AdapterRequest("r-stream-evidence", "session.send")
        )]
        self.assertEqual(len(events), 2)
        capability = host.capabilities.resolve("fake", "session.send")
        self.assertTrue(any(
            "behavioral-verification:stream:session.send:request_id=r-stream-evidence" in item
            for item in capability.evidence
        ))
        await host.close()

    async def test_stream_without_explicit_completion_does_not_record_success(self):
        class IncompleteAdapter(FakeAdapter):
            async def stream(self, request):
                yield AdapterEvent("e1", 0, "started")
                yield AdapterEvent("e2", 1, "failed")

        host = AdapterHost()
        await host.start_adapter(IncompleteAdapter())
        _ = [event async for event in host.stream(
            "fake", AdapterRequest("r-stream-incomplete", "session.send")
        )]
        capability = host.capabilities.resolve("fake", "session.send")
        self.assertFalse(any("behavioral-verification:stream:" in item for item in capability.evidence))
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


if __name__ == "__main__":
    unittest.main()
