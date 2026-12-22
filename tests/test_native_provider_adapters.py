"""Tests for native provider adapter foundations without vendor credentials."""
from __future__ import annotations

import asyncio
import sys
import unittest
from types import SimpleNamespace

from portable_cli_mcp.capabilities import CapabilityStatus
from portable_cli_mcp.providers.antigravity_acp import ACPStdioClient, AntigravityACPAdapter
from portable_cli_mcp.providers.claude_sdk import ClaudeAgentSDKAdapter
from portable_cli_mcp.adapter import AdapterError, AdapterRequest


class NativeAdapterTests(unittest.TestCase):
    def test_claude_manifest_is_fail_closed_without_sdk(self):
        async def run():
            adapter = ClaudeAgentSDKAdapter()
            manifest = await adapter.detect_capabilities()
            self.assertEqual(manifest.provider_id, "claude")
            self.assertTrue(manifest.capabilities)
            self.assertTrue(all(c.status is CapabilityStatus.UNKNOWN for c in manifest.capabilities))
            self.assertEqual(manifest.primary_interface, "claude-agent-sdk")
        asyncio.run(run())


    def test_claude_session_list_and_fork_use_public_sdk_helpers(self):
        async def run():
            calls = []

            def list_sessions(**kwargs):
                calls.append(("list", kwargs))
                return [SimpleNamespace(session_id="session-1", summary="summary")]

            def fork_session(session_id, **kwargs):
                calls.append(("fork", session_id, kwargs))
                return SimpleNamespace(session_id="forked-1")

            def get_session_info(session_id, **kwargs):
                calls.append(("info", session_id, kwargs))
                return SimpleNamespace(session_id=session_id, summary="metadata")

            def get_session_messages(session_id, **kwargs):
                calls.append(("messages", session_id, kwargs))
                return [SimpleNamespace(type="user", message={"content": "hello"})]

            def delete_session(session_id, **kwargs):
                calls.append(("delete", session_id, kwargs))

            adapter = ClaudeAgentSDKAdapter(cwd="/workspace")
            adapter._started = True
            adapter._sdk = SimpleNamespace(
                list_sessions=list_sessions,
                fork_session=fork_session,
                get_session_info=get_session_info,
                get_session_messages=get_session_messages,
                delete_session=delete_session,
            )
            listed = await adapter.invoke(AdapterRequest(
                "list-1", "session.list", {"limit": 10, "offset": 2}
            ))
            self.assertEqual(listed.payload["sessions"][0]["session_id"], "session-1")
            self.assertEqual(calls[0][1], {
                "directory": "/workspace", "limit": 10,
                "offset": 2, "include_worktrees": True,
            })

            forked = await adapter.invoke(AdapterRequest(
                "fork-1", "session.fork",
                {"session_id": "session-1", "up_to_message_id": "msg-9", "title": "branch"},
            ))
            self.assertEqual(forked.provider_session_id, "forked-1")
            self.assertEqual(calls[1][1], "session-1")
            self.assertEqual(calls[1][2]["up_to_message_id"], "msg-9")

            info = await adapter.invoke(AdapterRequest(
                "info-1", "session.info", {"session_id": "session-1"}
            ))
            self.assertEqual(info.payload["session"]["summary"], "metadata")
            messages = await adapter.invoke(AdapterRequest(
                "messages-1", "session.messages", {"session_id": "session-1", "limit": 5}
            ))
            self.assertEqual(messages.payload["messages"][0]["type"], "user")
            deleted = await adapter.invoke(AdapterRequest(
                "delete-1", "session.delete", {"session_id": "session-1"}
            ))
            self.assertTrue(deleted.payload["deleted"])

            with self.assertRaises(ValueError):
                await adapter.invoke(AdapterRequest(
                    "bad-list", "session.list", {"limit": True}
                ))
        asyncio.run(run())


    def test_claude_permission_bridge_fails_closed_and_uses_durable_approval(self):
        async def run():
            class Broker:
                def __init__(self, decision):
                    self.decision = decision
                    self.calls = []
                async def request(self, provider, request_id, details, *, timeout):
                    self.calls.append((provider, request_id, details, timeout))
                    return self.decision

            adapter = ClaudeAgentSDKAdapter(approval_timeout=7)
            adapter._active_request = "run-1"
            import types
            fake_sdk = types.ModuleType("claude_agent_sdk")
            class Allow:
                def __init__(self): self.behavior = "allow"
            class Deny:
                def __init__(self, message=""): self.behavior, self.message = "deny", message
            fake_sdk.PermissionResultAllow = Allow
            fake_sdk.PermissionResultDeny = Deny
            original = sys.modules.get("claude_agent_sdk")
            sys.modules["claude_agent_sdk"] = fake_sdk
            try:
                denied = await adapter._permission_callback("Bash", {"command": "rm -rf /"}, None)
                self.assertEqual(denied.behavior, "deny")
                broker = Broker({"allow": True})
                adapter.approval_broker = broker
                allowed = await adapter._permission_callback("Read", {"file_path": "README.md"}, None)
                self.assertEqual(allowed.behavior, "allow")
                self.assertEqual(broker.calls[0][0:2], ("claude", "run-1"))
                self.assertEqual(broker.calls[0][3], 7)
            finally:
                if original is None:
                    sys.modules.pop("claude_agent_sdk", None)
                else:
                    sys.modules["claude_agent_sdk"] = original
        asyncio.run(run())

    def test_claude_options_include_hooks_tools_mcp_and_isolated_settings(self):
        adapter = ClaudeAgentSDKAdapter(
            hooks={"PreToolUse": []}, allowed_tools=["Read"],
            disallowed_tools=["Bash"], mcp_servers={"local": {"command": "mcp", "args": []}},
        )
        class Options:
            def __init__(self, **kwargs): self.kwargs = kwargs
        adapter._options_type = Options
        options = adapter._build_options()
        self.assertEqual(options.kwargs["hooks"], {"PreToolUse": []})
        self.assertEqual(options.kwargs["allowed_tools"], ["Read"])
        self.assertEqual(options.kwargs["disallowed_tools"], ["Bash"])
        self.assertEqual(options.kwargs["mcp_servers"]["local"]["command"], "mcp")
        self.assertEqual(options.kwargs["setting_sources"], [])
        self.assertTrue(options.kwargs["strict_mcp_config"])

    def test_antigravity_filesystem_requests_are_workspace_confined(self):
        async def run():
            import tempfile
            from pathlib import Path
            with tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                (root / "input.txt").write_text("one\ntwo\nthree\n", encoding="utf-8")
                class AllowWrites:
                    async def request(self, provider, request_id, details, *, timeout):
                        return {"allow": True}
                adapter = AntigravityACPAdapter(workspace=str(root), approval_broker=AllowWrites())
                adapter._sessions.add("session-1")
                adapter._session_roots["session-1"] = root
                read = await adapter._handle_server_request("fs/read_text_file", {
                    "sessionId": "session-1", "path": str(root / "input.txt"), "line": 2, "limit": 1,
                })
                self.assertEqual(read["content"], "two\n")
                written = await adapter._handle_server_request("fs/write_text_file", {
                    "sessionId": "session-1", "path": str(root / "nested/output.txt"), "content": "safe",
                })
                self.assertEqual(written, {})
                self.assertEqual((root / "nested/output.txt").read_text(), "safe")
                class DenyWrites:
                    async def request(self, provider, request_id, details, *, timeout):
                        return {"allow": False}
                adapter.approval_broker = DenyWrites()
                from portable_cli_mcp.providers.antigravity_acp import ACPProtocolError
                with self.assertRaises(ACPProtocolError):
                    await adapter._handle_server_request("fs/write_text_file", {
                        "sessionId": "session-1", "path": str(root / "nested/denied.txt"), "content": "must-not-write",
                    })
                self.assertFalse((root / "nested/denied.txt").exists())
                from portable_cli_mcp.providers.antigravity_acp import ACPProtocolError
                with self.assertRaises(ACPProtocolError):
                    await adapter._handle_server_request("fs/read_text_file", {
                        "sessionId": "session-1", "path": str(root.parent / "outside.txt"),
                    })
                with self.assertRaises(ACPProtocolError):
                    await adapter._handle_server_request("fs/read_text_file", {
                        "sessionId": "session-1", "path": "relative.txt",
                    })
                with self.assertRaises(ACPProtocolError):
                    await adapter._handle_server_request("fs/read_text_file", {
                        "sessionId": "unknown-session", "path": str(root / "input.txt"),
                    })
                with self.assertRaises(ACPProtocolError):
                    await adapter._handle_server_request("fs/write_text_file", {
                        "sessionId": "session-1", "path": str(root / "large.txt"), "content": "x" * (2 * 1024 * 1024 + 1),
                    })
        asyncio.run(run())

    def test_antigravity_manifest_is_fail_closed(self):
        async def run():
            manifest = await AntigravityACPAdapter().detect_capabilities()
            self.assertEqual(manifest.provider_id, "antigravity")
            self.assertTrue(manifest.capabilities)
            self.assertTrue(all(c.status is CapabilityStatus.UNKNOWN for c in manifest.capabilities))
        asyncio.run(run())


    def test_antigravity_session_capabilities_are_negotiated(self):
        async def run():
            script = (
                "import sys,json\n"
                "for line in sys.stdin:\n"
                " m=json.loads(line); method=m.get('method'); result={}; error=None\n"
                " if method=='initialize': result={'agentInfo':{'name':'fake-agy','version':'1'},"
                "'agentCapabilities':{'loadSession':True,'sessionCapabilities':"
                "{'list':{},'resume':{},'close':{},'fork':{},'delete':{},'title':{}}}}\n"
                " elif method=='session/list': result={'sessions':[{'sessionId':'s1'}]}\n"
                " elif method=='session/resume': result={'resumed':True}\n"
                " elif method=='session/close': result={}\n"
                " elif method=='session/delete': error={'code':-32002}\n"
                " elif method=='session/set_title': result={'title':m['params']['title']}\n"
                " elif method=='session/fork': result={'sessionId':'s2'} if 'cwd' in m['params'] and m['params'].get('cursorId')=='cursor-1' else {}\n"
                " print(json.dumps({'jsonrpc':'2.0','id':m['id'],**({'error':error} if error else {'result':result})}),flush=True)\n"
            )
            adapter = AntigravityACPAdapter(
                command=sys.executable, args=("-u", "-c", script),
                workspace="/tmp/workspace", request_timeout=2,
            )
            await adapter.start()
            try:
                listed = await adapter.invoke(AdapterRequest("list", "session.list", {}))
                self.assertEqual(listed.payload["sessions"][0]["sessionId"], "s1")
                resumed = await adapter.invoke(AdapterRequest(
                    "resume", "session.resume", {"session_id": "s1"}
                ))
                self.assertEqual(resumed.provider_session_id, "s1")
                closed = await adapter.invoke(AdapterRequest(
                    "close", "session.close", {"session_id": "s1"}
                ))
                self.assertEqual(closed.status, "completed")
                deleted = await adapter.invoke(AdapterRequest(
                    "delete", "session.delete", {"session_id": "s1"}
                ))
                self.assertTrue(deleted.payload["deleted"])
                renamed = await adapter.invoke(AdapterRequest(
                    "rename", "session.set_title", {"session_id": "s1", "title": "new title"}
                ))
                self.assertEqual(renamed.payload["title"], "new title")
                forked = await adapter.invoke(AdapterRequest(
                    "fork", "session.fork", {"session_id": "s1", "cursor_id": "cursor-1"}
                ))
                self.assertEqual(forked.provider_session_id, "s2")
            finally:
                await adapter.close()

            unsupported = AntigravityACPAdapter()
            unsupported._started = True
            unsupported._agent_capabilities = {}
            unsupported.client = ACPStdioClient()
            with self.assertRaises(AdapterError):
                await unsupported.invoke(AdapterRequest("list-no", "session.list", {}))
        asyncio.run(run())

    def test_acp_stdio_request_correlation_and_shutdown(self):
        async def run():
            script = (
                "import sys,json\n"
                "for line in sys.stdin:\n"
                " m=json.loads(line)\n"
                " print(json.dumps({'jsonrpc':'2.0','id':m['id'],'result':"
                "{'agentInfo':{'name':'fake-agy','version':'test'}}}),flush=True)\n"
            )
            client = ACPStdioClient(sys.executable, args=("-u", "-c", script), request_timeout=2)
            info = await client.start()
            self.assertEqual(info["agentInfo"]["name"], "fake-agy")
            result = await client.request("session/list", {})
            self.assertEqual(result["agentInfo"]["version"], "test")
            await client.close()
            self.assertIsNotNone(client.process.returncode)
        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
