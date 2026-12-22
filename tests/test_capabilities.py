import unittest

import tempfile
from pathlib import Path

from portable_cli_mcp.store import StateStore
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

    def test_persisted_manifests_restore_as_stale_and_non_executable(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.sqlite3")
            store.save_capability_manifest(provider().to_dict())
            restored = CapabilityRegistry()
            self.assertEqual(restored.restore_from_store(store, stale=True), 1)
            item = restored.resolve("claude", "session.send", require_available=False)
            self.assertEqual(item.status, CapabilityStatus.UNKNOWN)
            with self.assertRaises(CapabilityUnavailable):
                restored.resolve("claude", "session.send")

    def test_schema_is_detached_from_caller_mutation(self):
        schema = {"type": "object"}
        item = Capability("session.send", "Send", input_schema=schema)
        schema["type"] = "string"
        self.assertEqual(item.input_schema["type"], "object")


if __name__ == "__main__":
    unittest.main()


class BehavioralEvidenceTests(unittest.TestCase):
    def test_records_runtime_success_only_for_available_capabilities(self):
        registry = CapabilityRegistry()
        provider = ProviderCapabilities(
            provider_id="fake", provider_version="1", adapter_version="test",
            primary_interface="fake-native",
            capabilities=(Capability("session.send", "Send", status=CapabilityStatus.AVAILABLE),),
        )
        registry.register(provider)
        updated = registry.record_behavioral_verification(
            "fake", "session.send", success=True, evidence="invoke:session.send:request_id=r1"
        )
        self.assertEqual(updated.get("session.send").status, CapabilityStatus.AVAILABLE)
        self.assertIn(
            "runtime-success:invoke:session.send:request_id=r1",
            updated.get("session.send").evidence,
        )

    def test_does_not_promote_unknown_capability(self):
        registry = CapabilityRegistry()
        registry.register(ProviderCapabilities(
            provider_id="fake", provider_version="1", adapter_version="test",
            primary_interface="fake-native",
            capabilities=(Capability("session.send", "Send", status=CapabilityStatus.UNKNOWN),),
        ))
        with self.assertRaises(CapabilityUnavailable):
            registry.record_behavioral_verification(
                "fake", "session.send", success=True, evidence="invoke:r1"
            )

    def test_rejects_oversized_evidence(self):
        registry = CapabilityRegistry()
        registry.register(ProviderCapabilities(
            provider_id="fake", provider_version="1", adapter_version="test",
            primary_interface="fake-native",
            capabilities=(Capability("session.send", "Send", status=CapabilityStatus.AVAILABLE),),
        ))
        with self.assertRaises(CapabilityError):
            registry.record_behavioral_verification(
                "fake", "session.send", success=True, evidence="x" * 513
            )
