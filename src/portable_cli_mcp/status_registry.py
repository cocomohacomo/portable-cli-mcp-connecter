"""Atomic cross-process runtime status snapshots and heartbeat leases."""
from __future__ import annotations

import json
import math
import os
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Mapping

from .store import redact_sensitive


class StatusRegistryError(RuntimeError):
    """Raised when a runtime status snapshot cannot be safely published."""


class StatusRegistry:
    """Publish a redacted, atomic status snapshot readable by other processes.

    The registry is advisory: freshness is determined by the heartbeat lease,
    not by trusting a PID or assuming that a successful file read means alive.
    """

    VERSION = 1
    STATES = frozenset({"starting", "healthy", "degraded", "stopping", "stopped"})
    MAX_BYTES = 1_048_576

    def __init__(
        self,
        path: str | Path,
        *,
        stale_after_seconds: float = 5.0,
        instance_id: str | None = None,
    ) -> None:
        if not 1.0 <= stale_after_seconds <= 300.0:
            raise ValueError("stale_after_seconds must be between 1 and 300")
        self.path = Path(path)
        self.stale_after_seconds = float(stale_after_seconds)
        self.instance_id = instance_id or uuid.uuid4().hex
        if not isinstance(self.instance_id, str) or not self.instance_id or len(self.instance_id) > 128:
            raise ValueError("instance_id must contain 1..128 characters")
        self._sequence = 0
        self._lock = threading.Lock()

    def publish(
        self,
        state: str,
        health: Mapping[str, Any],
        *,
        now: float | None = None,
    ) -> dict[str, Any]:
        if not isinstance(state, str) or state not in self.STATES:
            raise ValueError("invalid runtime status state")
        if not isinstance(health, Mapping):
            raise ValueError("health snapshot must be a mapping")
        timestamp = time.time() if now is None else float(now)
        with self._lock:
            self._sequence += 1
            snapshot = {
                "version": self.VERSION,
                "instance_id": self.instance_id,
                "pid": os.getpid(),
                "sequence": self._sequence,
                "heartbeat_at": timestamp,
                "state": state,
                "health": redact_sensitive(dict(health)),
            }
            try:
                payload = json.dumps(
                    snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":")
                ).encode("utf-8")
            except (TypeError, ValueError) as exc:
                self._sequence -= 1
                raise StatusRegistryError("runtime status is not JSON serializable") from exc
            if len(payload) > self.MAX_BYTES:
                self._sequence -= 1
                raise StatusRegistryError("runtime status exceeds the size limit")

            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd = -1
            temporary: str | None = None
            try:
                fd, temporary = tempfile.mkstemp(
                    prefix=f".{self.path.name}.", suffix=".tmp", dir=self.path.parent
                )
                if hasattr(os, "fchmod"):
                    os.fchmod(fd, 0o600)
                with os.fdopen(fd, "wb") as stream:
                    fd = -1
                    stream.write(payload)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, self.path)
                temporary = None
                if os.name != "nt":
                    directory_fd = os.open(self.path.parent, os.O_RDONLY)
                    try:
                        os.fsync(directory_fd)
                    finally:
                        os.close(directory_fd)
            except OSError as exc:
                self._sequence -= 1
                raise StatusRegistryError("could not atomically publish runtime status") from exc
            finally:
                if fd >= 0:
                    os.close(fd)
                if temporary is not None:
                    try:
                        os.unlink(temporary)
                    except FileNotFoundError:
                        pass
            return snapshot

    def read(self, *, now: float | None = None) -> dict[str, Any] | None:
        try:
            if self.path.stat().st_size > self.MAX_BYTES:
                return None
            raw = self.path.read_bytes()
            if len(raw) > self.MAX_BYTES:
                return None
            snapshot = json.loads(raw.decode("utf-8"))
        except (FileNotFoundError, OSError, UnicodeDecodeError, ValueError):
            return None

        if not isinstance(snapshot, dict):
            return None
        version = snapshot.get("version")
        if isinstance(version, bool) or version != self.VERSION:
            return None
        if not isinstance(snapshot.get("instance_id"), str) or not snapshot["instance_id"]:
            return None
        if isinstance(snapshot.get("pid"), bool) or not isinstance(snapshot.get("pid"), int) or snapshot["pid"] <= 0:
            return None
        if isinstance(snapshot.get("sequence"), bool) or not isinstance(snapshot.get("sequence"), int) or snapshot["sequence"] < 1:
            return None
        heartbeat_at = snapshot.get("heartbeat_at")
        if isinstance(heartbeat_at, bool) or not isinstance(heartbeat_at, (int, float)):
            return None
        try:
            heartbeat_value = float(heartbeat_at)
        except (OverflowError, ValueError):
            return None
        if not math.isfinite(heartbeat_value):
            return None
        state = snapshot.get("state")
        if not isinstance(state, str) or state not in self.STATES or not isinstance(snapshot.get("health"), dict):
            return None

        age = max(0.0, (time.time() if now is None else float(now)) - heartbeat_value)
        snapshot["heartbeat_age_seconds"] = round(age, 3)
        snapshot["stale_after_seconds"] = self.stale_after_seconds
        snapshot["fresh"] = age <= self.stale_after_seconds
        return snapshot
