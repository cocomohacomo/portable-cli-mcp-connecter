"""Versioned worker IPC envelopes with generation fencing.

This module is the protocol contract shared by the supervisor-side proxy and
isolated provider workers. It intentionally contains no socket/process policy.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, ClassVar, Mapping
import re


_PROTOCOL_VERSION = 1
_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


class WorkerProtocolError(ValueError):
    """Invalid or stale worker IPC message."""


@dataclass(frozen=True, slots=True)
class WorkerIdentity:
    provider_id: str
    pid: int
    generation: str
    protocol_version: int = _PROTOCOL_VERSION

    def __post_init__(self) -> None:
        if not _ID.fullmatch(self.provider_id):
            raise WorkerProtocolError("invalid provider_id")
        if isinstance(self.pid, bool) or self.pid <= 0:
            raise WorkerProtocolError("pid must be positive")
        if not _ID.fullmatch(self.generation):
            raise WorkerProtocolError("invalid worker generation")
        if self.protocol_version != _PROTOCOL_VERSION:
            raise WorkerProtocolError("unsupported worker protocol version")

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider_id": self.provider_id,
            "pid": self.pid,
            "generation": self.generation,
            "protocol_version": self.protocol_version,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "WorkerIdentity":
        if not isinstance(value, Mapping):
            raise WorkerProtocolError("worker identity must be an object")
        try:
            return cls(
                provider_id=value["provider_id"],
                pid=value["pid"],
                generation=value["generation"],
                protocol_version=value["protocol_version"],
            )
        except (KeyError, TypeError) as exc:
            raise WorkerProtocolError("incomplete worker identity") from exc


@dataclass(frozen=True, slots=True)
class WorkerEnvelope:
    message_id: str
    kind: str
    identity: WorkerIdentity
    payload: Mapping[str, Any]

    ALLOWED_KINDS: ClassVar[frozenset[str]] = frozenset({
        "hello", "ready", "invoke", "result", "stream_event",
        "cancel", "cancelled", "health", "health_result", "shutdown",
        "shutdown_ack", "error",
    })

    def __post_init__(self) -> None:
        if not _ID.fullmatch(self.message_id):
            raise WorkerProtocolError("invalid message_id")
        if self.kind not in self.ALLOWED_KINDS:
            raise WorkerProtocolError("unsupported worker message kind")
        if not isinstance(self.payload, Mapping):
            raise WorkerProtocolError("payload must be an object")

    def to_dict(self) -> dict[str, Any]:
        return {
            "protocol_version": _PROTOCOL_VERSION,
            "message_id": self.message_id,
            "kind": self.kind,
            "identity": self.identity.to_dict(),
            "payload": dict(self.payload),
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "WorkerEnvelope":
        if not isinstance(value, Mapping) or value.get("protocol_version") != _PROTOCOL_VERSION:
            raise WorkerProtocolError("unsupported worker envelope version")
        try:
            return cls(
                message_id=value["message_id"],
                kind=value["kind"],
                identity=WorkerIdentity.from_dict(value["identity"]),
                payload=value["payload"],
            )
        except (KeyError, TypeError) as exc:
            raise WorkerProtocolError("incomplete worker envelope") from exc


class WorkerGenerationFence:
    """Reject messages from replaced workers and duplicate terminal responses."""

    def __init__(self, identity: WorkerIdentity) -> None:
        self.identity = identity
        self._terminal_requests: set[str] = set()
        self._last_stream_sequence: dict[str, int] = {}

    def accept(self, envelope: WorkerEnvelope) -> bool:
        if envelope.identity != self.identity:
            raise WorkerProtocolError("stale or foreign worker generation")
        if envelope.kind in {"result", "error", "cancelled"}:
            request_id = envelope.payload.get("request_id")
            if not isinstance(request_id, str) or not _ID.fullmatch(request_id):
                raise WorkerProtocolError("terminal response requires request_id")
            if request_id in self._terminal_requests:
                return False
            self._terminal_requests.add(request_id)
        elif envelope.kind == "stream_event":
            request_id = envelope.payload.get("request_id")
            sequence = envelope.payload.get("sequence")
            if not isinstance(request_id, str) or not _ID.fullmatch(request_id):
                raise WorkerProtocolError("stream event requires request_id")
            if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 0:
                raise WorkerProtocolError("stream sequence must be a non-negative integer")
            previous = self._last_stream_sequence.get(request_id, -1)
            if sequence <= previous:
                return False
            if sequence != previous + 1:
                raise WorkerProtocolError("stream sequence gap")
            self._last_stream_sequence[request_id] = sequence
        return True
