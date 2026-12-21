import tempfile
import unittest
from pathlib import Path

from portable_cli_mcp.adapter import AdapterHealth, AdapterHost, AdapterRequest, AdapterResult
from portable_cli_mcp.bridge import SessionEventBridge
from portable_cli_mcp.capabilities import Capability, CapabilityRegistry, CapabilityStatus, ProviderCapabilities
from portable_cli_mcp.gateway import GatewayAuthorizationError, MCPGatewayService
from portable_cli_mcp.store import StateStore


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
        if False:
            yield None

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
        self.assertEqual([tool["name"] for tool in tools], ["demo__session__send"])
        self.assertEqual(tools[0]["inputSchema"]["properties"]["arguments"]["type"], "object")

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

    async def test_capability_read_is_scoped(self):
        self.assertEqual(len(self.gateway.read_capabilities("valid")["providers"]), 1)
        self.assertEqual(self.gateway.read_capabilities("invalid")["providers"], [])


if __name__ == "__main__":
    unittest.main()
