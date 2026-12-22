"""Claude Agent SDK parity and approval bridge tests using public-API fakes."""
from __future__ import annotations

import asyncio
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace

from portable_cli_mcp.adapter import AdapterError, AdapterRequest
from portable_cli_mcp.providers.claude_sdk import ClaudeAgentSDKAdapter
from portable_cli_mcp.security import ApprovalBroker, HostCredentialBroker, SecurityError


class FakeClient:
    def __init__(self):
        self.calls = []
    async def connect(self): self.calls.append(("connect",))
    async def disconnect(self): self.calls.append(("disconnect",))
    async def set_permission_mode(self, mode): self.calls.append(("permission", mode))
    async def set_model(self, model): self.calls.append(("model", model))
    async def get_context_usage(self): return {"used_percentage": 12}
    async def rewind_files(self, message_id): self.calls.append(("rewind", message_id)); return {"ok": True}
    async def stop_task(self, task_id): self.calls.append(("stop", task_id))
    async def get_mcp_status(self): return {"servers": [{"name": "docs", "status": "connected"}]}
    async def toggle_mcp_server(self, name, enabled): self.calls.append(("toggle", name, enabled))
    async def reconnect_mcp_server(self, name): self.calls.append(("reconnect", name))


class ClaudeParityTests(unittest.TestCase):
    def test_dynamic_session_and_mcp_controls_use_public_client_methods(self):
        async def run():
            adapter = ClaudeAgentSDKAdapter()
            adapter._started = True
            client = FakeClient()
            adapter._client = client
            for operation, payload in (
                ("session.set_permission_mode", {"mode": "acceptEdits"}),
                ("session.set_model", {"model": "claude-test"}),
                ("session.context_usage", {}),
                ("session.rewind_files", {"user_message_id": "u-1"}),
                ("session.stop_task", {"task_id": "task-1"}),
                ("mcp.status", {}),
                ("mcp.toggle", {"server_name": "docs", "enabled": False}),
                ("mcp.reconnect", {"server_name": "docs"}),
            ):
                result = await adapter.invoke(AdapterRequest(operation, operation, payload))
                self.assertEqual(result.status, "completed")
            self.assertIn(("permission", "acceptEdits"), client.calls)
            self.assertIn(("model", "claude-test"), client.calls)
            self.assertIn(("toggle", "docs", False), client.calls)
            self.assertIn(("reconnect", "docs"), client.calls)
            with self.assertRaises(ValueError):
                await adapter.invoke(AdapterRequest("bad", "session.set_permission_mode", {"mode": "bypassPermissions"}))
        asyncio.run(run())

    def test_permission_callback_is_durable_and_fail_closed(self):
        async def run():
            with tempfile.TemporaryDirectory() as tmp:
                broker = ApprovalBroker(Path(tmp) / "security.sqlite3", poll_interval=0.01)
                sdk = types.ModuleType("claude_agent_sdk")
                sdk.__path__ = []
                sdk_types = types.ModuleType("claude_agent_sdk.types")
                class Allow:
                    def __init__(self, **kwargs): self.kwargs = kwargs
                class Deny:
                    def __init__(self, **kwargs): self.kwargs = kwargs
                sdk_types.PermissionResultAllow = Allow
                sdk_types.PermissionResultDeny = Deny
                old_sdk = sys.modules.get("claude_agent_sdk")
                old_types = sys.modules.get("claude_agent_sdk.types")
                sys.modules["claude_agent_sdk"] = sdk
                sys.modules["claude_agent_sdk.types"] = sdk_types
                try:
                    adapter = ClaudeAgentSDKAdapter(approval_broker=broker, approval_timeout=10)
                    adapter._active_request = "req-1"
                    task = asyncio.create_task(adapter._permission_callback("Bash", {"command": "echo hi"}, {}))
                    pending = []
                    for _ in range(500):
                        pending = [
                            item for item in broker.pending()
                            if item["provider"] == "claude"
                            and item["request_id"] == "req-1"
                            and item["details"].get("tool_name") == "Bash"
                        ]
                        if pending:
                            break
                        await asyncio.sleep(0.01)
                    self.assertEqual(len(pending), 1)
                    self.assertTrue(broker.decide(pending[0]["approval_id"], allow=True))
                    result = await task
                    self.assertIsInstance(result, Allow)
                    self.assertEqual(result.kwargs["updated_input"], {"command": "echo hi"})

                    denied_task = asyncio.create_task(adapter._permission_callback("Write", {"file_path": "/tmp/a"}, {}))
                    pending = []
                    for _ in range(500):
                        pending = [
                            item for item in broker.pending()
                            if item["provider"] == "claude"
                            and item["request_id"] == "req-1"
                            and item["details"].get("tool_name") == "Write"
                        ]
                        if pending:
                            break
                        await asyncio.sleep(0.01)
                    self.assertEqual(len(pending), 1)
                    self.assertTrue(broker.decide(pending[0]["approval_id"], allow=False))
                    denied = await denied_task
                    self.assertIsInstance(denied, Deny)

                    no_broker = ClaudeAgentSDKAdapter()
                    denied = await no_broker._permission_callback("Bash", {}, {})
                    self.assertIsInstance(denied, Deny)
                finally:
                    if old_sdk is None: sys.modules.pop("claude_agent_sdk", None)
                    else: sys.modules["claude_agent_sdk"] = old_sdk
                    if old_types is None: sys.modules.pop("claude_agent_sdk.types", None)
                    else: sys.modules["claude_agent_sdk.types"] = old_types
        asyncio.run(run())

    def test_permission_callback_is_installed_even_without_broker(self):
        adapter = ClaudeAgentSDKAdapter()
        options = adapter._options_kwargs()
        callback = options["can_use_tool"]
        self.assertIs(callback.__self__, adapter)
        self.assertIs(callback.__func__, ClaudeAgentSDKAdapter._permission_callback)

    def test_sdk_options_isolate_host_settings_and_mcp_servers(self):
        adapter = ClaudeAgentSDKAdapter()
        options = adapter._options_kwargs()
        self.assertEqual(options["setting_sources"], [])
        self.assertIs(options["strict_mcp_config"], True)
        configured = ClaudeAgentSDKAdapter(setting_sources=["project"])
        self.assertEqual(configured._options_kwargs()["setting_sources"], ["project"])

    def test_host_credential_broker_rejects_lookalike_keyring_backend_modules(self):
        class LookalikeBackend:
            __module__ = "keyring.backends.WindowsEvil"
            priority = 1

        fake_keyring = types.ModuleType("keyring")
        fake_keyring.get_keyring = lambda: LookalikeBackend()
        previous = sys.modules.get("keyring")
        sys.modules["keyring"] = fake_keyring
        try:
            with self.assertRaises(SecurityError):
                HostCredentialBroker._keyring()
        finally:
            if previous is None:
                sys.modules.pop("keyring", None)
            else:
                sys.modules["keyring"] = previous

    def test_remote_mcp_credential_reference_resolves_only_at_runtime(self):
        class Credentials:
            def __init__(self, value): self.value = value
            def get(self, provider, credential_id):
                self.last = (provider, credential_id)
                return self.value
        credentials = Credentials("host-secret")
        adapter = ClaudeAgentSDKAdapter(
            credential_broker=credentials,
            mcp_servers={"docs": {
                "type": "http", "url": "https://example.invalid/mcp",
                "auth_ref": "docs-token",
            }},
        )
        options = adapter._options_kwargs()
        self.assertEqual(credentials.last, ("mcp", "docs-token"))
        self.assertEqual(
            options["mcp_servers"]["docs"]["headers"]["Authorization"],
            "Bearer host-secret",
        )
        self.assertNotIn("host-secret", repr(adapter.mcp_servers))
        missing = ClaudeAgentSDKAdapter(
            credential_broker=Credentials(None),
            mcp_servers={"docs": {
                "type": "http", "url": "https://example.invalid/mcp",
                "auth_ref": "missing-token",
            }},
        )
        with self.assertRaises(AdapterError):
            missing._options_kwargs()
        invalid = ClaudeAgentSDKAdapter(
            credential_broker=Credentials("bad\r\nX-Injected: yes"),
            mcp_servers={"docs": {
                "type": "http", "url": "https://example.invalid/mcp",
                "auth_ref": "bad-token",
            }},
        )
        with self.assertRaises(AdapterError):
            invalid._options_kwargs()

    def test_worker_options_reject_credentials_embedded_in_mcp_config(self):
        with self.assertRaises(ValueError):
            ClaudeAgentSDKAdapter(mcp_servers={
                "remote": {"type": "http", "url": "https://example.invalid/mcp",
                           "headers": {"Authorization": "secret"}}
            })
        with self.assertRaises(ValueError):
            ClaudeAgentSDKAdapter(permission_mode="bypassPermissions")
        with self.assertRaises(ValueError):
            ClaudeAgentSDKAdapter(mcp_servers={
                "remote": {"type": "http", "url": "https://user:pass@example.invalid/mcp"}
            })
        with self.assertRaises(ValueError):
            ClaudeAgentSDKAdapter(hooks={"PreToolUse": [{"matcher": "Bash"}]})
        with self.assertRaises(ValueError):
            ClaudeAgentSDKAdapter(mcp_servers={"docs": {
                "type": "http", "url": "https://example.invalid/mcp",
                "auth_ref": "bad ref",
            }})
        with self.assertRaises(ValueError):
            ClaudeAgentSDKAdapter(mcp_servers={"docs": {
                "type": "http", "url": "https://example.invalid/mcp",
                "auth_ref": "docs-token", "auth_header": "Bad Header",
            }})

        with self.assertRaises(ValueError):
            ClaudeAgentSDKAdapter(mcp_servers={
                "remote": {"type": "http", "url": "https://example.invalid/mcp",
                           "metadata": {"nested": {"client_secret": "secret"}}}
            })
        with self.assertRaises(ValueError):
            ClaudeAgentSDKAdapter(mcp_servers={
                "remote": {"type": "http", "url": "https://example.invalid/mcp",
                           "transport": {"options": [{"accessToken": "secret"}]}}
            })


if __name__ == "__main__":
    unittest.main()
