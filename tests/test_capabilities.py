import unittest

from portable_cli_mcp.capabilities import (
    Capability,
    CapabilityError,
    CapabilityRegistry,
    CapabilityStatus,
    CapabilityUnavailable,
    ProviderCapabilities,
    ProviderNotFound,
)


def provider(status=CapabilityStatus.AVAILABLE):
    return ProviderCapabilities(
        provider_id="claude",
        provider_version="2.x",
        adapter_version="0.1",
        primary_interface="agent-sdk",
        capabilities=(
            Capability(
                capability_id="session.send",
                title="Send a message",
                status=status,
                interface="agent-sdk",
                input_schema={"type": "object", "required": ["prompt"]},
            ),
        ),
    )


class CapabilityRegistryTests(unittest.TestCase):
    def test_resolves_only_verified_available_capabilities(self):
        registry = CapabilityRegistry()
        registry.register(provider())
        self.assertTrue(registry.resolve("claude", "session.send").executable)

    def test_unknown_or_partial_capability_fails_closed(self):
        for status in (CapabilityStatus.UNKNOWN, CapabilityStatus.PARTIAL, CapabilityStatus.UNAVAILABLE):
            registry = CapabilityRegistry()
            registry.register(provider(status))
            with self.assertRaises(CapabilityUnavailable):
                registry.resolve("claude", "session.send")

    def test_metadata_can_be_inspected_without_enabling_execution(self):
        registry = CapabilityRegistry()
        registry.register(provider(CapabilityStatus.UNKNOWN))
        item = registry.resolve("claude", "session.send", require_available=False)
        self.assertEqual(item.status, CapabilityStatus.UNKNOWN)
        self.assertFalse(item.executable)

    def test_duplicate_provider_requires_explicit_replace(self):
        registry = CapabilityRegistry()
        registry.register(provider())
        with self.assertRaises(CapabilityError):
            registry.register(provider())
        registry.register(provider(CapabilityStatus.PARTIAL), replace=True)
        self.assertEqual(registry.get_provider("claude").get("session.send").status, CapabilityStatus.PARTIAL)

    def test_duplicate_capability_ids_are_rejected(self):
        item = Capability(capability_id="session.send", title="Send")
        with self.assertRaises(CapabilityError):
            ProviderCapabilities("claude", "2", "1", "sdk", (item, item))

    def test_unknown_provider_is_explicit(self):
        with self.assertRaises(ProviderNotFound):
            CapabilityRegistry().get_provider("missing")

    def test_schema_is_detached_from_caller_mutation(self):
        schema = {"type": "object"}
        item = Capability("session.send", "Send", input_schema=schema)
        schema["type"] = "string"
        self.assertEqual(item.input_schema["type"], "object")


if __name__ == "__main__":
    unittest.main()
