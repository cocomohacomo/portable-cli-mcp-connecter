"""Crash-conscious SQLite run/event ledger.

The ledger provides idempotent request admission, explicit state transitions,
ordered/deduplicated events, integrity checks, and consistent online backups.
It intentionally does not claim exactly-once execution of external processes.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import tempfile
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


SCHEMA_VERSION = 2
MAX_REQUEST_BYTES = 2_000_000
MAX_EVENT_BYTES = 1_000_000
ACTIVE_STATES = ("accepted", "persisted", "starting", "running", "awaiting_approval", "cancelling")
TERMINAL_STATES = ("succeeded", "failed", "cancelled", "unknown")
ALLOWED_TRANSITIONS = {
    "accepted": {"persisted", "failed", "cancelled", "unknown"},
    "persisted": {"starting", "failed", "cancelled", "unknown"},
    "starting": {"running", "failed", "cancelled", "unknown"},
    "running": {"awaiting_approval", "cancelling", "succeeded", "failed", "cancelled", "unknown"},
    "awaiting_approval": {"running", "cancelling", "failed", "cancelled", "unknown"},
    "cancelling": {"cancelled", "failed", "unknown"},
    "succeeded": set(), "failed": set(), "cancelled": set(), "unknown": set(),
}


class StoreError(RuntimeError):
    pass


class IdempotencyConflict(StoreError):
    """A request_id was reused with a different request payload."""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


_SENSITIVE_KEY_PARTS = ("token", "secret", "password", "api_key", "apikey",
                        "authorization", "cookie", "credential", "private_key")
_BEARER_PATTERN = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]+=*")
_API_KEY_PATTERN = re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b")


def redact_sensitive(value: Any) -> Any:
    """Best-effort structured redaction before events become durable."""
    if isinstance(value, dict):
        clean = {}
        for key, item in value.items():
            normalized = str(key).lower().replace("-", "_")
            clean[key] = "[REDACTED]" if any(part in normalized for part in _SENSITIVE_KEY_PARTS) else redact_sensitive(item)
        return clean
    if isinstance(value, list):
        return [redact_sensitive(item) for item in value]
    if isinstance(value, tuple):
        return [redact_sensitive(item) for item in value]
    if isinstance(value, str):
        return _API_KEY_PATTERN.sub("[REDACTED]", _BEARER_PATTERN.sub("Bearer [REDACTED]", value))
    return value


class StateStore:
    def __init__(self, path: str | Path, busy_timeout_ms: int = 5000) -> None:
        self.path = Path(path)
        self.busy_timeout_ms = busy_timeout_ms
        self._lock = threading.RLock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            self.path, timeout=self.busy_timeout_ms / 1000, isolation_level=None
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute(f"PRAGMA busy_timeout={int(self.busy_timeout_ms)}")
        connection.execute("PRAGMA synchronous=FULL")
        return connection

    @contextmanager
    def _connection(self):
        connection = self._connect()
        try:
            yield connection
        finally:
            connection.close()

    def _initialize(self) -> None:
        with self._lock, self._connection() as db:
            journal_mode = db.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            if str(journal_mode).lower() != "wal":
                raise StoreError(f"SQLite WAL mode unavailable; active mode is {journal_mode!r}")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS schema_meta (
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                    version INTEGER NOT NULL
                );
                INSERT OR IGNORE INTO schema_meta(singleton, version) VALUES(1, 2);
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    request_id TEXT NOT NULL UNIQUE,
                    payload_digest TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    state TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    process_id INTEGER,
                    provider_session_id TEXT,
                    error_code TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_runs_state ON runs(state);
                CREATE TABLE IF NOT EXISTS events (
                    event_id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
                    sequence INTEGER NOT NULL,
                    event_type TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    UNIQUE(run_id, sequence)
                );
                CREATE TABLE IF NOT EXISTS capability_manifests (
                    manifest_id TEXT PRIMARY KEY,
                    provider_id TEXT NOT NULL,
                    provider_version TEXT NOT NULL,
                    adapter_version TEXT NOT NULL,
                    fingerprint TEXT NOT NULL,
                    detected_at TEXT NOT NULL,
                    snapshot_json TEXT NOT NULL,
                    previous_fingerprint TEXT,
                    change_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE(provider_id, fingerprint)
                );
                CREATE INDEX IF NOT EXISTS idx_capability_history
                    ON capability_manifests(provider_id, created_at DESC);
                CREATE TABLE IF NOT EXISTS capability_verifications (
                    provider_id TEXT NOT NULL,
                    capability_id TEXT NOT NULL,
                    environment_fingerprint TEXT NOT NULL,
                    evidence TEXT NOT NULL,
                    verified_at TEXT NOT NULL,
                    PRIMARY KEY(provider_id, capability_id)
                );
            """)
            version = db.execute("SELECT version FROM schema_meta WHERE singleton=1").fetchone()[0]
            if version == 1:
                db.executescript("""
                    CREATE TABLE IF NOT EXISTS capability_manifests (
                        manifest_id TEXT PRIMARY KEY,
                        provider_id TEXT NOT NULL,
                        provider_version TEXT NOT NULL,
                        adapter_version TEXT NOT NULL,
                        fingerprint TEXT NOT NULL,
                        detected_at TEXT NOT NULL,
                        snapshot_json TEXT NOT NULL,
                        previous_fingerprint TEXT,
                        change_json TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        UNIQUE(provider_id, fingerprint)
                    );
                    CREATE INDEX IF NOT EXISTS idx_capability_history
                        ON capability_manifests(provider_id, created_at DESC);
                    UPDATE schema_meta SET version=2 WHERE singleton=1;
                """)
                version = 2
            if version != SCHEMA_VERSION:
                raise StoreError(f"Unsupported database schema version: {version}")

    @staticmethod
    def _json(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    def create_run(self, request_id: str, provider: str, payload: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        if not request_id or len(request_id) > 200:
            raise ValueError("request_id must contain 1..200 characters")
        if not provider or len(provider) > 80:
            raise ValueError("provider must contain 1..80 characters")
        serialized_payload = self._json(payload).encode("utf-8")
        if len(serialized_payload) > MAX_REQUEST_BYTES:
            raise ValueError("request payload exceeds the configured safety limit")
        digest = hashlib.sha256(serialized_payload).hexdigest()
        now, run_id = utc_now(), str(uuid.uuid4())
        with self._lock, self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM runs WHERE request_id=?", (request_id,)).fetchone()
            if row:
                if row["payload_digest"] != digest or row["provider"] != provider:
                    db.rollback()
                    raise IdempotencyConflict("request_id already exists with a different payload")
                db.commit()
                return dict(row), False
            db.execute(
                "INSERT INTO runs(run_id,request_id,payload_digest,provider,state,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (run_id, request_id, digest, provider, "accepted", now, now),
            )
            db.execute(
                "INSERT INTO events(event_id,run_id,sequence,event_type,created_at,payload_json) "
                "VALUES(?,?,?,?,?,?)",
                (str(uuid.uuid4()), run_id, 1, "run.accepted", now, self._json({"provider": provider})),
            )
            db.commit()
            return self.get_run(run_id), True

    def transition(self, run_id: str, new_state: str, *, error_code: str | None = None,
                   process_id: int | None = None, provider_session_id: str | None = None) -> dict[str, Any]:
        if new_state not in ALLOWED_TRANSITIONS:
            raise ValueError(f"Unknown run state: {new_state}")
        now = utc_now()
        with self._lock, self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT state FROM runs WHERE run_id=?", (run_id,)).fetchone()
            if row is None:
                db.rollback()
                raise StoreError(f"Run not found: {run_id}")
            old_state = row["state"]
            if new_state == old_state:
                db.commit()
                return self.get_run(run_id)
            if new_state not in ALLOWED_TRANSITIONS[old_state]:
                db.rollback()
                raise StoreError(f"Invalid run transition: {old_state} -> {new_state}")
            db.execute(
                "UPDATE runs SET state=?,updated_at=?,error_code=COALESCE(?,error_code),"
                "process_id=COALESCE(?,process_id),provider_session_id=COALESCE(?,provider_session_id) "
                "WHERE run_id=?",
                (new_state, now, error_code, process_id, provider_session_id, run_id),
            )
            sequence = db.execute(
                "SELECT COALESCE(MAX(sequence),0)+1 FROM events WHERE run_id=?", (run_id,)
            ).fetchone()[0]
            db.execute(
                "INSERT INTO events(event_id,run_id,sequence,event_type,created_at,payload_json) "
                "VALUES(?,?,?,?,?,?)",
                (str(uuid.uuid4()), run_id, sequence, f"run.{new_state}", now,
                 self._json({"from": old_state, "to": new_state, "error_code": error_code})),
            )
            db.commit()
            return self.get_run(run_id)

    def append_event(self, run_id: str, event_id: str, event_type: str,
                     payload: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        if not event_id or not event_type:
            raise ValueError("event_id and event_type are required")
        with self._lock, self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute("SELECT * FROM events WHERE event_id=?", (event_id,)).fetchone()
            if existing:
                if (existing["run_id"] != run_id or existing["event_type"] != event_type
                        or existing["payload_json"] != self._json(redact_sensitive(payload))):
                    db.rollback()
                    raise StoreError("event_id was reused with conflicting event data")
                db.commit()
                return dict(existing), False
            if db.execute("SELECT 1 FROM runs WHERE run_id=?", (run_id,)).fetchone() is None:
                db.rollback()
                raise StoreError(f"Run not found: {run_id}")
            sequence = db.execute(
                "SELECT COALESCE(MAX(sequence),0)+1 FROM events WHERE run_id=?", (run_id,)
            ).fetchone()[0]
            safe_payload = redact_sensitive(payload)
            serialized_payload = self._json(safe_payload)
            if len(serialized_payload.encode("utf-8")) > MAX_EVENT_BYTES:
                db.rollback()
                raise ValueError("event payload exceeds the configured safety limit")
            row = (event_id, run_id, sequence, event_type, utc_now(), serialized_payload)
            db.execute(
                "INSERT INTO events(event_id,run_id,sequence,event_type,created_at,payload_json) "
                "VALUES(?,?,?,?,?,?)", row
            )
            db.commit()
            return dict(zip(("event_id", "run_id", "sequence", "event_type", "created_at", "payload_json"), row)), True

    def get_run(self, run_id: str) -> dict[str, Any]:
        with self._lock, self._connection() as db:
            row = db.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
            if row is None:
                raise StoreError(f"Run not found: {run_id}")
            return dict(row)

    def get_run_by_request_id(self, request_id: str) -> dict[str, Any]:
        with self._lock, self._connection() as db:
            row = db.execute("SELECT * FROM runs WHERE request_id=?", (request_id,)).fetchone()
            if row is None:
                raise StoreError(f"Run not found for request_id: {request_id}")
            return dict(row)

    def list_runs(self, provider: str, limit: int = 10) -> list[dict[str, Any]]:
        """Most recent runs first."""
        with self._lock, self._connection() as db:
            return [dict(row) for row in db.execute(
                "SELECT * FROM runs WHERE provider=? ORDER BY created_at DESC, rowid DESC LIMIT ?", (provider, limit))]

    def get_events(self, run_id: str, after_sequence: int = 0, limit: int = 500) -> list[dict[str, Any]]:
        if not 1 <= limit <= 5000:
            raise ValueError("limit must be between 1 and 5000")
        with self._lock, self._connection() as db:
            rows = db.execute(
                "SELECT * FROM events WHERE run_id=? AND sequence>? ORDER BY sequence LIMIT ?",
                (run_id, after_sequence, limit),
            ).fetchall()
            return [dict(row) for row in rows]

    def mark_interrupted_unknown(self) -> int:
        """Never replay an operation whose external process outcome cannot be proven."""
        placeholders = ",".join("?" for _ in ACTIVE_STATES)
        with self._lock, self._connection() as db:
            rows = db.execute(
                f"SELECT run_id FROM runs WHERE state IN ({placeholders})",
                ACTIVE_STATES,
            ).fetchall()
        # Transition outside the read connection to avoid nested SQLite write locks.
        count = 0
        for row in rows:
            self.transition(row["run_id"], "unknown", error_code="runtime_restarted")
            count += 1
        return count


    def mark_provider_interrupted_unknown(self, provider: str) -> int:
        """Mark only one crashed provider's uncertain in-flight runs UNKNOWN."""
        if not provider or len(provider) > 80:
            raise ValueError("provider must contain 1..80 characters")
        placeholders = ",".join("?" for _ in ACTIVE_STATES)
        with self._lock, self._connection() as db:
            rows = db.execute(
                f"SELECT run_id FROM runs WHERE provider=? AND state IN ({placeholders})",
                (provider, *ACTIVE_STATES),
            ).fetchall()
        count = 0
        for row in rows:
            self.transition(row["run_id"], "unknown", error_code="worker_exited")
            count += 1
        return count

    def save_capability_manifest(self, manifest: dict[str, Any]) -> dict[str, Any]:
        """Persist a sanitized capability snapshot and its versioned diff atomically."""
        required = ("provider_id", "provider_version", "adapter_version", "detected_at", "capabilities")
        if not isinstance(manifest, dict) or any(key not in manifest for key in required):
            raise ValueError("capability manifest is missing required fields")
        safe = redact_sensitive(manifest)
        serialized = self._json(safe)
        if len(serialized.encode("utf-8")) > MAX_EVENT_BYTES:
            raise ValueError("capability manifest exceeds the configured safety limit")
        fingerprint_payload = dict(safe)
        fingerprint_payload.pop("detected_at", None)
        fingerprint = hashlib.sha256(self._json(fingerprint_payload).encode("utf-8")).hexdigest()
        provider_id = str(safe["provider_id"])
        now = utc_now()
        with self._lock, self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                "SELECT * FROM capability_manifests WHERE provider_id=? AND fingerprint=?",
                (provider_id, fingerprint),
            ).fetchone()
            if existing:
                db.commit()
                return {
                    "manifest_id": existing["manifest_id"],
                    "provider_id": provider_id,
                    "fingerprint": fingerprint,
                    "changed": False,
                    "changes": json.loads(existing["change_json"]),
                }
            previous = db.execute(
                "SELECT * FROM capability_manifests WHERE provider_id=? ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (provider_id,),
            ).fetchone()
            old_snapshot = json.loads(previous["snapshot_json"]) if previous else None
            old_items = {item["id"]: item for item in (old_snapshot or {}).get("capabilities", [])}
            new_items = {item["id"]: item for item in safe.get("capabilities", [])}
            changes = {
                "added": sorted(set(new_items) - set(old_items)),
                "removed": sorted(set(old_items) - set(new_items)),
                "modified": sorted(
                    key for key in set(old_items) & set(new_items)
                    if old_items[key] != new_items[key]
                ),
                "provider_version_changed": bool(
                    previous and previous["provider_version"] != str(safe["provider_version"])
                ),
                "adapter_version_changed": bool(
                    previous and previous["adapter_version"] != str(safe["adapter_version"])
                ),
            }
            manifest_id = str(uuid.uuid4())
            db.execute(
                """INSERT INTO capability_manifests
                   (manifest_id,provider_id,provider_version,adapter_version,fingerprint,
                    detected_at,snapshot_json,previous_fingerprint,change_json,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (manifest_id, provider_id, str(safe["provider_version"]),
                 str(safe["adapter_version"]), fingerprint, str(safe["detected_at"]),
                 serialized, previous["fingerprint"] if previous else None,
                 self._json(changes), now),
            )
            db.commit()
            return {
                "manifest_id": manifest_id,
                "provider_id": provider_id,
                "fingerprint": fingerprint,
                "changed": True,
                "changes": changes,
            }

    def save_capability_verification(
        self, provider_id: str, capability_id: str, environment_fingerprint: str, evidence: str
    ) -> None:
        """Record that a behavioral probe passed in one exact environment."""
        if not environment_fingerprint:
            raise ValueError("a verification requires an environment fingerprint")
        with self._lock, self._connection() as db:
            db.execute(
                """INSERT OR REPLACE INTO capability_verifications
                   (provider_id,capability_id,environment_fingerprint,evidence,verified_at)
                   VALUES(?,?,?,?,?)""",
                (provider_id, capability_id, environment_fingerprint, evidence, utc_now()),
            )

    def delete_capability_verification(self, provider_id: str, capability_id: str) -> None:
        with self._lock, self._connection() as db:
            db.execute(
                "DELETE FROM capability_verifications WHERE provider_id=? AND capability_id=?",
                (provider_id, capability_id),
            )

    def list_capability_verifications(
        self, provider_id: str, environment_fingerprint: str
    ) -> list[dict[str, Any]]:
        """Return verifications that apply to exactly this environment."""
        with self._lock, self._connection() as db:
            rows = db.execute(
                """SELECT * FROM capability_verifications
                   WHERE provider_id=? AND environment_fingerprint=? ORDER BY capability_id""",
                (provider_id, environment_fingerprint),
            ).fetchall()
            return [dict(row) for row in rows]

    def get_capability_manifest(self, provider_id: str) -> dict[str, Any] | None:
        with self._lock, self._connection() as db:
            row = db.execute(
                "SELECT * FROM capability_manifests WHERE provider_id=? ORDER BY created_at DESC LIMIT 1",
                (provider_id,),
            ).fetchone()
            if row is None:
                return None
            result = dict(row)
            result["snapshot"] = json.loads(result.pop("snapshot_json"))
            result["changes"] = json.loads(result.pop("change_json"))
            return result

    def list_latest_capability_snapshots(self) -> list[dict[str, Any]]:
        """Return one latest manifest snapshot per provider, for read-only restoration."""
        with self._lock, self._connection() as db:
            rows = db.execute(
                """SELECT snapshot_json FROM capability_manifests AS current
                   WHERE manifest_id=(SELECT manifest_id FROM capability_manifests
                                     WHERE provider_id=current.provider_id
                                     ORDER BY created_at DESC, rowid DESC LIMIT 1)"""
            ).fetchall()
            return [json.loads(row["snapshot_json"]) for row in rows]

    def list_capability_history(self, provider_id: str, limit: int = 50) -> list[dict[str, Any]]:
        if not 1 <= limit <= 500:
            raise ValueError("limit must be between 1 and 500")
        with self._lock, self._connection() as db:
            rows = db.execute(
                """SELECT manifest_id,provider_id,provider_version,adapter_version,
                          fingerprint,detected_at,previous_fingerprint,change_json,created_at
                   FROM capability_manifests WHERE provider_id=?
                   ORDER BY created_at DESC, rowid DESC LIMIT ?""",
                (provider_id, limit),
            ).fetchall()
            return [
                {**dict(row), "changes": json.loads(row["change_json"])}
                for row in rows
            ]

    def integrity_check(self) -> list[str]:
        with self._lock, self._connection() as db:
            return [row[0] for row in db.execute("PRAGMA integrity_check").fetchall()]

    def checkpoint(self) -> tuple[int, int, int]:
        """Checkpoint the WAL before safe USB removal."""
        with self._lock, self._connection() as db:
            row = db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            return int(row[0]), int(row[1]), int(row[2])

    def backup(self, destination: str | Path) -> Path:
        destination = Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(prefix=f".{destination.name}.", suffix=".tmp",
                                         dir=destination.parent)
        os.close(fd)
        try:
            with self._lock, self._connection() as source:
                target = sqlite3.connect(temp_name)
                try:
                    source.backup(target)
                    check = target.execute("PRAGMA integrity_check").fetchone()[0]
                    if check != "ok":
                        raise StoreError(f"Backup integrity check failed: {check}")
                finally:
                    target.close()
            with open(temp_name, "r+b") as stream:
                os.fsync(stream.fileno())
            os.replace(temp_name, destination)
            try:
                dir_fd = os.open(destination.parent, os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            except OSError:
                pass
            return destination
        except BaseException:
            try:
                os.unlink(temp_name)
            except FileNotFoundError:
                pass
            raise
