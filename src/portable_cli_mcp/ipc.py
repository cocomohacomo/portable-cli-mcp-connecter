"""Authenticated loopback JSON-RPC IPC for isolated provider workers."""
from __future__ import annotations

import asyncio
import hmac
import json
import secrets
from typing import Any, Awaitable, Callable


class IPCError(RuntimeError):
    pass


class AuthenticatedIPCServer:
    def __init__(self, handlers: dict[str, Callable[[dict[str, Any]], Awaitable[Any]]],
                 secret: str, *, host: str = "127.0.0.1", port: int = 0,
                 max_message_bytes: int = 1_000_000) -> None:
        if host not in ("127.0.0.1", "::1", "localhost"):
            raise ValueError("IPC must bind to loopback")
        if len(secret) < 32:
            raise ValueError("IPC secret must contain at least 32 characters")
        self.handlers, self.secret = handlers, secret
        self.host, self.port, self.max_message_bytes = host, port, max_message_bytes
        self.server: asyncio.AbstractServer | None = None

    async def start(self):
        self.server = await asyncio.start_server(self._client, self.host, self.port)
        return self.server.sockets[0].getsockname()[1]

    async def _client(self, reader, writer):
        try:
            while line := await reader.readline():
                if len(line) > self.max_message_bytes:
                    raise IPCError("message too large")
                try:
                    request = json.loads(line)
                    if not hmac.compare_digest(str(request.get("auth", "")), self.secret):
                        raise IPCError("unauthorized")
                    method = request.get("method")
                    handler = self.handlers.get(method)
                    if handler is None:
                        result = {"error": "method not found"}
                    else:
                        result = {"result": await handler(request.get("params") or {})}
                    response = {"id": request.get("id"), **result}
                except Exception as exc:
                    response = {"id": None, "error": type(exc).__name__}
                writer.write(json.dumps(response, ensure_ascii=False).encode() + b"\n")
                await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async def close(self):
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()
            self.server = None


class AuthenticatedIPCClient:
    def __init__(self, host: str, port: int, secret: str, *, timeout: float = 30):
        self.host, self.port, self.secret, self.timeout = host, port, secret, timeout
        self._sequence = 0

    async def call(self, method: str, params: dict[str, Any] | None = None):
        self._sequence += 1
        reader, writer = await asyncio.wait_for(asyncio.open_connection(self.host, self.port), self.timeout)
        try:
            writer.write(json.dumps({"jsonrpc":"2.0","id":self._sequence,"auth":self.secret,
                                     "method":method,"params":params or {}}).encode() + b"\n")
            await writer.drain()
            line = await asyncio.wait_for(reader.readline(), self.timeout)
            if not line:
                raise IPCError("IPC peer closed without response")
            response = json.loads(line)
            if response.get("error"):
                raise IPCError(str(response["error"]))
            return response.get("result")
        finally:
            writer.close()
            await writer.wait_closed()
