import tempfile
import unittest
from pathlib import Path

from portable_cli_mcp.store import IdempotencyConflict, StateStore, StoreError


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = StateStore(Path(self.tmp.name) / "state.sqlite3")

    def tearDown(self):
        self.tmp.cleanup()

    def test_request_id_is_idempotent_and_payload_bound(self):
        first, created = self.store.create_run("req-1", "claude", {"prompt": "hello"})
        second, created_again = self.store.create_run("req-1", "claude", {"prompt": "hello"})
        self.assertTrue(created)
        self.assertFalse(created_again)
        self.assertEqual(first["run_id"], second["run_id"])
        with self.assertRaises(IdempotencyConflict):
            self.store.create_run("req-1", "claude", {"prompt": "different"})

    def test_transitions_are_validated_and_events_ordered(self):
        run, _ = self.store.create_run("req-2", "antigravity", {"prompt": "x"})
        self.store.transition(run["run_id"], "persisted")
        self.store.transition(run["run_id"], "starting")
        self.store.transition(run["run_id"], "running", process_id=123)
        events = self.store.get_events(run["run_id"])
        self.assertEqual([event["sequence"] for event in events], [1, 2, 3, 4])
        with self.assertRaises(StoreError):
            self.store.transition(run["run_id"], "accepted")

    def test_event_deduplication(self):
        run, _ = self.store.create_run("req-3", "claude", {})
        first, inserted = self.store.append_event(run["run_id"], "evt-1", "message.delta", {"text": "a"})
        second, inserted_again = self.store.append_event(run["run_id"], "evt-1", "message.delta", {"text": "a"})
        self.assertTrue(inserted)
        self.assertFalse(inserted_again)
        self.assertEqual(first["sequence"], second["sequence"])

    def test_event_payload_redacts_credentials(self):
        run, _ = self.store.create_run("req-redact", "claude", {})
        event, _ = self.store.append_event(
            run["run_id"], "evt-redact", "provider.output",
            {"Authorization": "Bearer abc.def.ghi", "message": "key sk-12345678901234567890"},
        )
        self.assertIn("[REDACTED]", event["payload_json"])
        self.assertNotIn("abc.def.ghi", event["payload_json"])
        self.assertNotIn("sk-12345678901234567890", event["payload_json"])
        duplicate, inserted_again = self.store.append_event(
            run["run_id"], "evt-redact", "provider.output",
            {"Authorization": "Bearer abc.def.ghi", "message": "key sk-12345678901234567890"},
        )
        self.assertFalse(inserted_again)
        self.assertEqual(event["sequence"], duplicate["sequence"])

    def test_event_size_limit_rejects_oversized_payload(self):
        run, _ = self.store.create_run("req-large-event", "claude", {})
        with self.assertRaises(ValueError):
            self.store.append_event(
                run["run_id"], "evt-large", "provider.output", {"text": "x" * 1_100_000}
            )

    def test_restart_marks_active_run_unknown_without_replay(self):
        run, _ = self.store.create_run("req-4", "claude", {})
        self.store.transition(run["run_id"], "persisted")
        self.assertEqual(self.store.mark_interrupted_unknown(), 1)
        self.assertEqual(self.store.get_run(run["run_id"])["state"], "unknown")

    def test_integrity_and_backup(self):
        run, _ = self.store.create_run("req-5", "claude", {})
        self.assertEqual(self.store.integrity_check(), ["ok"])
        backup = self.store.backup(Path(self.tmp.name) / "backups" / "state.db")
        self.assertTrue(backup.is_file())
        restored = StateStore(backup)
        self.assertEqual(restored.get_run(run["run_id"])["state"], "accepted")


if __name__ == "__main__":
    unittest.main()
