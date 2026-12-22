"""ACP client-side service bridge tests with deterministic approval fakes."""
from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path

from portable_cli_mcp.adapter import AdapterRequest
from portable_cli_mcp.providers.antigravity_acp import AntigravityACPAdapter


class FakeApprovalBroker:
    def __init__(self, decision=None):
        self.decision = decision or {"allow": True}
        self.requests = []
    async def request(self, provider, request_id, details, *, timeout=120.0):
        self.requests.append((provider, request_id, details, timeout))
        return dict(self.decision)


class ACPClientServiceTests(unittest.TestCase):
    def test_new_session_cwd_is_confined_to_workspace(self):
        async def run():
            with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as outside:
                class Client:
                    def __init__(self):
                        self.calls = []
                    async def request(self, method, params):
                        self.calls.append((method, params))
                        return {"sessionId": "session-1"}

                adapter = AntigravityACPAdapter(workspace=tmp)
                adapter.client = Client()
                adapter._started = True
                result = await adapter.invoke(AdapterRequest(
                    "request-1", "session.new", {"cwd": "."}
                ))
                self.assertEqual(result.provider_session_id, "session-1")
                self.assertEqual(adapter.client.calls[0][0], "session/new")
                self.assertEqual(adapter.client.calls[0][1]["cwd"], str(Path(tmp).resolve()))

                with self.assertRaises(ValueError):
                    await adapter.invoke(AdapterRequest(
                        "request-2", "session.new", {"cwd": outside}
                    ))
                self.assertEqual(len(adapter.client.calls), 1)
                with self.assertRaises(ValueError):
                    await adapter.invoke(AdapterRequest(
                        "request-3", "session.new", {"cwd": str(Path(tmp) / "missing")}
                    ))
                self.assertEqual(len(adapter.client.calls), 1)
        asyncio.run(run())

    def test_workspace_read_write_and_escape_protection(self):
        async def run():
            with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as outside:
                root = Path(tmp)
                (root / "sample.txt").write_bytes(b"one\ntwo\nthree\n")
                broker = FakeApprovalBroker()
                adapter = AntigravityACPAdapter(workspace=tmp, approval_broker=broker)
                self.assertEqual((await adapter._read_text_file({"path": "sample.txt", "line": 2}))["content"], "two\n")
                self.assertEqual((await adapter._read_text_file({"path": str(root / "sample.txt"), "limit": 1}))["content"], "one\n")
                await adapter._write_text_file({"path": "new.txt", "content": "safe"})
                self.assertEqual((root / "new.txt").read_text(encoding="utf-8"), "safe")
                self.assertEqual(broker.requests[-1][2]["action"], "filesystem.write")
                with self.assertRaises(ValueError):
                    await adapter._read_text_file({"path": str(Path(outside) / "secret.txt")})
                (root / "escape").symlink_to(Path(outside), target_is_directory=True)
                with self.assertRaises(ValueError):
                    await adapter._write_text_file({"path": str(root / "escape" / "x.txt"), "content": "no"})
        asyncio.run(run())

    def test_workspace_read_enforces_actual_byte_limit(self):
        async def run():
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "oversized.txt"
                path.write_bytes(b"x" * (4 * 1024 * 1024 + 1))
                adapter = AntigravityACPAdapter(workspace=tmp)
                with self.assertRaises(ValueError):
                    await adapter._read_text_file({"path": "oversized.txt"})
        asyncio.run(run())

    def test_workspace_write_requires_explicit_approval(self):
        async def run():
            with tempfile.TemporaryDirectory() as tmp:
                adapter = AntigravityACPAdapter(workspace=tmp, approval_broker=FakeApprovalBroker({"allow": False}))
                with self.assertRaises(PermissionError):
                    await adapter._write_text_file({"path": "blocked.txt", "content": "x"})
                self.assertFalse((Path(tmp) / "blocked.txt").exists())
                no_broker = AntigravityACPAdapter(workspace=tmp)
                with self.assertRaises(PermissionError):
                    await no_broker._write_text_file({"path": "blocked.txt", "content": "x"})
        asyncio.run(run())

    def test_terminal_lifecycle_is_approved_bounded_and_captured(self):
        async def run():
            with tempfile.TemporaryDirectory() as tmp:
                broker = FakeApprovalBroker()
                adapter = AntigravityACPAdapter(workspace=tmp, approval_broker=broker)
                created = await adapter._terminal_request("terminal/create", {
                    "command": sys.executable, "args": ["-c", "print('terminal-ok')"],
                    "cwd": tmp, "outputByteLimit": 4096,
                })
                terminal_id = created["terminalId"]
                waited = await adapter._terminal_request("terminal/wait_for_exit", {"terminalId": terminal_id})
                self.assertEqual(waited["exitCode"], 0)
                output = await adapter._terminal_request("terminal/output", {"terminalId": terminal_id})
                self.assertIn("terminal-ok", output["output"])
                self.assertFalse(output["truncated"])
                await adapter._terminal_request("terminal/release", {"terminalId": terminal_id})
                self.assertNotIn(terminal_id, adapter._terminals)
                self.assertEqual(broker.requests[0][2]["action"], "terminal.create")
        asyncio.run(run())

    def test_terminal_approval_details_redact_secret_like_arguments(self):
        safe = AntigravityACPAdapter._approval_safe_args([
            "--api-token", "top-secret-value",
            "--header", "Authorization: Bearer another-secret",
            "--name=public",
            "--token=inline-secret",
        ])
        self.assertEqual(safe, [
            "--api-token", "[REDACTED]",
            "--header", "[REDACTED]",
            "--name=public",
            "--token=[REDACTED]",
        ])
        self.assertNotIn("top-secret-value", repr(safe))
        self.assertNotIn("another-secret", repr(safe))
        self.assertNotIn("inline-secret", repr(safe))

    def test_terminal_environment_and_unapproved_launch_fail_closed(self):
        async def run():
            with tempfile.TemporaryDirectory() as tmp:
                adapter = AntigravityACPAdapter(workspace=tmp, approval_broker=FakeApprovalBroker({"allow": False}))
                with self.assertRaises(ValueError):
                    await adapter._terminal_request("terminal/create", {
                        "command": sys.executable, "args": [], "cwd": tmp,
                        "env": [{"name": "API_TOKEN", "value": "secret"}],
                    })
                with self.assertRaises(PermissionError):
                    await adapter._terminal_request("terminal/create", {
                        "command": sys.executable, "args": ["-c", "pass"], "cwd": tmp,
                    })
        asyncio.run(run())

    def test_permission_and_form_elicitation_bridge(self):
        async def run():
            broker = FakeApprovalBroker({"allow": True, "content": {"name": "Ada", "age": 37}})
            adapter = AntigravityACPAdapter(approval_broker=broker)
            permission = await adapter._handle_server_request("session/request_permission", {
                "sessionId": "s1", "toolCall": {"toolCallId": "t1", "title": "Run tool"},
                "options": [
                    {"optionId": "allow", "kind": "allow_once"},
                    {"optionId": "deny", "kind": "reject_once"},
                ],
            })
            self.assertEqual(permission, {"outcome": {"outcome": "selected", "optionId": "allow"}})
            elicitation = await adapter._handle_server_request("elicitation/create", {
                "mode": "form", "message": "Provide details",
                "requestedSchema": {
                    "type": "object", "required": ["name", "age"],
                    "properties": {"name": {"type": "string"}, "age": {"type": "integer"}},
                    "additionalProperties": False,
                },
            })
            self.assertEqual(elicitation, {"action": "accept", "content": {"name": "Ada", "age": 37}})
            invalid = await adapter._handle_server_request("elicitation/create", {
                "mode": "form", "message": "Provide details",
                "requestedSchema": {"type": "object", "required": ["name"], "properties": {"name": {"type": "string"}}, "additionalProperties": False},
            })
            self.assertEqual(invalid, {"action": "decline"})
        asyncio.run(run())

    def test_cancel_request_aborts_pending_permission_and_returns_protocol_cancel(self):
        async def run():
            writes = []
            gate = asyncio.Event()
            started = asyncio.Event()
            async def handler(method, params):
                started.set()
                await gate.wait()
                return {"outcome": "selected"}
            client = __import__("portable_cli_mcp.providers.antigravity_acp", fromlist=["ACPStdioClient"]).ACPStdioClient(request_handler=handler)
            async def capture(message):
                writes.append(message)
            client._write = capture
            request = {"id": 42, "method": "session/request_permission", "params": {"sessionId": "s1"}}
            task = asyncio.create_task(client._answer_server_request(request))
            client._server_request_tasks.add(task)
            client._server_request_tasks_by_id[42] = task
            await started.wait()
            pending = client._server_request_tasks_by_id.get(42)
            self.assertIs(task, pending)
            self.assertTrue(await client._cancel_server_request(42))
            await asyncio.gather(pending, return_exceptions=True)
            self.assertEqual(writes, [{
                "jsonrpc": "2.0", "id": 42, "result": {"outcome": {"outcome": "cancelled"}}
            }])
            client._server_request_done(42, pending)
            self.assertNotIn(42, client._server_request_tasks_by_id)
        asyncio.run(run())

    def test_cancel_notifies_agent_but_reports_unconfirmed(self):
        async def run():
            class Client:
                def __init__(self): self.calls = []
                async def notify(self, method, params): self.calls.append((method, params))
            adapter = AntigravityACPAdapter()
            adapter.client = Client()
            adapter._active_sessions["req"] = "session-1"
            task = asyncio.create_task(asyncio.sleep(30))
            adapter._active_prompt_tasks["req"] = task
            confirmed = await adapter.cancel("req")
            self.assertFalse(confirmed)
            self.assertTrue(task.cancelled())
            self.assertEqual(adapter.client.calls, [("session/cancel", {"sessionId": "session-1"})])
        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
