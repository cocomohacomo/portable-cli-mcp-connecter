from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from portable_cli_mcp.status_registry import StatusRegistry, StatusRegistryError


class StatusRegistryTests(unittest.TestCase):
    def test_publish_is_atomic_versioned_and_fresh(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = StatusRegistry(Path(tmp) / "runtime-status.json", instance_id="instance-a")
            first = registry.publish("starting", {"ready": False}, now=100.0)
            second = registry.publish("healthy", {"ready": True}, now=101.0)
            current = registry.read(now=102.0)
            self.assertEqual(first["sequence"], 1)
            self.assertEqual(second["sequence"], 2)
            self.assertEqual(current["instance_id"], "instance-a")
            self.assertEqual(current["state"], "healthy")
            self.assertTrue(current["fresh"])
            self.assertEqual(current["heartbeat_age_seconds"], 1.0)
            self.assertEqual(current["health"], {"ready": True})

    def test_expired_heartbeat_is_reported_stale(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = StatusRegistry(Path(tmp) / "runtime-status.json", stale_after_seconds=3)
            registry.publish("healthy", {"ready": True}, now=100.0)
            current = registry.read(now=104.0)
            self.assertFalse(current["fresh"])
            self.assertEqual(current["heartbeat_age_seconds"], 4.0)

    def test_sensitive_health_fields_are_redacted(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = StatusRegistry(Path(tmp) / "runtime-status.json")
            registry.publish("degraded", {
                "ready": False,
                "authorization": "Bearer super-secret-token",
                "detail": "sk-12345678901234567890",
            }, now=100.0)
            current = registry.read(now=100.5)
            self.assertEqual(current["health"]["authorization"], "[REDACTED]")
            self.assertEqual(current["health"]["detail"], "[REDACTED]")

    def test_invalid_state_and_non_json_health_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = StatusRegistry(Path(tmp) / "runtime-status.json")
            with self.assertRaises(ValueError):
                registry.publish("unknown", {"ready": False})
            with self.assertRaises(StatusRegistryError):
                registry.publish("healthy", {"value": object()})
            self.assertIsNone(registry.read())

    def test_corrupt_or_oversized_registry_is_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "runtime-status.json"
            registry = StatusRegistry(path)
            path.write_text("{not-json", encoding="utf-8")
            self.assertIsNone(registry.read())
            path.write_bytes(b"x" * (StatusRegistry.MAX_BYTES + 1))
            self.assertIsNone(registry.read())

    @unittest.skipIf(os.name == "nt", "POSIX file mode assertion")
    def test_registry_file_is_owner_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "runtime-status.json"
            StatusRegistry(path).publish("healthy", {"ready": True})
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
