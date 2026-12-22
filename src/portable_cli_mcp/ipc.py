"""Authenticated, bounded loopback JSON-RPC IPC primitives.

The protocol is deliberately small: one JSON object per UTF-8 line, bounded
frames, per-request authentication, and strict request/response correlation.
It is an internal process boundary, not a public network transport.
"""
from __future__ import annotations

import asyncio
import hmac
import json
import secrets
from collections.abc import Awaitable, Callable, Mapping
from typing import Any


class IPCError(RuntimeError):
    """IPC protocol, authentication, or peer failure."""


Handler = Callable[[dict[str, Any]], Awaitable[Any]]


def _encode_frame(value: Mapping[str, Any], max_message_bytes: int) -> bytes:
    try:
        raw = json.dumps(
            dict(value), ensure_ascii=False, allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8") + b"\n"
    except (TypeError, ValueError) as exc:
        raise IPCError("message is not JSON serializable") from exc
    if len(raw) > max_message_bytes:
        raise IPCError("message too large")
    return raw


def _decode_frame(raw: bytes, max_message_bytes: int) -> dict[str, Any]:
    if not raw or len(raw) > max_message_bytes or not raw.endswith(b"\n"):
        raise IPCError("invalid or oversized IPC frame")
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise IPCError("invalid IPC JSON frame") from exc
    if not isinstance(value, dict):
        raise IPCError("IPC frame must be a JSON object")
    return value


class AuthenticatedIPCServer:
    def __init__(
        self,
        handlers: dict[str, Handler],
        secret: str,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        max_message_bytes: int = 1_000_000,
        max_connections: int = 32,
    ) -> None:
        if host not in ("127.0.0.1", "::1", "localhost"):
            raise ValueError("IPC must bind to loopback")
        if not isinstance(secret, str) or len(secret) < 32:
            raise ValueError("IPC secret must contain at least 32 characters")
        if not 64 <= max_message_bytes <= 16_000_000:
            raise ValueError("max_message_bytes must be between 64 and 16000000")
        if not 1 <= max_connections <= 1024:
            raise ValueError("max_connections must be between 1 and 1024")
        if any(not isinstance(name, str) or not name for name in handlers):
            raise ValueError("IPC handler names must be non-empty strings")
        self.handlers, self.secret = dict(handlers), secret
        self.host, self.port = host, port
        self.max_message_bytes = max_message_bytes
        self._slots = asyncio.Semaphore(max_connections)
        self._writers: set[asyncio.StreamWriter] = set()
        self._client_tasks: set[asyncio.Task] = set()
        self.server: asyncio.AbstractServer | None = None

    async def start(self) -> int:
        if self.server is not None:
            raise IPCError("IPC server is already started")
        self.server = await asyncio.start_server(
            self._client, self.host, self.port,
            limit=self.max_message_bytes + 1,
        )
        return int(self.server.sockets[0].getsockname()[1])

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        current_task = asyncio.current_task()
        if current_task is not None:
            self._client_tasks.add(current_task)
        try:
            async with self._slots:
                self._writers.add(writer)
                while True:
                    try:
                        line = await reader.readline()
                    except (ValueError, asyncio.LimitOverrunError):
                        raise IPCError("message too large")
                    if not line:
                        break
                    request_id: Any = None
                    handler_failed = False
                    try:
                        request = _decode_frame(line, self.max_message_bytes)
                        request_id = request.get("id")
                        if not isinstance(request_id, (str, int)) or isinstance(request_id, bool):
                            raise IPCError("invalid request id")
                        supplied = request.get("auth")
                        if not isinstance(supplied, str) or not hmac.compare_digest(supplied, self.secret):
                            raise IPCError("unauthorized")
                        if request.get("jsonrpc") != "2.0":
                            raise IPCError("unsupported protocol version")
                        method = request.get("method")
                        if not isinstance(method, str) or not method:
                            raise IPCError("invalid method")
                        params = request.get("params", {})
                        if not isinstance(params, dict):
                            raise IPCError("params must be an object")
                        handler = self.handlers.get(method)
                        if handler is None:
                            raise IPCError("method not found")
                        handler_failed = True
                        result = await handler(params)
                        response = {"jsonrpc": "2.0", "id": request_id, "result": result}
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        # Never return exception text: provider errors may contain secrets.
                        response = {
                            "jsonrpc": "2.0", "id": request_id,
                            "error": {"code": "IPC_REQUEST_FAILED", "message": type(exc).__name__ if handler_failed else (str(exc) if isinstance(exc, IPCError) else type(exc).__name__)},
                        }
                    writer.write(_encode_frame(response, self.max_message_bytes))
                    await writer.drain()
        except (IPCError, ConnectionError, asyncio.CancelledError):
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionError, OSError):
                pass
            self._writers.discard(writer)
            if current_task is not None:
                self._client_tasks.discard(current_task)

    async def close(self) -> None:
        # Server.wait_closed() may wait for accepted client callbacks to finish.
        # Stop accepting first, but do not await it until those callbacks have
        # been cancelled and drained, otherwise shutdown deadlocks on handlers
        # that are intentionally blocked waiting for cancellation.
        server = self.server
        self.server = None
        if server is not None:
            server.close()

        writers = tuple(self._writers)
        for writer in writers:
            writer.close()

        current_task = asyncio.current_task()
        client_tasks = tuple(
            task for task in self._client_tasks
            if task is not current_task and not task.done()
        )
        for task in client_tasks:
            task.cancel()

        if client_tasks:
            _, pending = await asyncio.wait(client_tasks, timeout=5.0)
            if pending:
                # A cancellation-resistant callback must not make shutdown unbounded.
                # Keep these tasks tracked; their _client finally blocks discard them
                # if they eventually exit. The listener and writers are still closed.
                for task in pending:
                    task.cancel()

        if server is not None:
            await asyncio.wait_for(server.wait_closed(), timeout=5.0)
        if writers:
            await asyncio.wait_for(
                asyncio.gather(*(writer.wait_closed() for writer in writers), return_exceptions=True),
                timeout=5.0,
            )
        self._writers.clear()
        # Do not clear _client_tasks here: a callback that suppressed cancellation
        # remains tracked until its own finally block removes it.


class AuthenticatedIPCClient:
    def __init__(
        self,
        host: str,
        port: int,
        secret: str,
        *,
        timeout: float = 30,
        max_message_bytes: int = 1_000_000,
    ) -> None:
        if host not in ("127.0.0.1", "::1", "localhost"):
            raise ValueError("IPC client must connect to loopback")
        if not 1 <= port <= 65535:
            raise ValueError("invalid IPC port")
        if not isinstance(secret, str) or len(secret) < 32:
            raise ValueError("IPC secret must contain at least 32 characters")
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        self.host, self.port, self.secret = host, port, secret
        self.timeout, self.max_message_bytes = timeout, max_message_bytes

    async def call(
        self, method: str, params: dict[str, Any] | None = None,
        *, response_timeout: float | None = None,
    ):
        if not isinstance(method, str) or not method:
            raise ValueError("method must be a non-empty string")
        if params is not None and not isinstance(params, dict):
            raise TypeError("params must be an object")
        request_id = secrets.token_hex(16)
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(self.host, self.port, limit=self.max_message_bytes + 1), self.timeout
        )
        try:
            writer.write(_encode_frame({
                "jsonrpc": "2.0", "id": request_id, "auth": self.secret,
                "method": method, "params": params or {},
            }, self.max_message_bytes))
            await asyncio.wait_for(writer.drain(), self.timeout)
            line = await asyncio.wait_for(
                reader.readline(), self.timeout if response_timeout is None else response_timeout
            )
            response = _decode_frame(line, self.max_message_bytes)
            if response.get("jsonrpc") != "2.0" or response.get("id") != request_id:
                raise IPCError("IPC response correlation failed")
            error = response.get("error")
            if error is not None:
                if isinstance(error, dict):
                    raise IPCError(str(error.get("message", "remote IPC error")))
                raise IPCError("remote IPC error")
            if "result" not in response:
                raise IPCError("IPC response has no result")
            return response["result"]
        except asyncio.TimeoutError as exc:
            raise IPCError("IPC request timed out; remote outcome may be unknown") from exc
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionError, OSError):
                pass
