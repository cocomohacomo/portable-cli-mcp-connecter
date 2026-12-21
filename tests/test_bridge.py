import asyncio
import tempfile
import unittest
from pathlib import Path

from portable_cli_mcp.adapter import AdapterEvent, AdapterHealth, AdapterHost, AdapterRequest, AdapterResult, AdapterUnavailable
from portable_cli_mcp.bridge import SessionEventBridge
from portable_cli_mcp.capabilities import Capability, CapabilityStatus, ProviderCapabilities
from portable_cli_mcp.store import StateStore
from portable_cli_mcp.ipc import IPCError


class FakeAdapter:
    provider_id = "fake"

    def __init__(self, *, fail=False, cancel_result=True):
        self.calls = 0
        self.fail = fail
        self.cancel_result = cancel_result
        self.stream_calls = 0

    async def detect_capabilities(self):
        return ProviderCapabilities(
            "fake", "1.0", "test", "fake",
            (Capability("session.send", "Send", status=CapabilityStatus.AVAILABLE),),
        )

    async def start(self):
        return None

    async def invoke(self, request):
        self.calls += 1
        if self.fail:
            raise RuntimeError("provider failure")
        return AdapterResult(request.request_id, "completed", {"text": "ok"}, "provider-session")

    async def stream(self, request):
        self.stream_calls += 1
        yield AdapterEvent("provider-event-1", 0, "message.delta", {"text": "a"})
        yield AdapterEvent("provider-event-2", 1, "message.completed", {"text": "ab"})

    async def cancel(self, request_id):
        return self.cancel_result

    async def health(self):
        return AdapterHealth("healthy", True, "1.0")

    async def close(self):
        return None


class SessionEventBridgeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = StateStore(Path(self.tmp.name) / "state.sqlite3")
        self.adapter = FakeAdapter()
        self.host = AdapterHost(store=self.store)
        await self.host.start_adapter(self.adapter)
        self.bridge = SessionEventBridge(self.store, self.host)

    async def asyncTearDown(self):
        await self.host.close()
        self.tmp.cleanup()

    async def test_execute_persists_result_and_never_reexecutes_duplicate(self):
        request = AdapterRequest("req-1", "session.send", {"prompt": "hello"})
        run, result, created = await self.bridge.execute("fake", request)
        self.assertTrue(created)
        self.assertEqual(run["state"], "succeeded")
        self.assertEqual(result.payload["text"], "ok")
        self.assertEqual(run["provider_session_id"], "provider-session")
        duplicate, duplicate_result, created_again = await self.bridge.execute("fake", request)
        self.assertFalse(created_again)
        self.assertIsNone(duplicate_result)
        self.assertEqual(duplicate["run_id"], run["run_id"])
        self.assertEqual(self.adapter.calls, 1)
        self.assertTrue(any(e["event_type"] == "adapter.result" for e in self.store.get_events(run["run_id"])))

    async def test_stream_events_are_durable_and_ordered(self):
        request = AdapterRequest("req-stream", "session.send", {"prompt": "x"})
        events = [event async for event in self.bridge.stream("fake", request)]
        run = self.store.get_run(self._run_id("req-stream"))
        self.assertEqual(run["state"], "succeeded")
        durable = self.store.get_events(run["run_id"])
        streamed = [event for event in durable
                    if event["event_type"] in ("message.delta", "message.completed")]
        self.assertEqual([event["sequence"] for event in events],
                         [event["sequence"] for event in streamed])
        self.assertEqual([event["event_type"] for event in events],
                         ["message.delta", "message.completed"])
        self.assertEqual(events[0]["payload"]["payload"], {"text": "a"})
        self.assertEqual(events[1]["payload"]["payload"], {"text": "ab"})
        self.assertTrue(all("payload_json" not in event for event in events))
        self.assertLess(events[0]["sequence"], events[1]["sequence"])

        replayed = [event async for event in self.bridge.stream("fake", request)]
        self.assertEqual([event["event_id"] for event in replayed],
                         [event["event_id"] for event in events])
        self.assertEqual([event["payload"] for event in replayed],
                         [event["payload"] for event in events])
        self.assertEqual(self.adapter.stream_calls, 1)

    async def test_capability_manifest_is_persisted_on_adapter_start(self):
        latest = self.store.get_capability_manifest("fake")
        self.assertIsNotNone(latest)
        self.assertEqual(latest["snapshot"]["provider_id"], "fake")

    async def test_provider_error_is_recorded_without_leaking_error_text(self):
        await self.host.close()
        self.adapter = FakeAdapter(fail=True)
        self.host = AdapterHost(store=self.store)
        await self.host.start_adapter(self.adapter)
        self.bridge = SessionEventBridge(self.store, self.host)
        with self.assertRaises(RuntimeError):
            await self.bridge.execute("fake", AdapterRequest("req-fail", "session.send", {}))
        run = self.store.get_run(self._run_id("req-fail"))
        self.assertEqual(run["state"], "failed")
        self.assertEqual(run["error_code"], "RuntimeError")


    async def test_provider_timeout_is_recorded_as_unknown_not_failed(self):
        await self.host.close()

        class SlowAdapter(FakeAdapter):
            async def invoke(self, request):
                await asyncio.sleep(0.2)
                return await super().invoke(request)

        self.host = AdapterHost(store=self.store)
        await self.host.start_adapter(SlowAdapter())
        self.bridge = SessionEventBridge(self.store, self.host)
        with self.assertRaises(TimeoutError):
            await self.bridge.execute(
                "fake", AdapterRequest("req-timeout", "session.send", {}, timeout_seconds=0.05)
            )
        run = self.store.get_run(self._run_id("req-timeout"))
        self.assertEqual(run["state"], "unknown")
        self.assertEqual(run["error_code"], "provider_timeout_outcome_unknown")


    async def test_worker_ipc_failure_is_unknown_not_failed(self):
        await self.host.close()

        class DisconnectedAdapter(FakeAdapter):
            async def invoke(self, request):
                self.calls += 1
                raise IPCError("worker connection lost")

        adapter = DisconnectedAdapter()
        self.host = AdapterHost(store=self.store)
        await self.host.start_adapter(adapter)
        self.bridge = SessionEventBridge(self.store, self.host)
        with self.assertRaises(IPCError):
            await self.bridge.execute(
                "fake", AdapterRequest("req-worker-disconnect", "session.send", {})
            )
        run = self.store.get_run(self._run_id("req-worker-disconnect"))
        self.assertEqual(run["state"], "unknown")
        self.assertEqual(run["error_code"], "worker_ipc_outcome_unknown")

    async def test_unconfirmed_cancel_becomes_unknown(self):
        await self.host.close()
        self.adapter = FakeAdapter(cancel_result=False)
        self.host = AdapterHost(store=self.store)
        await self.host.start_adapter(self.adapter)
        self.bridge = SessionEventBridge(self.store, self.host)
        run, _ = self.store.create_run("req-cancel", "fake", {
            "operation": "session.send", "payload": {}, "session_id": None,
            "deadline": None, "idempotency_key": None,
        })
        self.store.transition(run["run_id"], "persisted")
        self.store.transition(run["run_id"], "starting")
        self.store.transition(run["run_id"], "running")
        cancelled = await self.bridge.cancel("fake", "req-cancel")
        self.assertEqual(cancelled["state"], "unknown")
        self.assertEqual(cancelled["error_code"], "cancellation_unconfirmed")


    async def test_confirmed_cancel_wins_race_with_late_provider_result(self):
        await self.host.close()
        started = asyncio.Event()
        release = asyncio.Event()

        class BlockingAdapter(FakeAdapter):
            async def invoke(self, request):
                started.set()
                await release.wait()
                return await super().invoke(request)

            async def cancel(self, request_id):
                release.set()
                return True

        self.host = AdapterHost(store=self.store)
        await self.host.start_adapter(BlockingAdapter())
        self.bridge = SessionEventBridge(self.store, self.host)
        request = AdapterRequest("req-cancel-race", "session.send", {})
        execution = asyncio.create_task(self.bridge.execute("fake", request))
        await started.wait()
        cancelled = await self.bridge.cancel("fake", "req-cancel-race")
        final, result, created = await execution
        self.assertEqual(cancelled["state"], "cancelled")
        self.assertEqual(final["state"], "cancelled")
        self.assertIsNotNone(result)
        self.assertTrue(created)


    async def test_cancelled_queued_request_never_starts_after_slot_opens(self):
        await self.host.close()
        started = asyncio.Event()
        release = asyncio.Event()

        class QueuedAdapter(FakeAdapter):
            def __init__(self):
                super().__init__()
                self.started_requests = []

            async def invoke(self, request):
                self.started_requests.append(request.request_id)
                if request.request_id == "req-first":
                    started.set()
                    await release.wait()
                return await super().invoke(request)

        adapter = QueuedAdapter()
        self.host = AdapterHost(store=self.store, max_concurrency=1)
        await self.host.start_adapter(adapter)
        self.bridge = SessionEventBridge(self.store, self.host)
        first = asyncio.create_task(self.bridge.execute(
            "fake", AdapterRequest("req-first", "session.send", {})
        ))
        await started.wait()
        queued = asyncio.create_task(self.bridge.execute(
            "fake", AdapterRequest("req-queued", "session.send", {})
        ))
        await asyncio.sleep(0.01)
        cancelled = await self.bridge.cancel("fake", "req-queued")
        self.assertEqual(cancelled["state"], "cancelled")
        release.set()
        await first
        with self.assertRaises(AdapterUnavailable):
            await queued
        self.assertEqual(adapter.started_requests, ["req-first"])
        self.assertEqual(self.store.get_run(self._run_id("req-queued"))["state"], "cancelled")

    def _run_id(self, request_id):
        with self.store._connection() as db:
            row = db.execute("SELECT run_id FROM runs WHERE request_id=?", (request_id,)).fetchone()
        return row["run_id"]


if __name__ == "__main__":
    unittest.main()
