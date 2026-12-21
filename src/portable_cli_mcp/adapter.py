"""Provider-neutral lifecycle contract for isolated native CLI adapters.

This is an interface boundary, not an implementation of either provider. Native
SDK/ACP semantics remain in each adapter and are not flattened into prompt-only
strings.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping, Protocol, runtime_checkable

from .capabilities import ProviderCapabilities


class AdapterError(RuntimeError):
    """Base error for adapter contract violations."""


class AdapterUnavailable(AdapterError):
    """Adapter is not ready to accept work."""


@dataclass(frozen=True, slots=True)
class AdapterRequest:
    request_id: str
    operation: str
    payload: Mapping[str, Any] = field(default_factory=dict)
    session_id: str | None = None
    deadline: str | None = None
    idempotency_key: str | None = None

    def __post_init__(self) -> None:
        if not self.request_id.strip():
            raise ValueError("request_id must not be empty")
        if not self.operation.strip():
            raise ValueError("operation must not be empty")
        if not isinstance(self.payload, Mapping):
            raise TypeError("payload must be a mapping")


@dataclass(frozen=True, slots=True)
class AdapterEvent:
    event_id: str
    sequence: int
    event_type: str
    payload: Mapping[str, Any] = field(default_factory=dict)
    occurred_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def __post_init__(self) -> None:
        if not self.event_id.strip() or not self.event_type.strip():
            raise ValueError("event_id and event_type must not be empty")
        if self.sequence < 0:
            raise ValueError("sequence must be >= 0")
        if not isinstance(self.payload, Mapping):
            raise TypeError("payload must be a mapping")


@dataclass(frozen=True, slots=True)
class AdapterResult:
    request_id: str
    status: str
    payload: Mapping[str, Any] = field(default_factory=dict)
    provider_session_id: str | None = None
    usage: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class AdapterHealth:
    state: str
    ready: bool
    provider_version: str | None = None
    detail: str | None = None


@runtime_checkable
class NativeAdapter(Protocol):
    """Required async contract implemented by each provider-specific adapter."""

    @property
    def provider_id(self) -> str: ...

    async def detect_capabilities(self) -> ProviderCapabilities:
        """Probe installed versions/interfaces without assuming unsupported features."""
        ...

    async def start(self) -> None:
        """Start and validate the provider's native SDK/ACP/CLI connection."""
        ...

    async def invoke(self, request: AdapterRequest) -> AdapterResult:
        """Invoke one declared native capability while preserving native semantics."""
        ...

    async def stream(self, request: AdapterRequest):
        """Yield ordered AdapterEvent objects; implementations must apply backpressure."""
        ...

    async def cancel(self, request_id: str) -> bool:
        """Request cooperative cancellation; never imply success before confirmation."""
        ...

    async def health(self) -> AdapterHealth:
        ...

    async def close(self) -> None:
        """Stop child processes and release provider resources."""
        ...
