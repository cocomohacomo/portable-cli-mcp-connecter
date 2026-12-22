"""Only behaviorally verified capabilities may reach the MCP tool catalog."""
from __future__ import annotations

import asyncio
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from portable_cli_mcp import cli
from portable_cli_mcp.adapter import AdapterError, AdapterRequest
from portable_cli_mcp.capabilities import CapabilityStatus, CapabilityUnavailable
from portable_cli_mcp.config import ConfigError, RuntimeConfig
from portable_cli_mcp.gateway import MCPGatewayService, _action
from portable_cli_mcp.providers import antigravity_acp
from portable_cli_mcp.providers.antigravity_acp import AntigravityACPAdapter
from portable_cli_mcp.providers.claude_sdk import ClaudeAgentSDKAdapter
from portable_cli_mcp.providers.detection import identify_cli, resolve_command
from portable_cli_mcp.runtime import Runtime
from portable_cli_mcp.security import ApprovalBroker
from portable_cli_mcp.verification import PROBES

# A stand-in for `agy acp`. "good" answers the probes, "echo" repeats the prompt,
# "refuse" stops without an answer and "signed-out" needs a sign-in. Like the
# real one it saves conversations, so another process can resume them.
FAKE_AGY = r'''
import json, pathlib, re, sys, uuid
mode = sys.argv[1]
saved = pathlib.Path(__file__).with_suffix(".sessions")
saved.mkdir(exist_ok=True)
live, waiting = set(), {}
def out(value): print(json.dumps({"jsonrpc": "2.0", **value}), flush=True)
def update(sid, what, **fields):
    out({"method": "session/update", "params": {"sessionId": sid, "update": {"sessionUpdate": what, **fields}}})
def chunk(sid, kind, text): update(sid, kind, content={"type": "text", "text": text})
def end(rid, reason): out({"id": rid, "result": {"stopReason": reason}})
for line in sys.stdin:
    m = json.loads(line)
    method, params = m.get("method"), m.get("params") or {}
    sid = params.get("sessionId")
    if method == "session/cancel":
        for key in [k for k, v in waiting.items() if v[1] == sid and mode != "stubborn"]:
            end(waiting.pop(key)[0], "cancelled")
    elif method is None and m["id"] in waiting:
        rid, sid = waiting.pop(m["id"])
        chunk(sid, "agent_message_chunk", "decision: " + json.dumps(m["result"]["outcome"]))
        end(rid, "end_turn")
    elif "id" not in m or method is None:
        continue
    elif method == "initialize":
        out({"id": m["id"], "result": {"protocolVersion": 1, "agentInfo": {"name": "fake", "version": "1"},
             "agentCapabilities": {"sessionCapabilities": {"resume": {}, "close": {}}}}})
    elif method == "session/new" and mode == "signed-out":
        out({"id": m["id"], "error": {"code": -32000, "message": "auth"}})
    elif method == "session/new":
        sid = str(uuid.uuid4())
        (saved / sid).write_text("")
        live.add(sid)
        update(sid, "available_commands_update", availableCommands=[])
        out({"id": m["id"], "result": {"sessionId": sid}})
    elif method == "session/resume":
        if (saved / sid).exists():
            live.add(sid)
            out({"id": m["id"], "result": {}})
        else:
            out({"id": m["id"], "error": {"code": -32002, "message": "Session not found"}})
    elif method == "session/close":
        live.discard(sid)
        out({"id": m["id"], "result": {}})
    elif method == "session/prompt":
        assert sid in live
        prompt = params["prompt"][0]["text"]
        chunk(sid, "user_message_chunk", prompt)
        if prompt == "crash": sys.exit(1)
        if prompt.startswith("run "):
            chunk(sid, "agent_message_chunk", "I will run it.")
            update(sid, "tool_call", toolCallId="t", title=prompt[4:], kind="execute", status="pending",
                   rawInput={"command": prompt[4:]}, content=[{"type": "text", "text": "x" * 100_000}])
            waiting["perm-" + sid] = (m["id"], sid)
            out({"id": "perm-" + sid, "method": "session/request_permission", "params": {
                "sessionId": sid, "toolCall": {"toolCallId": "t"}, "options": [
                    {"optionId": "yes", "name": "Allow", "kind": "allow_once"},
                    {"optionId": "no", "name": "Deny", "kind": "reject_once"}]}})
            continue
        if mode == "echo":
            chunk(sid, "agent_message_chunk", prompt)
        else:
            history = (saved / sid).read_text()
            (saved / sid).write_text(history + prompt)
            codes = re.findall(r"\b[0-9a-f]{8}\b", history if "remember." in prompt else prompt)
            answer = "".join(codes) or "answer to " + prompt
            chunk(sid, "agent_message_chunk", answer[:5]); chunk(sid, "agent_message_chunk", answer[5:])
        end(m["id"], "refusal" if mode == "refuse" else "end_turn")
'''


class AntigravityVerificationTests(unittest.IsolatedAsyncioTestCase):
    """Runs the real Runtime, Guardian, worker process and IPC against a fake CLI."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "work").mkdir()
        self.script = self.root / "fake_agy.py"
        self.script.write_text(FAKE_AGY, encoding="utf-8")

    @contextlib.asynccontextmanager
    async def running(self, mode):
        runtime = Runtime(self.root, RuntimeConfig(workers={"antigravity": {"options": {
            "command": sys.executable, "args": ["-u", str(self.script), mode],
            "workspace": "work",  # Relative to the portable root, as documented.
        }}}))
        await runtime.start()
        try:
            yield runtime, MCPGatewayService(
                runtime.capabilities, runtime.bridge, authorizer=lambda token, scope: True
            )
        finally:
            await runtime.stop()

    def tools(self, gateway):
        return [tool["name"] for tool in gateway.list_tools("t")]

    async def test_only_the_verified_capability_is_published_and_it_works(self):
        async with self.running("good") as (runtime, gateway):
            self.assertEqual(self.tools(gateway), [])
            with self.assertRaises(CapabilityUnavailable):
                await gateway.call_tool("t", "antigravity", "session.send", {
                    "request_id": "early", "arguments": {"prompt": "hi"}})
            outcome = await runtime.adapter_host.verify_capability("antigravity", "session.send")
            self.assertTrue(outcome.verified, outcome.detail)
            self.assertEqual(self.tools(gateway), ANTIGRAVITY_TOOLS)

        # A restart keeps the verification for the same CLI and settings.
        async with self.running("good") as (runtime, gateway):
            self.assertEqual(self.tools(gateway), ANTIGRAVITY_TOOLS)
            others = [c for c in runtime.capabilities.get_provider("antigravity").capabilities
                      if c.capability_id != "session.send"]
            self.assertTrue(others)
            self.assertTrue(all(c.status is CapabilityStatus.UNKNOWN for c in others))
            result = await gateway.call_tool("t", "antigravity", "session.send", {
                "request_id": "r1", "arguments": {"prompt": "hi"}})
            self.assertEqual(result["run"]["state"], "succeeded")
            self.assertEqual(result["result"]["payload"]["text"], "answer to hi")
            with self.assertRaisesRegex(ValueError, "session.resume is not verified"):
                await gateway.call_tool("t", "antigravity", "session.send", {
                    "request_id": "r2", "session_id": "s1", "arguments": {"prompt": "hi"}})

        # Different settings are a different environment and need their own check.
        async with self.running("refuse") as (_, gateway):
            self.assertEqual(self.tools(gateway), [])

    async def test_a_conversation_continues_even_in_a_new_cli_process(self):
        async with self.running("good") as (runtime, _):
            outcome = await runtime.adapter_host.verify_capability("antigravity", "session.resume")
            self.assertTrue(outcome.verified, outcome.detail)

        adapter = self.adapter("good")
        await adapter.start()
        self.addAsyncCleanup(adapter.close)

        async def send(prompt, **payload):
            return await adapter.invoke(AdapterRequest(prompt, "session.send", {"prompt": prompt, **payload}))

        first = await send("keep 0123abcd")
        with self.assertRaises(AdapterError):
            await send("crash")
        again = await send("what did I ask you to remember.", session_id=first.provider_session_id)
        self.assertEqual((again.status, again.payload["text"]), ("completed", "0123abcd"))
        self.assertEqual(again.provider_session_id, first.provider_session_id)
        unknown = await send("hi", session_id="missing")
        self.assertEqual((unknown.status, unknown.payload["error"]), ("failed", "session_not_found"))
        with self.assertRaises(ValueError):
            await send("hi", session_id="../x")

    def adapter(self, mode, **options):
        return AntigravityACPAdapter(command=sys.executable, args=("-u", str(self.script), mode),
                                     workspace=str(self.root / "work"), **options)

    async def test_each_approval_and_its_answer_belong_to_one_run(self):
        async with self.running("good") as (runtime, _):
            await runtime.adapter_host.verify_capability("antigravity", "session.send")
            gateway = MCPGatewayService(runtime.capabilities, runtime.bridge, authorizer=lambda token, scope: True,
                                        approvals=runtime.approval_broker)

            async def call(tool, arguments, request_id="unused"):
                return await gateway.call_tool("t", "antigravity", tool, {
                    "request_id": request_id, "arguments": arguments})

            one, two, three = await asyncio.gather(*(
                call("session.send", {"prompt": f"run job {name}"}, name) for name in ("one", "two", "three")))
            for name, result in (("one", one), ("two", two), ("three", three)):
                self.assertIn(f"execute: job {name}", result["text"])
                self.assertIn("- I will run it.\n", result["text"])
                self.assertEqual(result["text"].count("approval_id:"), 1)
            self.assertNotIn("session_id: -", (await call("run.list", {}))["text"])

            for name, result, allow, option in (("two", two, True, "yes"), ("one", one, False, "no")):
                pending = next(item for item in runtime.approval_broker.pending() if item["request_id"] == name)
                decided = await call("approval.decide", {
                    "approval_id": pending["approval_id"], "allow": allow, "action": _action(pending["details"])})
                self.assertEqual(decided["run"]["run_id"], result["run"]["run_id"])
                self.assertIn(f'"optionId": "{option}"', decided["text"])

            stopped = await call("run.cancel", {"run_id": three["run"]["run_id"]})
            self.assertIn("state: cancelled", stopped["text"])
            self.assertEqual(runtime.approval_broker.pending(), [])

    async def test_a_turn_that_ignores_cancel_ends_with_its_session(self):
        for closes in (True, False):
            with self.subTest(closes), patch.object(antigravity_acp, "_CANCEL_GRACE_SECONDS", 0.1):
                broker = ApprovalBroker(self.root / f"approvals-{closes}.sqlite3")
                adapter = self.adapter("stubborn", approval_broker=broker)
                await adapter.start()
                if not closes:
                    adapter._agent_capabilities = {}
                task = asyncio.create_task(adapter.invoke(
                    AdapterRequest("r", "session.send", {"prompt": "run it"})))
                while not broker.pending() and not task.done():
                    await asyncio.sleep(0.01)
                self.assertEqual(await adapter.cancel("r"), closes)
                await asyncio.gather(task, return_exceptions=True)
                self.assertFalse(await adapter.cancel("r"))
                await adapter.close()

    async def test_failed_probe_publishes_nothing(self):
        for mode, expected in (("echo", "expected answer"), ("refuse", "refusal"),
                               ("signed-out", "auth_required")):
            with self.subTest(mode):
                async with self.running(mode) as (runtime, gateway):
                    outcome = await runtime.adapter_host.verify_capability("antigravity", "session.send")
                    self.assertFalse(outcome.verified)
                    self.assertIn(expected, outcome.detail)
                    self.assertEqual(self.tools(gateway), [])

    async def test_failed_recheck_withdraws_an_earlier_verification(self):
        async with self.running("good") as (runtime, gateway):
            host = runtime.adapter_host
            self.assertTrue((await host.verify_capability("antigravity", "session.send")).verified)
            with patch.object(host._adapters["antigravity"], "invoke", side_effect=OSError("gone")):
                self.assertFalse((await host.verify_capability("antigravity", "session.send")).verified)
            self.assertEqual(self.tools(gateway), [])
        async with self.running("good") as (_, gateway):
            self.assertEqual(self.tools(gateway), [])

    async def test_provider_failure_is_not_recorded_as_success(self):
        async with self.running("good") as (runtime, _):
            await runtime.adapter_host.verify_capability("antigravity", "session.send")
            failed = SimpleNamespace(
                request_id="r", status="failed", payload={"text": ""}, provider_session_id=None, usage={})
            with patch.object(runtime.adapter_host._adapters["antigravity"], "invoke", return_value=failed):
                run, _, _ = await runtime.bridge.execute(
                    "antigravity", AdapterRequest("r", "session.send", {"prompt": "x"}))
            self.assertEqual((run["state"], run["error_code"]), ("failed", "provider_reported_failure"))

    async def test_capability_without_a_probe_cannot_be_verified(self):
        async with self.running("good") as (runtime, _):
            with self.assertRaises(AdapterError):
                await runtime.adapter_host.verify_capability("antigravity", "session.fork")

    def test_verify_command_reports_the_outcome(self):
        def verify(mode):
            (self.root / "config").mkdir(exist_ok=True)
            (self.root / "config/runtime.json").write_text(json.dumps({"workers": {"antigravity": {"options": {
                "command": sys.executable, "args": ["-u", str(self.script), mode],
                "workspace": str(self.root)}}}}), encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()) as output:
                code = cli.main(["--root", str(self.root), "verify", "antigravity"])
            return code, json.loads(output.getvalue())["verified"]

        self.assertEqual(verify("good"), (0, True))
        self.assertEqual(verify("echo"), (1, False))
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["--root", str(self.root), "verify", "claude"]), 2)


ANTIGRAVITY_TOOLS = ["antigravity__run__cancel", "antigravity__run__list",
                     "antigravity__run__result", "antigravity__session__send"]


class FakeClaudeClient:
    instances: list["FakeClaudeClient"] = []
    result = {"is_error": False, "subtype": "success", "result": "done"}

    def __init__(self, options):
        self.options, self.connected = options, False
        self.instances.append(self)

    async def connect(self):
        self.connected = True

    async def disconnect(self):
        self.connected = False

    async def query(self, prompt):
        self.prompt = prompt

    async def receive_response(self):
        yield SimpleNamespace(model="m", content=[SimpleNamespace(text="partial")])
        if self.result is not None:
            yield SimpleNamespace(num_turns=1, usage={"output_tokens": 1}, total_cost_usd=0.1,
                                  session_id=f"s{len(self.instances)}", **self.result)


class ClaudeSendTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        FakeClaudeClient.instances = []
        self.adapter = ClaudeAgentSDKAdapter(cli_path="bin/claude")
        self.adapter._started = True
        self.adapter._client_type = FakeClaudeClient
        self.adapter._options_type = lambda **kwargs: kwargs

    async def send(self, **payload):
        return await self.adapter.invoke(AdapterRequest("r", "session.send", {"prompt": "hi", **payload}))

    async def test_each_send_starts_a_new_conversation_with_the_configured_cli(self):
        first = await self.send()
        self.assertEqual((first.status, first.payload["text"]), ("completed", "done"))
        await self.send()
        old, new = FakeClaudeClient.instances
        self.assertFalse(old.connected)
        self.assertNotIn("resume", new.options)
        self.assertEqual(new.options["cli_path"], str(Path.cwd() / "bin/claude"))
        self.assertEqual(new.options["system_prompt"], {"type": "preset", "preset": "claude_code"})
        await self.send(session_id="s2")
        self.assertEqual(FakeClaudeClient.instances[-1].options["resume"], "s2")
        self.assertFalse(any(client.connected for client in FakeClaudeClient.instances))
        with self.assertRaises(ValueError):
            await self.send(session_id="--dangerous")

    async def test_tasks_run_side_by_side_but_one_conversation_does_not(self):
        release, active = asyncio.Event(), []

        class Slow(FakeClaudeClient):
            async def receive_response(self):
                active.append(self)
                yield SimpleNamespace(model="m", session_id="live", parent_tool_use_id=None, content=[
                    SimpleNamespace(name="Bash", input={"command": "npm   test"})])
                yield SimpleNamespace(model="m", parent_tool_use_id="t", content=[SimpleNamespace(text="inner")])
                await release.wait()
                async for message in super().receive_response():
                    yield message

            async def interrupt(self):
                release.set()

        self.adapter._client_type = Slow

        def start(request_id, **payload):
            return asyncio.create_task(self.adapter.invoke(
                AdapterRequest(request_id, "session.send", {"prompt": "hi", **payload})))

        tasks = [start("a"), start("b"), start("c", session_id="same"), start("d", session_id="same")]
        while len(active) < 3:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        self.assertEqual(len(active), 3)
        self.assertEqual(await self.adapter.progress("a"), {
            "session_id": "live", "activity": ["Bash: npm test", "(subagent) inner"]})
        self.assertEqual(await self.adapter.progress("missing"), {})
        self.assertTrue(await self.adapter.cancel("a"))
        results = await asyncio.gather(*tasks)
        self.assertEqual([r.status for r in results], ["failed", "completed", "completed", "completed"])
        self.assertEqual(results[0].payload["error"], "cancelled")
        self.assertNotIn("inner", results[1].payload["text"])
        self.assertFalse(await self.adapter.cancel("a"))

    async def test_resume_probe_needs_a_real_memory(self):
        remembered = {}

        async def invoke(request, forget=False):
            session, prompt = request.payload.get("session_id"), request.payload["prompt"]
            if session is None:
                remembered["s"] = prompt
                return SimpleNamespace(status="completed", payload={"text": "OK"}, provider_session_id="s")
            text = "?" if forget else remembered[session]
            return SimpleNamespace(status="completed", payload={"text": text}, provider_session_id=session)

        probe = PROBES["session.resume"]
        self.assertTrue((await probe(invoke, 1))[0])
        self.assertFalse((await probe(lambda request: invoke(request, forget=True), 1))[0])

    async def test_error_and_missing_results_are_failures(self):
        for result, error in (
            ({"is_error": True, "subtype": "success", "result": "Not logged in"}, "api_error"),
            ({"is_error": True, "subtype": "error_max_turns", "result": None}, "error_max_turns"),
            (None, "no_result"),
        ):
            with self.subTest(error), patch.object(FakeClaudeClient, "result", result):
                sent = await self.send()
                self.assertEqual((sent.status, sent.payload["error"]), ("failed", error))


class CliIdentityTests(unittest.TestCase):
    def test_fingerprint_changes_with_version_and_settings_only(self):
        def fingerprint(version, settings, code=0):
            return identify_cli(sys.executable, settings, run=lambda *a, **k: SimpleNamespace(
                returncode=code, stdout=version, stderr=""))[2]

        base = fingerprint("1.0", {"model": None})
        self.assertTrue(base)
        self.assertEqual(base, fingerprint("1.0", {"model": None}))
        self.assertNotEqual(base, fingerprint("1.1", {"model": None}))
        self.assertNotEqual(base, fingerprint("1.0", {"model": "x"}))
        self.assertEqual(fingerprint("1.0", {}, code=1), "")
        self.assertEqual(identify_cli("no-such-cli-anywhere", {})[2], "")

    def test_relative_paths_are_anchored_to_the_portable_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            self.assertEqual(resolve_command("bin/claude", root), str(root / "bin/claude"))
            self.assertEqual(resolve_command(str(root / "claude"), root), str(root / "claude"))
            self.assertEqual(resolve_command("claude", root), "claude")

    def test_cli_path_configuration_is_validated(self):
        def config(value):
            return RuntimeConfig.from_mapping({"workers": {"claude": {"options": {"cli_path": value}}}})

        config("bin/claude")
        config("E:\\tools\\claude.exe")
        for bad in ("", " ", 1, None, "a\x00b", "bin/claude.CMD", "claude.bat"):
            with self.subTest(bad), self.assertRaises(ConfigError):
                config(bad)


if __name__ == "__main__":
    unittest.main()
