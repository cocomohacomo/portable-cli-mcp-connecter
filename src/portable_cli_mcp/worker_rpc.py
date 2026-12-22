"""RPC bridge for running a NativeAdapter behind authenticated worker IPC.

Every call is pinned to a worker identity established by the describe handshake.
Streams use bounded pull batches and an idle lease so an abandoned parent cannot
leave provider generators running forever.
"""
from __future__ import annotations

import asyncio
import os
import secrets
import time
import math
from datetime import datetime, timezone
from dataclasses import asdict, dataclass
from typing import Any, AsyncIterator

from .adapter import (
    AdapterEvent, AdapterHealth, AdapterRequest, AdapterResult,
    AdapterUnavailable, NativeAdapter,
)
from .capabilities import ProviderCapabilities
from .ipc import AuthenticatedIPCClient, AuthenticatedIPCServer, IPCError
from .worker_protocol import WorkerIdentity


# Agent turns routinely outlast the control-plane IPC timeout.
_TURN_OPERATIONS = frozenset({"session.send"})
_MAX_TURN_SECONDS = 3600.0


def _request_timeout_seconds(request: AdapterRequest) -> float | None:
    """Return the tightest monotonic budget implied by timeout and UTC deadline."""
    budgets: list[float] = []
    if request.timeout_seconds is not None:
        timeout = request.timeout_seconds
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
            raise ValueError("request timeout_seconds must be finite and between 0 and 3600")
        try:
            timeout_value = float(timeout)
        except (OverflowError, ValueError) as exc:
            raise ValueError("request timeout_seconds must be finite and between 0 and 3600") from exc
        if not math.isfinite(timeout_value) or timeout_value <= 0 or timeout_value > 3600:
            raise ValueError("request timeout_seconds must be finite and between 0 and 3600")
        budgets.append(timeout_value)
    if request.deadline is not None:
        if not isinstance(request.deadline, str):
            raise ValueError("request deadline must be an ISO-8601 string")
        try:
            deadline = datetime.fromisoformat(request.deadline.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("request deadline must be a valid ISO-8601 timestamp") from exc
        if deadline.tzinfo is None:
            raise ValueError("request deadline must include a timezone")
        budgets.append((deadline.astimezone(timezone.utc) - datetime.now(timezone.utc)).total_seconds())
    return max(0.0, min(budgets)) if budgets else None


def _request_dict(request: AdapterRequest) -> dict[str, Any]:
    return {
        "request_id": request.request_id,
        "operation": request.operation,
        "payload": dict(request.payload),
        "session_id": request.session_id,
        "deadline": request.deadline,
        "idempotency_key": request.idempotency_key,
        "timeout_seconds": request.timeout_seconds,
    }


def _request_from_dict(value: dict[str, Any]) -> AdapterRequest:
    return AdapterRequest(**value)


def _result_dict(result: AdapterResult) -> dict[str, Any]:
    return {
        "request_id": result.request_id, "status": result.status,
        "payload": dict(result.payload),
        "provider_session_id": result.provider_session_id,
        "usage": dict(result.usage),
    }


def _event_dict(event: AdapterEvent) -> dict[str, Any]:
    return {
        "event_id": event.event_id, "sequence": event.sequence,
        "event_type": event.event_type, "payload": dict(event.payload),
        "occurred_at": event.occurred_at,
    }


@dataclass(slots=True)
class _WorkerStream:
    queue: asyncio.Queue
    task: asyncio.Task
    touched_at: float


class AdapterWorkerRPCServer:
    """Expose one already-constructed native adapter over authenticated IPC."""

    def __init__(
        self, adapter: NativeAdapter, secret: str, *,
        max_streams: int = 16, stream_queue_size: int = 8,
        stream_idle_timeout: float = 60.0,
    ) -> None:
        if not 1 <= max_streams <= 128 or not 1 <= stream_queue_size <= 256:
            raise ValueError("invalid worker stream limits")
        if not 1.0 <= stream_idle_timeout <= 3600.0:
            raise ValueError("stream_idle_timeout must be between 1 and 3600 seconds")
        self.adapter = adapter
        self.max_streams = max_streams
        self.stream_queue_size = stream_queue_size
        self.stream_idle_timeout = stream_idle_timeout
        self._manifest: ProviderCapabilities | None = None
        self._streams: dict[str, _WorkerStream] = {}
        self._adapter_closed = False
        self._stream_slots = asyncio.Semaphore(max_streams)
        self._identity = WorkerIdentity(
            adapter.provider_id, os.getpid(), secrets.token_hex(16)
        )
        handlers = {
            "adapter.describe": self._describe,
            "adapter.invoke": self._invoke,
            "adapter.cancel": self._cancel,
            "adapter.progress": self._progress,
            "adapter.health": self._health,
            "adapter.stream.open": self._stream_open,
            "adapter.stream.next": self._stream_next,
            "adapter.stream.close": self._stream_close,
            "adapter.close": self._close_adapter,
        }
        self._server = AuthenticatedIPCServer(
            {name: self._dispatch(name, handler) for name, handler in handlers.items()},
            secret,
        )
        self._lease_task: asyncio.Task | None = None

    def _dispatch(self, method, handler):
        async def dispatch(params: dict[str, Any]):
            if method == "adapter.describe":
                if params:
                    raise IPCError("describe does not accept parameters")
            elif params.get("worker_identity") != self._identity.to_dict():
                raise IPCError("worker generation mismatch")
            payload = {key: value for key, value in params.items() if key != "worker_identity"}
            result = await handler(payload)
            return {"worker_identity": self._identity.to_dict(), "result": result}
        return dispatch

    @property
    def port(self) -> int:
        return self._port

    async def start(self) -> int:
        if self._manifest is not None:
            raise IPCError("worker is already started")
        self._manifest = await self.adapter.detect_capabilities()
        if self._manifest.provider_id != self.adapter.provider_id:
            raise IPCError("worker adapter identity mismatch")
        await self.adapter.start()
        try:
            self._port = await self._server.start()
            self._lease_task = asyncio.create_task(self._expire_idle_streams())
        except BaseException:
            await self.adapter.close()
            raise
        return self._port

    async def _expire_idle_streams(self) -> None:
        interval = min(5.0, self.stream_idle_timeout / 4)
        try:
            while True:
                await asyncio.sleep(interval)
                cutoff = time.monotonic() - self.stream_idle_timeout
                expired = [
                    stream_id for stream_id, stream in tuple(self._streams.items())
                    if stream.touched_at < cutoff
                ]
                for stream_id in expired:
                    await self._stream_close({"stream_id": stream_id})
        except asyncio.CancelledError:
            raise

    async def _describe(self, _params: dict[str, Any]) -> dict[str, Any]:
        if self._manifest is None:
            raise AdapterUnavailable("worker is not initialized")
        return {"provider_id": self.adapter.provider_id, "manifest": self._manifest.to_dict()}

    async def _invoke(self, params: dict[str, Any]) -> dict[str, Any]:
        request = _request_from_dict(params["request"])
        timeout = _request_timeout_seconds(request)
        if timeout is None:
            result = await self.adapter.invoke(request)
        else:
            async with asyncio.timeout(timeout):
                result = await self.adapter.invoke(request)
        return _result_dict(result)

    async def _cancel(self, params: dict[str, Any]) -> bool:
        return bool(await self.adapter.cancel(params["request_id"]))

    async def _progress(self, params: dict[str, Any]) -> dict[str, Any]:
        progress = getattr(self.adapter, "progress", None)
        return {} if progress is None else await progress(params["request_id"])

    async def _health(self, _params: dict[str, Any]) -> dict[str, Any]:
        return asdict(await self.adapter.health())

    async def _pump(self, request: AdapterRequest, queue: asyncio.Queue) -> None:
        async def consume() -> None:
            async for event in self.adapter.stream(request):
                await queue.put({"event": _event_dict(event)})
            await queue.put({"done": True})

        try:
            timeout = _request_timeout_seconds(request)
            if timeout is None:
                await consume()
            else:
                async with asyncio.timeout(timeout):
                    await consume()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await queue.put({"error": type(exc).__name__})

    async def _stream_open(self, params: dict[str, Any]) -> dict[str, Any]:
        await self._stream_slots.acquire()
        stream_id = secrets.token_urlsafe(18)
        queue: asyncio.Queue = asyncio.Queue(maxsize=self.stream_queue_size)
        try:
            request = _request_from_dict(params["request"])
            task = asyncio.create_task(self._pump(request, queue))
            self._streams[stream_id] = _WorkerStream(queue, task, time.monotonic())
        except BaseException:
            self._stream_slots.release()
            raise
        return {"stream_id": stream_id}

    async def _release_stream(
        self, stream_id: str, stream: _WorkerStream, *, cancel: bool
    ) -> bool:
        # Pop before awaiting so terminal delivery, explicit close, and lease
        # expiry cannot release the same semaphore slot more than once.
        if self._streams.get(stream_id) is not stream:
            return False
        self._streams.pop(stream_id, None)
        if cancel:
            # Wake a concurrent pull waiting on an empty queue. It will observe
            # the removed stream and fail promptly instead of waiting 15s.
            if not stream.queue.full():
                stream.queue.put_nowait({"error": "stream_closed"})
            if not stream.task.done():
                stream.task.cancel()
        await asyncio.gather(stream.task, return_exceptions=True)
        self._stream_slots.release()
        return True

    async def _stream_next(self, params: dict[str, Any]) -> dict[str, Any]:
        stream_id = params["stream_id"]
        stream = self._streams.get(stream_id)
        if stream is None:
            raise IPCError("unknown stream")
        stream.touched_at = time.monotonic()
        poll_timeout = min(15.0, max(0.1, self.stream_idle_timeout / 2))
        try:
            value = await asyncio.wait_for(stream.queue.get(), timeout=poll_timeout)
        except TimeoutError:
            if self._streams.get(stream_id) is not stream:
                raise IPCError("stream expired or closed")
            # An active consumer renews its lease on each empty long-poll;
            # only abandoned streams are reclaimed by the lease sweeper.
            stream.touched_at = time.monotonic()
            return {"pending": True}
        if self._streams.get(stream_id) is not stream:
            raise IPCError("stream expired or closed")
        stream.touched_at = time.monotonic()
        if value.get("done") or value.get("error"):
            await self._release_stream(stream_id, stream, cancel=False)
        return value

    async def _stream_close(self, params: dict[str, Any]) -> bool:
        stream_id = params["stream_id"]
        stream = self._streams.get(stream_id)
        if stream is None:
            return False
        return await self._release_stream(stream_id, stream, cancel=True)

    async def _close_adapter(self, _params: dict[str, Any]) -> bool:
        if self._adapter_closed:
            return True
        for stream_id in tuple(self._streams):
            await self._stream_close({"stream_id": stream_id})
        await self.adapter.close()
        self._adapter_closed = True
        return True

    async def close(self) -> None:
        try:
            if self._lease_task is not None:
                self._lease_task.cancel()
                await asyncio.gather(self._lease_task, return_exceptions=True)
                self._lease_task = None
            await self._server.close()
        finally:
            await self._close_adapter({})


class AdapterWorkerRPCProxy:
    """NativeAdapter-compatible proxy pinned to one worker generation."""

    def __init__(
        self, provider_id: str, host: str, port: int, secret: str, *,
        timeout: float = 30.0, expected_identity: WorkerIdentity | None = None,
    ) -> None:
        self._provider_id = provider_id
        self._client = AuthenticatedIPCClient(host, port, secret, timeout=timeout)
        self._manifest: ProviderCapabilities | None = None
        self._started = False
        self._identity = expected_identity
        if expected_identity is not None and expected_identity.provider_id != provider_id:
            raise ValueError("expected worker identity provider mismatch")

    @property
    def provider_id(self) -> str:
        return self._provider_id

    async def _call(
        self, method: str, params: dict[str, Any] | None = None,
        *, response_timeout: float | None = None,
    ):
        payload = dict(params or {})
        if method != "adapter.describe":
            if self._identity is None:
                raise IPCError("worker identity handshake is required")
            payload["worker_identity"] = self._identity.to_dict()
        response = await self._client.call(method, payload, response_timeout=response_timeout)
        if not isinstance(response, dict) or "worker_identity" not in response or "result" not in response:
            raise IPCError("worker response envelope is invalid")
        identity = WorkerIdentity.from_dict(response["worker_identity"])
        if identity.provider_id != self._provider_id:
            raise IPCError("worker provider identity mismatch")
        if self._identity is None:
            self._identity = identity
        elif identity != self._identity:
            raise IPCError("stale or replaced worker generation")
        return response["result"]

    async def detect_capabilities(self) -> ProviderCapabilities:
        data = await self._call("adapter.describe")
        if data.get("provider_id") != self._provider_id:
            raise IPCError("worker provider identity mismatch")
        manifest = ProviderCapabilities.from_dict(data["manifest"])
        if manifest.provider_id != self._provider_id:
            raise IPCError("worker manifest identity mismatch")
        self._manifest = manifest
        return manifest

    async def start(self) -> None:
        if self._manifest is None:
            await self.detect_capabilities()
        self._started = True

    async def invoke(self, request: AdapterRequest) -> AdapterResult:
        response_timeout = None
        if request.operation in _TURN_OPERATIONS:
            budget = _request_timeout_seconds(request)
            # The worker enforces the budget; the margin lets it report the outcome.
            response_timeout = (_MAX_TURN_SECONDS if budget is None else budget) + 5.0
        data = await self._call(
            "adapter.invoke", {"request": _request_dict(request)},
            response_timeout=response_timeout,
        )
        result = AdapterResult(**data)
        if result.request_id != request.request_id:
            raise IPCError("worker returned mismatched request id")
        return result

    async def cancel(self, request_id: str) -> bool:
        return bool(await self._call("adapter.cancel", {"request_id": request_id}))

    async def progress(self, request_id: str) -> dict[str, Any]:
        return dict(await self._call("adapter.progress", {"request_id": request_id}))

    async def health(self) -> AdapterHealth:
        return AdapterHealth(**await self._call("adapter.health"))

    async def stream(self, request: AdapterRequest) -> AsyncIterator[AdapterEvent]:
        opened = await self._call("adapter.stream.open", {"request": _request_dict(request)})
        stream_id = opened["stream_id"]
        try:
            while True:
                item = await self._call("adapter.stream.next", {"stream_id": stream_id})
                if item.get("pending"):
                    continue
                if item.get("done"):
                    return
                if item.get("error"):
                    raise IPCError("worker stream failed: " + str(item["error"]))
                event = AdapterEvent(**item["event"])
                yield event
        finally:
            try:
                await self._call("adapter.stream.close", {"stream_id": stream_id})
            except (IPCError, OSError, TimeoutError):
                pass

    async def close(self) -> None:
        if self._started:
            await self._call("adapter.close")
            self._started = False
