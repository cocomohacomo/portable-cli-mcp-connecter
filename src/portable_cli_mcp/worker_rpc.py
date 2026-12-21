"""RPC bridge for running a NativeAdapter behind authenticated worker IPC.

The worker process owns the native SDK/ACP object. The parent sees only this
proxy; stream delivery uses bounded pull-based batches to provide backpressure.
"""
from __future__ import annotations

import asyncio
import secrets
from dataclasses import asdict
from typing import Any, AsyncIterator

from .adapter import (
    AdapterEvent, AdapterHealth, AdapterRequest, AdapterResult,
    AdapterUnavailable, NativeAdapter,
)
from .capabilities import ProviderCapabilities
from .ipc import AuthenticatedIPCClient, AuthenticatedIPCServer, IPCError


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


class AdapterWorkerRPCServer:
    """Expose one already-constructed native adapter over authenticated IPC."""

    def __init__(
        self, adapter: NativeAdapter, secret: str, *,
        max_streams: int = 16, stream_queue_size: int = 8,
    ) -> None:
        if not 1 <= max_streams <= 128 or not 1 <= stream_queue_size <= 256:
            raise ValueError("invalid worker stream limits")
        self.adapter = adapter
        self.max_streams = max_streams
        self.stream_queue_size = stream_queue_size
        self._manifest: ProviderCapabilities | None = None
        self._streams: dict[str, tuple[asyncio.Queue, asyncio.Task]] = {}
        self._adapter_closed = False
        self._stream_slots = asyncio.Semaphore(max_streams)
        self._server = AuthenticatedIPCServer({
            "adapter.describe": self._describe,
            "adapter.invoke": self._invoke,
            "adapter.cancel": self._cancel,
            "adapter.health": self._health,
            "adapter.stream.open": self._stream_open,
            "adapter.stream.next": self._stream_next,
            "adapter.stream.close": self._stream_close,
            "adapter.close": self._close_adapter,
        }, secret)

    @property
    def port(self) -> int:
        return self._port

    async def start(self) -> int:
        self._manifest = await self.adapter.detect_capabilities()
        if self._manifest.provider_id != self.adapter.provider_id:
            raise IPCError("worker adapter identity mismatch")
        await self.adapter.start()
        try:
            self._port = await self._server.start()
        except BaseException:
            await self.adapter.close()
            raise
        return self._port

    async def _describe(self, _params: dict[str, Any]) -> dict[str, Any]:
        if self._manifest is None:
            raise AdapterUnavailable("worker is not initialized")
        return {"provider_id": self.adapter.provider_id, "manifest": self._manifest.to_dict()}

    async def _invoke(self, params: dict[str, Any]) -> dict[str, Any]:
        result = await self.adapter.invoke(_request_from_dict(params["request"]))
        return _result_dict(result)

    async def _cancel(self, params: dict[str, Any]) -> bool:
        return bool(await self.adapter.cancel(params["request_id"]))

    async def _health(self, _params: dict[str, Any]) -> dict[str, Any]:
        return asdict(await self.adapter.health())

    async def _pump(self, stream_id: str, request: AdapterRequest, queue: asyncio.Queue) -> None:
        try:
            async for event in self.adapter.stream(request):
                await queue.put({"event": _event_dict(event)})
            await queue.put({"done": True})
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
            task = asyncio.create_task(self._pump(stream_id, request, queue))
            self._streams[stream_id] = (queue, task)
        except BaseException:
            self._stream_slots.release()
            raise
        return {"stream_id": stream_id}

    async def _stream_next(self, params: dict[str, Any]) -> dict[str, Any]:
        stream_id = params["stream_id"]
        item = self._streams.get(stream_id)
        if item is None:
            raise IPCError("unknown stream")
        queue, task = item
        try:
            value = await asyncio.wait_for(queue.get(), timeout=15.0)
        except TimeoutError:
            # Bound each IPC handler even when the provider is quiet. The client
            # may poll again without pinning a server connection indefinitely.
            return {"pending": True}
        if value.get("done") or value.get("error"):
            self._streams.pop(stream_id, None)
            self._stream_slots.release()
            await asyncio.gather(task, return_exceptions=True)
        return value

    async def _stream_close(self, params: dict[str, Any]) -> bool:
        item = self._streams.pop(params["stream_id"], None)
        if item is None:
            return False
        _queue, task = item
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        self._stream_slots.release()
        return True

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
            await self._close_adapter({})
        finally:
            await self._server.close()


class AdapterWorkerRPCProxy:
    """NativeAdapter-compatible proxy for a worker-owned provider adapter."""

    def __init__(self, provider_id: str, host: str, port: int, secret: str,
                 *, timeout: float = 30.0) -> None:
        self._provider_id = provider_id
        self._client = AuthenticatedIPCClient(host, port, secret, timeout=timeout)
        self._manifest: ProviderCapabilities | None = None
        self._started = False

    @property
    def provider_id(self) -> str:
        return self._provider_id

    async def detect_capabilities(self) -> ProviderCapabilities:
        data = await self._client.call("adapter.describe")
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
        data = await self._client.call("adapter.invoke", {"request": _request_dict(request)})
        result = AdapterResult(**data)
        if result.request_id != request.request_id:
            raise IPCError("worker returned mismatched request id")
        return result

    async def cancel(self, request_id: str) -> bool:
        return bool(await self._client.call("adapter.cancel", {"request_id": request_id}))

    async def health(self) -> AdapterHealth:
        return AdapterHealth(**await self._client.call("adapter.health"))

    async def stream(self, request: AdapterRequest) -> AsyncIterator[AdapterEvent]:
        opened = await self._client.call("adapter.stream.open", {"request": _request_dict(request)})
        stream_id = opened["stream_id"]
        try:
            while True:
                item = await self._client.call("adapter.stream.next", {"stream_id": stream_id})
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
                await self._client.call("adapter.stream.close", {"stream_id": stream_id})
            except (IPCError, OSError, TimeoutError):
                # The caller's durable bridge records an uncertain outcome.
                pass

    async def close(self) -> None:
        if self._started:
            await self._client.call("adapter.close")
            self._started = False
