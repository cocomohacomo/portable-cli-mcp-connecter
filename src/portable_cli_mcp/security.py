"""Durable bearer-token and human-approval brokers.

Only token digests are stored. Approval decisions are explicit, time-bounded,
and fail closed when no operator decision arrives.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable

from .store import redact_sensitive


class SecurityError(RuntimeError):
    pass


def scope_allows(granted: Iterable[str], scope: str) -> bool:
    """Match an exact scope, ``*``, or a ``provider:*`` wildcard."""
    return any(
        item in (scope, "*") or (item.endswith(":*") and scope.startswith(item[:-1]))
        for item in granted
    )


class HostCredentialBroker:
    """Host-bound credentials stored only through a recognized OS keyring backend."""

    SERVICE = "portable-cli-mcp-connecter"
    _TRUSTED_BACKENDS = (
        "keyring.backends.Windows",
        "keyring.backends.SecretService", "keyring.backends.kwallet",
    )

    @classmethod
    def _keyring(cls):
        try:
            import keyring
        except ImportError as exc:
            raise SecurityError("host credential storage requires the optional keyring extra") from exc
        backend = keyring.get_keyring()
        module = type(backend).__module__
        if not any(module == prefix or module.startswith(prefix + ".")
                   for prefix in cls._TRUSTED_BACKENDS):
            raise SecurityError("refusing non-OS or unrecognized keyring backend")
        if getattr(backend, "priority", 0) <= 0:
            raise SecurityError("no usable host OS secure credential store is available")
        return keyring

    @staticmethod
    def _account(provider: str, credential_id: str) -> str:
        if not isinstance(provider, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", provider):
            raise ValueError("provider must be a lowercase identifier")
        if not isinstance(credential_id, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", credential_id):
            raise ValueError("credential_id must be 1-64 safe identifier characters")
        return f"{provider}/{credential_id}"

    @staticmethod
    def _validate_secret(secret: str) -> None:
        if not isinstance(secret, str) or not secret or "\x00" in secret:
            raise ValueError("credential must be a non-empty bounded string")
        try:
            encoded = secret.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError("credential must be valid UTF-8 text") from exc
        if len(encoded) > 16_384:
            raise ValueError("credential must be a non-empty bounded string")

    @staticmethod
    def _same_secret(left: str | None, right: str) -> bool:
        return (
            isinstance(left, str)
            and secrets.compare_digest(left.encode("utf-8"), right.encode("utf-8"))
        )

    def set(self, provider: str, credential_id: str, secret: str) -> None:
        """Store a credential and verify the OS keyring accepted the exact value."""
        account = self._account(provider, credential_id)
        self._validate_secret(secret)
        keyring = self._keyring()
        previous = keyring.get_password(self.SERVICE, account)
        try:
            keyring.set_password(self.SERVICE, account, secret)
            stored = keyring.get_password(self.SERVICE, account)
            if not self._same_secret(stored, secret):
                raise SecurityError("host credential store did not verify the stored value")
        except Exception as exc:
            try:
                if previous is None:
                    try:
                        keyring.delete_password(self.SERVICE, account)
                    except Exception:
                        pass
                    if keyring.get_password(self.SERVICE, account) is not None:
                        raise SecurityError("new credential could not be removed during rollback")
                else:
                    keyring.set_password(self.SERVICE, account, previous)
                    if not self._same_secret(keyring.get_password(self.SERVICE, account), previous):
                        raise SecurityError("previous credential could not be restored")
            except Exception as rollback_error:
                raise SecurityError("credential write failed and rollback could not be verified") from rollback_error
            if isinstance(exc, SecurityError):
                raise
            raise SecurityError("credential write failed; previous value was restored") from exc

    def rotate(
        self, provider: str, credential_id: str, new_secret: str,
        *, expected_previous: str | None = None,
    ) -> bool:
        """Replace an existing credential with an expected-current guard and verified rollback."""
        account = self._account(provider, credential_id)
        self._validate_secret(new_secret)
        if expected_previous is not None:
            self._validate_secret(expected_previous)
        keyring = self._keyring()
        previous = keyring.get_password(self.SERVICE, account)
        if previous is None:
            raise SecurityError("credential does not exist; use credential-set first")
        if expected_previous is not None and not self._same_secret(previous, expected_previous):
            raise SecurityError("credential changed since it was last read")
        if self._same_secret(previous, new_secret):
            return False
        try:
            keyring.set_password(self.SERVICE, account, new_secret)
            if not self._same_secret(keyring.get_password(self.SERVICE, account), new_secret):
                raise SecurityError("host credential store did not verify the rotated value")
        except Exception as exc:
            try:
                keyring.set_password(self.SERVICE, account, previous)
                if not self._same_secret(keyring.get_password(self.SERVICE, account), previous):
                    raise SecurityError("previous credential could not be restored")
            except Exception as rollback_error:
                raise SecurityError("credential rotation failed and rollback could not be verified") from rollback_error
            raise SecurityError("credential rotation failed; previous value was restored") from exc
        return True

    def get(self, provider: str, credential_id: str) -> str | None:
        account = self._account(provider, credential_id)
        return self._keyring().get_password(self.SERVICE, account)

    def exists(self, provider: str, credential_id: str) -> bool:
        return self.get(provider, credential_id) is not None

    def delete(self, provider: str, credential_id: str) -> bool:
        account = self._account(provider, credential_id)
        keyring = self._keyring()
        if keyring.get_password(self.SERVICE, account) is None:
            return False
        keyring.delete_password(self.SERVICE, account)
        if keyring.get_password(self.SERVICE, account) is not None:
            raise SecurityError("host credential store did not verify credential deletion")
        return True


class TokenBroker:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        with self._connect() as db:
            mode = db.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            if str(mode).lower() != "wal":
                raise SecurityError("token database requires SQLite WAL mode")
            db.execute("""CREATE TABLE IF NOT EXISTS access_tokens(
                token_hash TEXT PRIMARY KEY, token_id TEXT NOT NULL UNIQUE,
                scopes_json TEXT NOT NULL, created_at REAL NOT NULL,
                expires_at REAL, revoked_at REAL)""")
            db.execute("CREATE INDEX IF NOT EXISTS idx_access_tokens_expiry ON access_tokens(expires_at)")

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=5000")
        db.execute("PRAGMA synchronous=FULL")
        try:
            yield db
        finally:
            db.close()

    @staticmethod
    def _digest(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def issue(self, scopes: Iterable[str], *, ttl_seconds: int | None = None) -> tuple[str, str]:
        normalized = sorted(set(scopes))
        if not normalized or any(not isinstance(s, str) or not s or len(s) > 240 for s in normalized):
            raise ValueError("at least one valid scope is required")
        if ttl_seconds is not None and not 60 <= ttl_seconds <= 31_536_000:
            raise ValueError("ttl_seconds must be between 60 and one year")
        token = "pcmc_" + secrets.token_urlsafe(36)
        token_id = secrets.token_hex(12)
        now = time.time()
        expiry = None if ttl_seconds is None else now + ttl_seconds
        with self._lock, self._connect() as db:
            db.execute("INSERT INTO access_tokens VALUES(?,?,?,?,?,NULL)",
                       (self._digest(token), token_id, json.dumps(normalized), now, expiry))
        return token, token_id

    def authenticate(self, token: str) -> bool:
        if not isinstance(token, str) or not token:
            return False
        with self._connect() as db:
            row = db.execute("SELECT expires_at,revoked_at FROM access_tokens WHERE token_hash=?",
                             (self._digest(token),)).fetchone()
        return bool(row is not None and row["revoked_at"] is None and
                    (row["expires_at"] is None or row["expires_at"] > time.time()))

    def authorize(self, token: str, scope: str) -> bool:
        if not isinstance(token, str) or not token or not isinstance(scope, str):
            return False
        with self._connect() as db:
            row = db.execute("SELECT scopes_json,expires_at,revoked_at FROM access_tokens WHERE token_hash=?",
                             (self._digest(token),)).fetchone()
        if row is None or row["revoked_at"] is not None:
            return False
        if row["expires_at"] is not None and row["expires_at"] <= time.time():
            return False
        return scope_allows(json.loads(row["scopes_json"]), scope)

    def revoke(self, token_id: str) -> bool:
        with self._lock, self._connect() as db:
            cur = db.execute("UPDATE access_tokens SET revoked_at=? WHERE token_id=? AND revoked_at IS NULL",
                             (time.time(), token_id))
            return cur.rowcount == 1

    def revoke_all(self) -> int:
        with self._lock, self._connect() as db:
            cur = db.execute("UPDATE access_tokens SET revoked_at=? WHERE revoked_at IS NULL", (time.time(),))
            return cur.rowcount


class ApprovalBroker:
    """Persistent approval queue; callers must explicitly decide allow or deny."""

    def __init__(self, path: str | Path, *, poll_interval: float = 0.1) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.poll_interval = poll_interval
        with self._connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("""CREATE TABLE IF NOT EXISTS approvals(
                approval_id TEXT PRIMARY KEY, provider TEXT NOT NULL, request_id TEXT NOT NULL,
                details_json TEXT NOT NULL, state TEXT NOT NULL, created_at REAL NOT NULL,
                expires_at REAL NOT NULL, decided_at REAL, decision_json TEXT)""")
            db.execute("CREATE INDEX IF NOT EXISTS idx_approvals_state ON approvals(state,created_at)")

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        db.execute("PRAGMA busy_timeout=5000")
        db.execute("PRAGMA synchronous=FULL")
        try:
            yield db
        finally:
            db.close()

    async def request(self, provider: str, request_id: str, details: dict[str, Any],
                      *, timeout: float = 120.0) -> dict[str, Any]:
        if not 1 <= timeout <= 3600:
            raise ValueError("approval timeout must be between 1 and 3600 seconds")
        approval_id = secrets.token_urlsafe(18)
        now = time.time()
        with self._connect() as db:
            db.execute("INSERT INTO approvals VALUES(?,?,?,?,?,?,?,NULL,NULL)",
                       (approval_id, provider, request_id, json.dumps(redact_sensitive(details), ensure_ascii=False),
                        "pending", now, now + timeout))
        deadline = now + timeout
        while time.time() < deadline:
            with self._connect() as db:
                row = db.execute("SELECT state,decision_json,expires_at FROM approvals WHERE approval_id=?",
                                 (approval_id,)).fetchone()
            if row and row[0] in ("approved", "denied"):
                return json.loads(row[1] or "{}")
            if row and (row[0] == "expired" or row[2] <= time.time()):
                break  # Withdrawn with its run, or too late.
            try:
                await asyncio.sleep(self.poll_interval)
            except asyncio.CancelledError:
                self._expire(approval_id)  # Nobody waits for the decision any more.
                raise
        self._expire(approval_id)
        raise TimeoutError("approval decision was not received before expiry")

    def _expire(self, approval_id: str) -> None:
        with self._connect() as db:
            db.execute("UPDATE approvals SET state='expired' WHERE approval_id=? AND state='pending'",
                       (approval_id,))

    def withdraw(self, provider: str, request_id: str) -> None:
        """Close the open requests of a run that was stopped."""
        with self._connect() as db:
            db.execute("""UPDATE approvals SET state='expired'
                WHERE provider=? AND request_id=? AND state='pending'""", (provider, request_id))

    def decide(self, approval_id: str, *, allow: bool, decision: dict[str, Any] | None = None) -> bool:
        if not isinstance(allow, bool):
            raise TypeError("allow must be bool")
        state = "approved" if allow else "denied"
        payload = dict(decision or {})
        payload["allow"] = allow
        with self._connect() as db:
            cur = db.execute("""UPDATE approvals SET state=?,decided_at=?,decision_json=?
                WHERE approval_id=? AND state='pending' AND expires_at>?""",
                (state, time.time(), json.dumps(payload, ensure_ascii=False), approval_id, time.time()))
            return cur.rowcount == 1

    def pending(self, *, limit: int = 100) -> list[dict[str, Any]]:
        if not 1 <= limit <= 1000:
            raise ValueError("limit must be between 1 and 1000")
        with self._connect() as db:
            db.row_factory = sqlite3.Row
            rows = db.execute("""SELECT approval_id,provider,request_id,details_json,created_at,expires_at
                FROM approvals WHERE state='pending' AND expires_at>? ORDER BY created_at LIMIT ?""",
                (time.time(), limit)).fetchall()
        return [{**dict(row), "details": json.loads(row["details_json"])} for row in rows]
