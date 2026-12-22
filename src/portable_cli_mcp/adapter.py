"""Provider-neutral lifecycle contract for isolated native CLI adapters.

This is an interface boundary, not an implementation of either provider. Native
SDK/ACP semantics remain in each adapter and are not flattened into prompt-only
strings.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping, Protocol, runtime_checkable

from .capabilities import ProviderCapabilities


_LOG = logging.getLogger(__name__)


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
    timeout_seconds: float | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.request_id, str) or not self.request_id.strip():
            raise ValueError("request_id must be a non-empty string")
        if not isinstance(self.operation, str) or not self.operation.strip():
            raise ValueError("operation must be a non-empty string")
        if self.session_id is not None and not isinstance(self.session_id, str):
            raise TypeError("session_id must be a string or None")
        if not isinstance(self.payload, Mapping):
            raise TypeError("payload must be a mapping")
        if self.timeout_seconds is not None:
            if isinstance(self.timeout_seconds, bool) or not isinstance(self.timeout_seconds, (int, float)):
                raise TypeError("timeout_seconds must be a number")
            if not 0.05 <= self.timeout_seconds <= 3600:
                raise ValueError("timeout_seconds must be between 0.05 and 3600")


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

class AdapterHost:
    """In-process contract host used by Gateway and adapter integration tests.

    Process isolation remains the responsibility of the Supervisor. This host
    enforces capability admission and keeps provider-specific adapter instances
    behind one narrow interface.
    """

    def __init__(
        self, *, store: Any | None = None, capabilities: Any | None = None,
        max_concurrency: int = 4,
    ) -> None:
        from .capabilities import CapabilityRegistry

        self.capabilities = capabilities or CapabilityRegistry()
        self.store = store
        if not 1 <= max_concurrency <= 64:
            raise ValueError("max_concurrency must be between 1 and 64")
        self._adapters: dict[str, NativeAdapter] = {}
        self._semaphores: dict[str, asyncio.Semaphore] = {}
        self._cancelled_requests: set[str] = set()
        self._max_concurrency = max_concurrency
        self._lifecycle_lock = asyncio.Lock()
        self._closed = False

    async def start_adapter(self, adapter: NativeAdapter) -> ProviderCapabilities:
        async with self._lifecycle_lock:
            if self._closed:
                raise AdapterUnavailable("AdapterHost is closed")
            provider_id = adapter.provider_id
            if provider_id in self._adapters:
                raise AdapterError(f"Adapter already registered: {provider_id}")
            try:
                detected = await adapter.detect_capabilities()
                if detected.provider_id != provider_id:
                    raise AdapterError("Adapter provider_id does not match detected capability manifest")
                detected = self._apply_verifications(detected)
                await adapter.start()
                if self.store is not None:
                    self.store.save_capability_manifest(detected.to_dict())
                self.capabilities.register(detected, replace=True)
                self._adapters[provider_id] = adapter
                self._semaphores[provider_id] = asyncio.Semaphore(self._max_concurrency)
            except BaseException:
                try:
                    await adapter.close()
                except BaseException:
                    pass
                raise
            return detected

    def _apply_verifications(self, detected: ProviderCapabilities) -> ProviderCapabilities:
        """Publish only capabilities whose probe passed in this exact environment."""
        from .verification import PROBES

        fingerprint = detected.environment_fingerprint
        if self.store is None or not fingerprint:
            return detected
        for record in self.store.list_capability_verifications(detected.provider_id, fingerprint):
            capability_id = record["capability_id"]
            if capability_id in PROBES and detected.get(capability_id) is not None:
                detected = detected.with_verification(
                    capability_id, f"{record['verified_at']}: {record['evidence']}"
                )
        return detected

    async def verify_capability(
        self, provider_id: str, capability_id: str, *, timeout_seconds: float = 180.0
    ):
        """Run the real operation once and publish the capability only if it works.

        This is the sole path that executes a capability that is not AVAILABLE.
        Any earlier verification is withdrawn first, so an interrupted or failed
        probe leaves the capability unpublished.
        """
        from .verification import PROBES, VerificationResult

        if self._closed:
            raise AdapterUnavailable("AdapterHost is closed")
        adapter = self._adapters.get(provider_id)
        semaphore = self._semaphores.get(provider_id)
        if adapter is None or semaphore is None:
            raise AdapterUnavailable(provider_id)
        probe = PROBES.get(capability_id)
        if probe is None:
            raise AdapterError(f"No behavioral probe exists for {capability_id}")
        if self.store is None:
            raise AdapterError("Verification requires a persistent store")
        async with semaphore:
            provider = self.capabilities.get_provider(provider_id).with_verification(capability_id, None)
            self.store.delete_capability_verification(provider_id, capability_id)
            self.capabilities.register(provider, replace=True)
            fingerprint = provider.environment_fingerprint
            if not fingerprint:
                return VerificationResult(
                    provider_id, capability_id, False,
                    "the CLI executable could not be identified: " + ", ".join(provider.diagnostics),
                )
            try:
                verified, detail = await probe(adapter.invoke, timeout_seconds)
            except Exception as exc:
                verified, detail = False, f"probe raised {type(exc).__name__}: {str(exc)[:300]}"
            if verified:
                self.store.save_capability_verification(provider_id, capability_id, fingerprint, detail)
                provider = self._apply_verifications(provider)
                self.capabilities.register(provider, replace=True)
            self.store.save_capability_manifest(provider.to_dict())
            return VerificationResult(provider_id, capability_id, verified, detail)

    async def invoke(self, provider_id: str, request: AdapterRequest) -> AdapterResult:
        if self._closed:
            raise AdapterUnavailable("AdapterHost is closed")
        adapter = self._adapters.get(provider_id)
        semaphore = self._semaphores.get(provider_id)
        if adapter is None or semaphore is None:
            raise AdapterUnavailable(provider_id)
        async with semaphore:
            if self._closed:
                raise AdapterUnavailable("AdapterHost is closed")
            if request.request_id in self._cancelled_requests:
                raise AdapterUnavailable("request was cancelled before adapter execution")
            self.capabilities.resolve(provider_id, request.operation, require_available=True)
            health = await adapter.health()
            if not health.ready:
                raise AdapterUnavailable(f"{provider_id} is not ready")
            if request.timeout_seconds is None:
                result = await adapter.invoke(request)
            else:
                async with asyncio.timeout(request.timeout_seconds):
                    result = await adapter.invoke(request)
            if result.request_id != request.request_id:
                raise AdapterError("Adapter returned a mismatched request_id")
            if result.status == "succeeded":
                self._record_behavioral_success(provider_id, request, "invoke")
            return result

    async def stream(self, provider_id: str, request: AdapterRequest):
        if self._closed:
            raise AdapterUnavailable("AdapterHost is closed")
        adapter = self._adapters.get(provider_id)
        semaphore = self._semaphores.get(provider_id)
        if adapter is None or semaphore is None:
            raise AdapterUnavailable(provider_id)
        async with semaphore:
            if self._closed:
                raise AdapterUnavailable("AdapterHost is closed")
            if request.request_id in self._cancelled_requests:
                raise AdapterUnavailable("request was cancelled before adapter streaming")
            self.capabilities.resolve(provider_id, request.operation, require_available=True)
            health = await adapter.health()
            if not health.ready:
                raise AdapterUnavailable(f"{provider_id} is not ready")
            previous_sequence = -1
            async def consume():
                nonlocal previous_sequence
                async for event in adapter.stream(request):
                    if not isinstance(event, AdapterEvent):
                        raise AdapterError("Adapter stream yielded a non-AdapterEvent value")
                    if event.sequence <= previous_sequence:
                        raise AdapterError("Adapter event sequence must be strictly increasing")
                    previous_sequence = event.sequence
                    if event.event_type == "completed":
                        self._record_behavioral_success(provider_id, request, "stream")
                    yield event
            if request.timeout_seconds is None:
                async for event in consume():
                    yield event
            else:
                async with asyncio.timeout(request.timeout_seconds):
                    async for event in consume():
                        yield event

    async def cancel(self, provider_id: str, request_id: str) -> bool:
        if self._closed:
            raise AdapterUnavailable("AdapterHost is closed")
        adapter = self._adapters.get(provider_id)
        if adapter is None:
            raise AdapterUnavailable(provider_id)
        self._cancelled_requests.add(request_id)
        return await adapter.cancel(request_id)

    async def progress(self, provider_id: str, request_id: str) -> dict[str, Any]:
        """Best effort: what a running request has done so far, or nothing."""
        progress = getattr(self._adapters.get(provider_id), "progress", None)
        if progress is None:
            return {}
        try:
            return dict(await progress(request_id))
        except Exception:
            return {}

    def _record_behavioral_success(
        self, provider_id: str, request: AdapterRequest, evidence_kind: str
    ) -> None:
        """Record telemetry without turning an already-completed side effect into failure."""
        evidence = f"{evidence_kind}:{request.operation}:request_id={request.request_id}"
        try:
            provider = self.capabilities.record_behavioral_verification(
                provider_id, request.operation, success=True, evidence=evidence
            )
            if self.store is not None:
                self.store.save_capability_manifest(provider.to_dict())
        except Exception:
            # The native operation has already succeeded. Persistence is best-effort;
            # propagating this error could cause callers to retry a non-idempotent action.
            _LOG.exception(
                "Could not persist behavioral capability evidence for %s.%s",
                provider_id, request.operation,
            )

    def release_request(self, request_id: str) -> None:
        self._cancelled_requests.discard(request_id)


    async def remove_adapter(self, provider_id: str) -> bool:
        """Fail closed and drain one provider adapter after its worker exits."""
        async with self._lifecycle_lock:
            adapter = self._adapters.get(provider_id)
            if adapter is None:
                self.capabilities.unregister(provider_id)
                return False
            semaphore = self._semaphores[provider_id]
            acquired = 0
            try:
                for _ in range(self._max_concurrency):
                    await semaphore.acquire()
                    acquired += 1
                await adapter.close()
            finally:
                for _ in range(acquired):
                    semaphore.release()
                self._adapters.pop(provider_id, None)
                self._semaphores.pop(provider_id, None)
                self.capabilities.unregister(provider_id)
            return True

    async def health(self) -> dict[str, AdapterHealth]:
        if self._closed:
            return {}
        result: dict[str, AdapterHealth] = {}
        for provider_id, adapter in tuple(self._adapters.items()):
            result[provider_id] = await adapter.health()
        return result

    async def close(self) -> None:
        async with self._lifecycle_lock:
            if self._closed:
                return
            self._closed = True
            errors: list[BaseException] = []
            for provider_id, adapter in reversed(tuple(self._adapters.items())):
                try:
                    semaphore = self._semaphores.get(provider_id)
                    if semaphore is not None:
                        # Drain every permit, not merely one. Acquiring a single
                        # semaphore slot would allow close() to race with the
                        # remaining in-flight operations when max_concurrency > 1.
                        acquired = 0
                        try:
                            for _ in range(self._max_concurrency):
                                await semaphore.acquire()
                                acquired += 1
                            await adapter.close()
                        finally:
                            for _ in range(acquired):
                                semaphore.release()
                    else:
                        await adapter.close()
                except BaseException as exc:
                    errors.append(exc)
                finally:
                    self._adapters.pop(provider_id, None)
                    self._semaphores.pop(provider_id, None)
                    self.capabilities.unregister(provider_id)
            if errors:
                raise AdapterError(f"{len(errors)} adapter(s) failed to close") from errors[0]
