"""Versioned, fail-closed capability registry for native CLI adapters.

The registry describes what an adapter has actually detected. It deliberately
separates a provider's theoretical feature set from capabilities verified for
the installed CLI/SDK version.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import StrEnum
import json
import re
from threading import RLock
from typing import Any, Iterable, Mapping


_ID_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,127}$")


class CapabilityError(ValueError):
    """Invalid or conflicting capability metadata."""


class ProviderNotFound(LookupError):
    """No capability record exists for the requested provider."""


class CapabilityUnavailable(LookupError):
    """The requested operation is not verified as available."""


class CapabilityStatus(StrEnum):
    AVAILABLE = "available"
    PARTIAL = "partial"
    UNAVAILABLE = "unavailable"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class Capability:
    """One native operation or feature, retaining provider-specific semantics."""

    capability_id: str
    title: str
    status: CapabilityStatus = CapabilityStatus.UNKNOWN
    interface: str = "unknown"
    description: str = ""
    input_schema: Mapping[str, Any] = field(default_factory=dict)
    output_schema: Mapping[str, Any] = field(default_factory=dict)
    limitations: tuple[str, ...] = ()
    evidence: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        try:
            object.__setattr__(self, "status", CapabilityStatus(self.status))
        except ValueError as exc:
            raise CapabilityError(f"Invalid capability status: {self.status!r}") from exc
        if not _ID_RE.fullmatch(self.capability_id):
            raise CapabilityError(f"Invalid capability id: {self.capability_id!r}")
        if not self.title.strip():
            raise CapabilityError("Capability title must not be empty")
        if not self.interface.strip():
            raise CapabilityError("Capability interface must not be empty")
        for name, schema in (("input_schema", self.input_schema), ("output_schema", self.output_schema)):
            if not isinstance(schema, Mapping):
                raise CapabilityError(f"{name} must be a mapping")
            # Ensure metadata is JSON-compatible and detach it from caller mutation.
            try:
                normalized = json.loads(json.dumps(dict(schema), allow_nan=False))
            except (TypeError, ValueError) as exc:
                raise CapabilityError(f"{name} must contain JSON-compatible values") from exc
            object.__setattr__(self, name, normalized)
        object.__setattr__(self, "limitations", tuple(str(x) for x in self.limitations))
        object.__setattr__(self, "evidence", tuple(str(x) for x in self.evidence))

    @property
    def executable(self) -> bool:
        # Partial/unknown support must never be silently treated as complete.
        return self.status is CapabilityStatus.AVAILABLE

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.capability_id,
            "title": self.title,
            "status": self.status.value,
            "executable": self.executable,
            "interface": self.interface,
            "description": self.description,
            "input_schema": dict(self.input_schema),
            "output_schema": dict(self.output_schema),
            "limitations": list(self.limitations),
            "evidence": list(self.evidence),
        }


@dataclass(frozen=True, slots=True)
class ProviderCapabilities:
    provider_id: str
    provider_version: str
    adapter_version: str
    primary_interface: str
    capabilities: tuple[Capability, ...]
    detected_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    diagnostics: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not _ID_RE.fullmatch(self.provider_id):
            raise CapabilityError(f"Invalid provider id: {self.provider_id!r}")
        for name, value in (
            ("provider_version", self.provider_version),
            ("adapter_version", self.adapter_version),
            ("primary_interface", self.primary_interface),
        ):
            if not value.strip():
                raise CapabilityError(f"{name} must not be empty")
        if not all(isinstance(item, Capability) for item in self.capabilities):
            raise CapabilityError("capabilities must contain Capability objects")
        ids = [item.capability_id for item in self.capabilities]
        if len(ids) != len(set(ids)):
            raise CapabilityError("Capability IDs must be unique within a provider")
        object.__setattr__(self, "capabilities", tuple(self.capabilities))
        object.__setattr__(self, "diagnostics", tuple(str(x) for x in self.diagnostics))

    @classmethod
    def from_dict(cls, value: Mapping[str, Any], *, stale: bool = False) -> "ProviderCapabilities":
        capabilities = []
        for item in value.get("capabilities", []):
            status = CapabilityStatus.UNKNOWN if stale else CapabilityStatus(item.get("status", "unknown"))
            capabilities.append(Capability(
                capability_id=item["id"],
                title=item["title"],
                status=status,
                interface=item.get("interface", "unknown"),
                description=item.get("description", ""),
                input_schema=item.get("input_schema", {}),
                output_schema=item.get("output_schema", {}),
                limitations=tuple(item.get("limitations", ())),
                evidence=tuple(item.get("evidence", ())),
            ))
        diagnostics = list(value.get("diagnostics", ()))
        if stale:
            diagnostics.append("Persisted manifest restored as stale; fresh provider probe required")
        return cls(
            provider_id=value["provider_id"],
            provider_version=value["provider_version"],
            adapter_version=value["adapter_version"],
            primary_interface=value["primary_interface"],
            capabilities=tuple(capabilities),
            detected_at=value.get("detected_at", datetime.now(timezone.utc).isoformat()),
            diagnostics=tuple(diagnostics),
        )

    def get(self, capability_id: str) -> Capability | None:
        return next((item for item in self.capabilities if item.capability_id == capability_id), None)

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider_id": self.provider_id,
            "provider_version": self.provider_version,
            "adapter_version": self.adapter_version,
            "primary_interface": self.primary_interface,
            "detected_at": self.detected_at,
            "diagnostics": list(self.diagnostics),
            "capabilities": [item.to_dict() for item in self.capabilities],
        }


class CapabilityRegistry:
    """Thread-safe registry; execution lookup is fail-closed by default."""

    def __init__(self) -> None:
        self._providers: dict[str, ProviderCapabilities] = {}
        self._lock = RLock()

    def register(self, provider: ProviderCapabilities, *, replace: bool = False) -> None:
        with self._lock:
            if provider.provider_id in self._providers and not replace:
                raise CapabilityError(f"Provider already registered: {provider.provider_id}")
            self._providers[provider.provider_id] = provider

    def unregister(self, provider_id: str) -> bool:
        with self._lock:
            return self._providers.pop(provider_id, None) is not None

    def get_provider(self, provider_id: str) -> ProviderCapabilities:
        with self._lock:
            try:
                return self._providers[provider_id]
            except KeyError as exc:
                raise ProviderNotFound(provider_id) from exc

    def list_providers(self) -> tuple[ProviderCapabilities, ...]:
        with self._lock:
            return tuple(self._providers[key] for key in sorted(self._providers))

    def resolve(self, provider_id: str, capability_id: str, *, require_available: bool = True) -> Capability:
        provider = self.get_provider(provider_id)
        capability = provider.get(capability_id)
        if capability is None:
            raise CapabilityUnavailable(f"{provider_id}.{capability_id} is not declared")
        if require_available and not capability.executable:
            raise CapabilityUnavailable(
                f"{provider_id}.{capability_id} status is {capability.status.value}"
            )
        return capability

    def record_behavioral_verification(
        self, provider_id: str, capability_id: str, *, success: bool,
        evidence: str, limitation: str | None = None,
    ) -> Capability:
        """Promote only a capability backed by an operation-level verification."""
        if not isinstance(success, bool):
            raise CapabilityError("success must be a boolean")
        if not isinstance(evidence, str) or not evidence.strip():
            raise CapabilityError("behavioral verification requires non-empty evidence")
        if limitation is not None and (not isinstance(limitation, str) or not limitation.strip()):
            raise CapabilityError("limitation must be a non-empty string or null")
        with self._lock:
            provider = self.get_provider(provider_id)
            current = provider.get(capability_id)
            if current is None:
                raise CapabilityUnavailable(f"{provider_id}.{capability_id} is not declared")
            status = CapabilityStatus.AVAILABLE if success else CapabilityStatus.UNAVAILABLE
            limitations = current.limitations
            if success and limitation:
                limitations = tuple(item for item in limitations if item != limitation)
            elif not success and limitation and limitation not in limitations:
                limitations = limitations + (limitation,)
            updated = replace(
                current, status=status, limitations=limitations,
                evidence=current.evidence + (f"behavioral-verification:{evidence.strip()}",),
            )
            capabilities = tuple(
                updated if item.capability_id == capability_id else item
                for item in provider.capabilities
            )
            self._providers[provider_id] = replace(provider, capabilities=capabilities)
            return updated

    def snapshot(self) -> dict[str, Any]:
        return {"schema_version": 1, "providers": [p.to_dict() for p in self.list_providers()]}

    def restore_from_store(self, store: Any, *, stale: bool = True) -> int:
        """Restore persisted manifests for inspection; stale entries are non-executable."""
        restored = 0
        for snapshot in store.list_latest_capability_snapshots():
            provider = ProviderCapabilities.from_dict(snapshot, stale=stale)
            self.register(provider, replace=True)
            restored += 1
        return restored

    @classmethod
    def from_providers(cls, providers: Iterable[ProviderCapabilities]) -> "CapabilityRegistry":
        registry = cls()
        for provider in providers:
            registry.register(provider)
        return registry
