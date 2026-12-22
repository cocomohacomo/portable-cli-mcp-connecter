"""Optional integration check against the supported public Claude SDK API."""
from __future__ import annotations

import unittest

try:
    from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient, HookMatcher
    from claude_agent_sdk.types import PermissionResultAllow, PermissionResultDeny
except ImportError:  # pragma: no cover - exercised only by the optional-dependency CI job
    ClaudeAgentOptions = None


class ClaudeSDKPublicAPITests(unittest.TestCase):
    @unittest.skipIf(ClaudeAgentOptions is None, "Claude Agent SDK optional extra is not installed")
    def test_adapter_options_match_public_sdk_types(self):
        from portable_cli_mcp.providers.claude_sdk import ClaudeAgentSDKAdapter

        adapter = ClaudeAgentSDKAdapter()
        options = ClaudeAgentOptions(**adapter._options_kwargs())
        self.assertEqual(options.setting_sources, [])
        self.assertTrue(options.strict_mcp_config)
        self.assertIsNotNone(options.can_use_tool)
        self.assertIsInstance(PermissionResultAllow(updated_input={}), PermissionResultAllow)
        self.assertIsInstance(PermissionResultDeny(message="denied"), PermissionResultDeny)

        callback = lambda input_data, tool_use_id, context: {}
        hooks = {"PreToolUse": [HookMatcher(matcher="Bash", hooks=[callback])]}
        ClaudeAgentOptions(hooks=hooks, setting_sources=[], strict_mcp_config=True)

    @unittest.skipIf(ClaudeAgentOptions is None, "Claude Agent SDK optional extra is not installed")
    def test_public_streaming_client_methods_used_by_adapter_exist(self):
        for name in (
            "set_permission_mode", "set_model", "get_context_usage",
            "rewind_files", "stop_task", "get_mcp_status",
            "toggle_mcp_server", "reconnect_mcp_server",
        ):
            self.assertTrue(callable(getattr(ClaudeSDKClient, name, None)), name)


if __name__ == "__main__":
    unittest.main()
