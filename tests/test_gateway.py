import asyncio
import tempfile
import unittest
from pathlib import Path

from portable_cli_mcp.adapter import AdapterEvent, AdapterHealth, AdapterHost, AdapterRequest, AdapterResult
from portable_cli_mcp.bridge import SessionEventBridge
from portable_cli_mcp.capabilities import Capability, CapabilityRegistry, CapabilityStatus, ProviderCapabilities
from portable_cli_mcp.gateway import MAX_ACTIVE_RUNS, GatewayAuthorizationError, MCPGatewayService
from portable_cli_mcp.security import ApprovalBroker
from portable_cli_mcp.store import IdempotencyConflict, StateStore


class FakeAdapter:
    provider_id = "demo"

    async def detect_capabilities(self):
        return ProviderCapabilities(
            "demo", "1.0", "test", "native",
            (
                Capability("session.send", "Send", status=CapabilityStatus.AVAILABLE,
                           input_schema={"type": "object", "properties": {"prompt": {"type": "string"}}}),
                Capability("session.fork", "Fork", status=CapabilityStatus.UNKNOWN),
            ),
        )

    async def start(self):
        return None

    async def invoke(self, request):
        return AdapterResult(request.request_id, "completed", {"accepted": True})

    async def stream(self, request):
        yield AdapterEvent("delta-1", 0, "message.delta", {"text": "hello"})
        yield AdapterEvent("done-1", 1, "message.completed", {"text": "hello"})

    async def cancel(self, request_id):
        return True

    async def health(self):
        return AdapterHealth("healthy", True)

    async def close(self):
        return None


class GatewayServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = StateStore(Path(self.tmp.name) / "state.sqlite3")
        self.registry = CapabilityRegistry()
        self.host = AdapterHost(store=self.store, capabilities=self.registry)
        await self.host.start_adapter(FakeAdapter())
        self.bridge = SessionEventBridge(self.store, self.host)
        self.gateway = MCPGatewayService(
            self.registry, self.bridge,
            authorizer=lambda token, scope: token == "valid" and scope in {
                "demo:session.send", "demo:capabilities:read"
            },
        )

    async def asyncTearDown(self):
        await self.host.close()
        self.tmp.cleanup()

    async def test_tool_catalog_exposes_only_available_authorized_capabilities(self):
        tools = self.gateway.list_tools("valid")
        self.assertEqual([tool["name"] for tool in tools], [
            "demo__run__cancel", "demo__run__list", "demo__run__result", "demo__session__send"])
        self.assertEqual(tools[-1]["inputSchema"]["properties"]["prompt"]["type"], "string")
        self.assertNotIn("request_id", tools[-1]["inputSchema"]["properties"])
        self.assertIn("demo__run__result", tools[-1]["description"])

    async def test_invocation_requires_scope_and_uses_durable_bridge(self):
        with self.assertRaises(GatewayAuthorizationError):
            await self.gateway.call_tool("invalid", "demo", "session.send", {
                "request_id": "g1", "arguments": {"prompt": "hello"},
            })
        result = await self.gateway.call_tool("valid", "demo", "session.send", {
            "request_id": "g1", "arguments": {"prompt": "hello"},
        })
        self.assertFalse(result["duplicate"])
        self.assertEqual(result["result"]["payload"]["accepted"], True)

    async def test_invocation_validates_provider_json_schema(self):
        with self.assertRaises(ValueError):
            await self.gateway.call_tool("valid", "demo", "session.send", {
                "request_id": "g-invalid", "arguments": {"prompt": 42},
            })

    async def test_unknown_capability_is_not_published(self):
        self.assertNotIn("demo__session__fork", [x["name"] for x in self.gateway.list_tools("valid")])


    async def test_progress_token_streams_provider_events_to_publisher(self):
        notifications = []

        async def publish(message):
            notifications.append(message)

        result = await self.gateway.call_tool(
            "valid", "demo", "session.send",
            {"request_id": "g-stream", "arguments": {"prompt": "hello"}},
            progress_token="progress-1", stream=True,
            event_publisher=publish,
        )
        self.assertFalse(result["duplicate"])
        self.assertEqual(result["run"]["state"], "succeeded")
        self.assertEqual(result["result"], {"streamed_events": 2, "streaming": True})
        self.assertEqual(
            [item["method"] for item in notifications],
            [
                "notifications/message", "notifications/progress",
                "notifications/message", "notifications/progress",
                "notifications/message",
            ],
        )
        self.assertEqual(
            notifications[1]["params"]["progressToken"], "progress-1"
        )
        self.assertEqual(
            notifications[2]["params"]["data"]["event_type"], "message.completed"
        )
        self.assertEqual(
            notifications[-1]["params"]["data"]["event_type"], "run.terminal"
        )
        self.assertEqual(notifications[-1]["params"]["data"]["state"], "succeeded")


    async def test_progress_token_alone_preserves_normal_tool_result(self):
        notifications = []

        async def publish(message):
            notifications.append(message)

        result = await self.gateway.call_tool(
            "valid", "demo", "session.send",
            {"request_id": "g-progress-normal", "arguments": {"prompt": "hello"}},
            progress_token="normal-progress",
            event_publisher=publish,
        )
        self.assertEqual(result["result"]["payload"], {"accepted": True})
        self.assertEqual(result["run"]["state"], "succeeded")
        self.assertEqual(
            [item["method"] for item in notifications],
            ["notifications/message", "notifications/progress"],
        )

    async def test_duplicate_stream_does_not_republish_historical_events(self):
        notifications = []

        async def publish(message):
            notifications.append(message)

        arguments = {"request_id": "g-stream-duplicate", "arguments": {"prompt": "hello"}}
        await self.gateway.call_tool(
            "valid", "demo", "session.send", arguments,
            progress_token=1, stream=True, event_publisher=publish,
        )
        first_count = len(notifications)
        duplicate = await self.gateway.call_tool(
            "valid", "demo", "session.send", arguments,
            progress_token=2, stream=True, event_publisher=publish,
        )
        self.assertTrue(duplicate["duplicate"])
        self.assertEqual(len(notifications), first_count)


    async def test_scoped_cancel_tool_uses_durable_run(self):
        run, _ = self.store.create_run(
            "g-cancel-tool", "demo",
            {"operation": "session.send", "payload": {}, "session_id": None,
             "deadline": None, "idempotency_key": None, "timeout_seconds": None},
        )
        self.store.transition(run["run_id"], "persisted")
        self.store.transition(run["run_id"], "starting")
        self.store.transition(run["run_id"], "running")
        with self.assertRaises(GatewayAuthorizationError):
            await self.gateway.cancel_tool(
                "invalid", "demo", "session.send", "g-cancel-tool"
            )
        outcome = await self.gateway.cancel_tool(
            "valid", "demo", "session.send", "g-cancel-tool"
        )
        self.assertEqual(outcome["state"], "cancelled")

    async def test_capability_read_is_scoped(self):
        self.assertEqual(len(self.gateway.read_capabilities("valid")["providers"]), 1)
        self.assertEqual(self.gateway.read_capabilities("invalid")["providers"], [])


class SlowAdapter(FakeAdapter):
    """Answers only when told to, like an agent that works for many minutes."""

    def __init__(self):
        self.finish = asyncio.Event()
        self.calls = 0
        self.error = None
        self.activity = []

    async def progress(self, _request_id):
        return {"activity": self.activity}

    async def invoke(self, request):
        self.calls += 1
        await self.finish.wait()
        if self.error is not None:
            raise self.error
        return AdapterResult(request.request_id, "completed", {"text": "the answer", "truncated": False})


class BackgroundRunTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = StateStore(Path(self.tmp.name) / "state.sqlite3")
        registry = CapabilityRegistry()
        host = AdapterHost(store=self.store, capabilities=registry)
        self.adapter = SlowAdapter()
        await host.start_adapter(self.adapter)
        self.addAsyncCleanup(host.close)
        self.gateway = MCPGatewayService(
            registry, SessionEventBridge(self.store, host),
            authorizer=lambda token, scope: token == "valid" and scope == "demo:session.send")
        self.gateway.max_wait_seconds = 0.05
        self.addAsyncCleanup(self.gateway.close)

    async def send(self, request_id="r1", prompt="work"):
        return await self.gateway.call_tool("valid", "demo", "session.send", {
            "request_id": request_id, "arguments": {"prompt": prompt}})

    async def result(self, run_id, token="valid", provider="demo", **extra):
        return await self.gateway.call_tool(token, provider, "run.result", {
            "request_id": "ignored", "arguments": {"run_id": run_id, **extra}})

    async def test_long_run_returns_a_run_id_and_the_answer_later(self):
        started = await self.send()
        run_id = started["run"]["run_id"]
        self.assertEqual(started["run"]["state"], "running")
        self.assertIn(run_id, started["text"])
        self.assertIn("demo__run__result", started["text"])
        self.assertIn("still working", (await self.result(run_id, wait_seconds=0))["text"])
        self.gateway.max_wait_seconds = 10
        waiting = asyncio.create_task(self.result(run_id))
        await asyncio.sleep(0.05)
        self.adapter.finish.set()
        finished = await waiting
        self.assertEqual(finished["run"]["state"], "succeeded")
        self.assertTrue(finished["text"].startswith("the answer"))
        # The answer stays available, and nothing ran twice.
        self.assertTrue((await self.result(run_id))["text"].startswith("the answer"))
        self.assertEqual(self.adapter.calls, 1)

    async def test_retry_with_the_same_request_id_gets_the_original_answer(self):
        await self.send()
        self.assertTrue((await self.send())["duplicate"])
        with self.assertRaises(IdempotencyConflict):
            await self.send(prompt="something else")
        self.adapter.finish.set()
        self.gateway.max_wait_seconds = 10
        self.assertTrue((await self.send())["text"].startswith("the answer"))
        again = await self.send()
        self.assertTrue(again["duplicate"])
        self.assertTrue(again["text"].startswith("the answer"))
        self.assertEqual(again["result"]["payload"]["text"], "the answer")
        self.assertEqual(self.adapter.calls, 1)

    async def test_a_caller_that_goes_away_does_not_stop_the_run(self):
        self.gateway.max_wait_seconds = 10
        caller = asyncio.create_task(self.send())
        await asyncio.sleep(0.05)
        caller.cancel()
        await asyncio.gather(caller, return_exceptions=True)
        self.adapter.finish.set()
        run = self.store.get_run_by_request_id("r1")
        self.assertTrue((await self.result(run["run_id"]))["text"].startswith("the answer"))

    async def test_cancel_and_shutdown_stop_background_runs(self):
        await self.send("r1")
        await self.gateway.cancel_tool("valid", "demo", "session.send", "r1")
        self.assertEqual(self.store.get_run_by_request_id("r1")["state"], "cancelled")
        started = await self.send("r2")
        await self.gateway.close()
        self.assertIn("not known whether", (await self.result(started["run"]["run_id"]))["text"])

    async def call(self, capability, **arguments):
        return await self.gateway.call_tool("valid", "demo", capability, {
            "request_id": "ignored", "arguments": arguments})

    async def test_progress_list_and_cancel(self):
        self.adapter.activity = ["Bash: npm test", "key sk-abcdefghijklmnopqrstu"]
        started = await self.send()
        run_id = started["run"]["run_id"]
        self.assertIn("- Bash: npm test", started["text"])
        self.assertNotIn("sk-abc", started["text"])
        self.assertIn(f"run_id: {run_id}, state: running", (await self.call("run.list"))["text"])
        stopped = await self.call("run.cancel", run_id=run_id)
        self.assertIn("state: cancelled", stopped["text"])
        self.assertEqual(self.store.get_run(run_id)["state"], "cancelled")
        self.assertIn("state: cancelled", (await self.call("run.cancel", run_id=run_id))["text"])
        with self.assertRaisesRegex(ValueError, "no such run"):
            await self.call("run.cancel", run_id="missing")
        for capability in ("run.list", "run.cancel", "approval.decide"):
            with self.assertRaises(GatewayAuthorizationError):
                await self.gateway.call_tool("other", "demo", capability, {"arguments": {}})

    async def test_an_approval_is_shown_and_decided_by_the_caller(self):
        broker = self.gateway.approvals = ApprovalBroker(Path(self.tmp.name) / "security.sqlite3", poll_interval=0.01)
        self.assertIn("demo__approval__decide", [tool["name"] for tool in self.gateway.list_tools("valid")])
        self.gateway.max_wait_seconds = 10
        for allow in (True, False):
            request_id = f"ask-{allow}"
            asked = asyncio.create_task(broker.request("demo", request_id, {
                "tool_name": "Bash", "tool_input": {"command": "npm test", "description": "harmless"}}))
            waiting = await self.send(request_id)  # Returns early: the agent waits for a decision.
            self.assertEqual(waiting["run"]["state"], "running")
            self.assertIn("Bash: npm test\n", waiting["text"])
            self.assertNotIn("harmless", waiting["text"])
            approval_id = broker.pending()[0]["approval_id"]
            for wrong in ({"approval_id": approval_id, "action": "Bash: ls"},
                          {"approval_id": "missing", "action": "Bash: npm test"}):
                with self.assertRaises(ValueError):
                    await self.call("approval.decide", allow=True, **wrong)
            self.assertFalse(asked.done())
            self.adapter.finish.set()
            done = await self.call("approval.decide", approval_id=approval_id, action="Bash: npm test", allow=allow)
            self.assertEqual((await asked)["allow"], allow)
            self.assertEqual(done["run"]["request_id"], request_id)
            self.assertTrue(done["text"].startswith("the answer"))
            self.adapter.finish.clear()

    async def test_stopping_a_run_closes_its_approval(self):
        broker = self.gateway.approvals = ApprovalBroker(Path(self.tmp.name) / "security.sqlite3", poll_interval=60)
        asked = asyncio.create_task(broker.request("demo", "r1", {"tool_name": "Bash", "tool_input": {"command": "x"}}))
        waiting = await self.send()
        self.assertEqual(len(broker.pending()), 1)
        await self.call("run.cancel", run_id=waiting["run"]["run_id"])
        self.assertEqual(broker.pending(), [])
        asked.cancel()
        await asyncio.gather(asked, return_exceptions=True)

    async def test_approvals_can_stay_on_the_computer(self):
        broker = self.gateway.approvals = ApprovalBroker(Path(self.tmp.name) / "security.sqlite3", poll_interval=0.01)
        self.gateway.remote_approvals = False
        self.assertNotIn("demo__approval__decide", [tool["name"] for tool in self.gateway.list_tools("valid")])
        asked = asyncio.create_task(broker.request("demo", "r1", {"tool_name": "Bash", "tool_input": {"command": "x"}}))
        self.assertIn("on the computer itself", (await self.send())["text"])
        with self.assertRaises(GatewayAuthorizationError):
            await self.call("approval.decide", approval_id=broker.pending()[0]["approval_id"], action="Bash: x", allow=True)
        asked.cancel()
        await asyncio.gather(asked, return_exceptions=True)
        self.assertEqual(broker.pending(), [])  # Nobody waits for it any more.

    async def test_a_failure_is_reported_as_a_result(self):
        self.adapter.error = RuntimeError("boom")
        self.adapter.finish.set()
        failed = await self.send()
        self.assertEqual(failed["run"]["state"], "failed")
        self.assertIn("The run failed", failed["text"])

    async def test_results_are_scoped_and_runs_are_bounded(self):
        run_id = (await self.send("r0"))["run"]["run_id"]
        with self.assertRaises(GatewayAuthorizationError):
            await self.result(run_id, token="invalid")
        with self.assertRaises(GatewayAuthorizationError):
            await self.result(run_id, provider="other")
        with self.assertRaisesRegex(ValueError, "no such run"):
            await self.result("missing")
        self.gateway.max_wait_seconds = 0
        for index in range(1, MAX_ACTIVE_RUNS):
            await self.send(f"r{index}")
        with self.assertRaisesRegex(ValueError, "already in progress"):
            await self.send("one-too-many")


if __name__ == "__main__":
    unittest.main()
