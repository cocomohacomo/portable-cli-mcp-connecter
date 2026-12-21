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



    def test_worker_exit_marks_only_affected_provider_unknown(self):
        claude, _ = self.store.create_run("req-worker-claude", "claude", {})
        agy, _ = self.store.create_run("req-worker-agy", "antigravity", {})
        self.store.transition(claude["run_id"], "persisted")
        self.store.transition(agy["run_id"], "persisted")
        self.assertEqual(self.store.mark_provider_interrupted_unknown("claude"), 1)
        self.assertEqual(self.store.get_run(claude["run_id"])["state"], "unknown")
        self.assertEqual(self.store.get_run(agy["run_id"])["state"], "persisted")

    def test_capability_manifest_persistence_is_idempotent_and_tracks_diffs(self):
        first = {
            "provider_id": "claude",
            "provider_version": "2.0",
            "adapter_version": "0.1",
            "primary_interface": "agent-sdk",
            "detected_at": "2026-12-22T00:00:00+00:00",
            "diagnostics": [],
            "capabilities": [
                {"id": "session.send", "title": "Send", "status": "available",
                 "interface": "agent-sdk", "input_schema": {}, "output_schema": {},
                 "limitations": [], "evidence": []}
            ],
        }
        saved = self.store.save_capability_manifest(first)
        self.assertTrue(saved["changed"])
        second = dict(first, detected_at="2026-12-22T00:01:00+00:00")
        unchanged = self.store.save_capability_manifest(second)
        self.assertFalse(unchanged["changed"])
        changed = dict(second, provider_version="2.1", capabilities=[
            dict(first["capabilities"][0], status="partial"),
            {"id": "session.fork", "title": "Fork", "status": "unknown",
             "interface": "agent-sdk", "input_schema": {}, "output_schema": {},
             "limitations": [], "evidence": []},
        ])
        diff = self.store.save_capability_manifest(changed)
        self.assertTrue(diff["changed"])
        self.assertEqual(diff["changes"]["added"], ["session.fork"])
        self.assertEqual(diff["changes"]["modified"], ["session.send"])
        self.assertTrue(diff["changes"]["provider_version_changed"])
        latest = self.store.get_capability_manifest("claude")
        self.assertEqual(latest["snapshot"]["provider_version"], "2.1")
        self.assertEqual(len(self.store.list_capability_history("claude")), 2)


    def test_schema_v1_database_is_upgraded_to_v2(self):
        import sqlite3

        legacy_path = Path(self.tmp.name) / "legacy.sqlite3"
        legacy = sqlite3.connect(legacy_path)
        try:
            legacy.execute("CREATE TABLE schema_meta (singleton INTEGER PRIMARY KEY, version INTEGER NOT NULL)")
            legacy.execute("INSERT INTO schema_meta(singleton, version) VALUES(1, 1)")
            legacy.commit()
        finally:
            legacy.close()
        upgraded = StateStore(legacy_path)
        with upgraded._connection() as db:
            version = db.execute("SELECT version FROM schema_meta WHERE singleton=1").fetchone()[0]
            table = db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='capability_manifests'"
            ).fetchone()
        self.assertEqual(version, 2)
        self.assertIsNotNone(table)

    def test_integrity_and_backup(self):
        run, _ = self.store.create_run("req-5", "claude", {})
        self.assertEqual(self.store.integrity_check(), ["ok"])
        backup = self.store.backup(Path(self.tmp.name) / "backups" / "state.db")
        self.assertTrue(backup.is_file())
        restored = StateStore(backup)
        self.assertEqual(restored.get_run(run["run_id"])["state"], "accepted")


if __name__ == "__main__":
    unittest.main()
