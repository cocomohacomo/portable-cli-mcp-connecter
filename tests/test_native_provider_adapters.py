"""Tests for native provider adapter foundations without vendor credentials."""
from __future__ import annotations

import asyncio
import sys
import unittest

from portable_cli_mcp.capabilities import CapabilityStatus
from portable_cli_mcp.providers.antigravity_acp import ACPStdioClient, AntigravityACPAdapter
from portable_cli_mcp.providers.claude_sdk import ClaudeAgentSDKAdapter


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

    def test_antigravity_manifest_is_fail_closed(self):
        async def run():
            manifest = await AntigravityACPAdapter().detect_capabilities()
            self.assertEqual(manifest.provider_id, "antigravity")
            self.assertTrue(manifest.capabilities)
            self.assertTrue(all(c.status is CapabilityStatus.UNKNOWN for c in manifest.capabilities))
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
