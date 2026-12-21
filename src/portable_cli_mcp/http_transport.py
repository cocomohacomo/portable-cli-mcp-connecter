"""Small JSON-mode MCP Streamable HTTP endpoint.

This implementation supports the MCP request/response path (initialize,
tools/list, tools/call, ping and session deletion). It deliberately does not
claim SSE server-push support; streaming notifications are exposed by the
durable event bridge and can be added as a separate negotiated transport mode.
Bind to loopback unless a separately authenticated tunnel is configured.
"""
from __future__ import annotations

import asyncio
import json
import secrets
import hashlib
from urllib.parse import urlsplit
from typing import Any, Callable

from .gateway import MCPGatewayService, GatewayAuthorizationError


class MCPHTTPError(RuntimeError):
    pass


class MCPStreamableHTTPServer:
    def __init__(self, gateway: MCPGatewayService, *, host: str = "127.0.0.1",
                 port: int = 8765, max_body_bytes: int = 1_000_000,
                 token_validator: Callable[[str], bool] | None = None) -> None:
        if host not in ("127.0.0.1", "::1", "localhost"):
            raise ValueError("MCP HTTP must bind to loopback; remote access requires a secured tunnel")
        if not 0 <= port <= 65535:
            raise ValueError("port must be 1..65535")
        self.gateway, self.host, self.port = gateway, host, port
        self.max_body_bytes = max_body_bytes
        self.token_validator = token_validator or (lambda _token: False)
        self._server: asyncio.AbstractServer | None = None
        self._sessions: dict[str, str] = {}

    async def start(self) -> None:
        if self._server is not None:
            raise MCPHTTPError("MCP HTTP server already started")
        self._server = await asyncio.start_server(self._handle, self.host, self.port, limit=65536)

    @property
    def sockets(self):
        return () if self._server is None else tuple(self._server.sockets or ())

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        self._sessions.clear()

    async def _response(self, writer, status: int, payload: Any = None, headers: dict[str, str] | None = None):
        body = b"" if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        phrases = {200: "OK", 202: "Accepted", 400: "Bad Request", 401: "Unauthorized",
                   403: "Forbidden", 404: "Not Found", 405: "Method Not Allowed",
                   413: "Payload Too Large", 500: "Internal Server Error"}
        extra = {"Content-Type": "application/json", "Content-Length": str(len(body)),
                 "Cache-Control": "no-store", "Connection": "close"}
        extra.update(headers or {})
        writer.write((f"HTTP/1.1 {status} {phrases.get(status,'Error')}\r\n" +
                      "".join(f"{k}: {v}\r\n" for k,v in extra.items()) + "\r\n").encode("ascii") + body)
        await writer.drain()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            line = await asyncio.wait_for(reader.readline(), 5)
            if not line:
                return
            parts = line.decode("ascii", "replace").strip().split()
            if len(parts) != 3:
                await self._response(writer, 400, {"error": "invalid request line"}); return
            method, path, _ = parts
            headers = {}
            while True:
                line = await asyncio.wait_for(reader.readline(), 5)
                if line in (b"\r\n", b"\n", b""):
                    break
                if b":" in line:
                    key, value = line.decode("latin-1").split(":", 1)
                    headers[key.strip().lower()] = value.strip()
            if path != "/mcp":
                await self._response(writer, 404, {"error": "not found"}); return
            auth = headers.get("authorization", "")
            if not auth.startswith("Bearer "):
                await self._response(writer, 401, {"error": "bearer token required"},
                                     {"WWW-Authenticate": "Bearer"}); return
            token = auth[7:].strip()
            if not self.token_validator(token):
                await self._response(writer, 401, {"error": "invalid or expired bearer token"},
                                     {"WWW-Authenticate": "Bearer"})
                return
            host_header = headers.get("host", "").lower()
            allowed_hosts = {"localhost", "127.0.0.1", "[::1]"}
            if host_header and not any(host_header == item or host_header.startswith(item + ":")
                                       for item in allowed_hosts):
                await self._response(writer, 400, {"error": "invalid Host header"}); return
            origin = headers.get("origin")
            if origin:
                parsed_origin = urlsplit(origin)
                if parsed_origin.scheme not in ("http", "https") or parsed_origin.hostname not in (
                    "localhost", "127.0.0.1", "::1"
                ):
                    await self._response(writer, 403, {"error": "Origin not allowed"}); return
            if method == "DELETE":
                session = headers.get("mcp-session-id", "")
                if self._sessions.get(session) != hashlib.sha256(token.encode()).hexdigest():
                    await self._response(writer, 404); return
                self._sessions.pop(session, None)
                await self._response(writer, 200); return
            if method != "POST":
                await self._response(writer, 405, {"error": "POST or DELETE required"},
                                     {"Allow": "POST, DELETE"}); return
            try:
                length = int(headers.get("content-length", "-1"))
            except ValueError:
                length = -1
            if length < 0:
                await self._response(writer, 400, {"error": "Content-Length required"}); return
            if length > self.max_body_bytes:
                await self._response(writer, 413, {"error": "request too large"}); return
            body = await asyncio.wait_for(reader.readexactly(length), 10)
            message = json.loads(body)
            if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                await self._response(writer, 400, {"error": "invalid JSON-RPC message"}); return
            method_name = message.get("method")
            params = message.get("params") or {}
            rpc_id = message.get("id")
            session = headers.get("mcp-session-id")
            response_headers = {"MCP-Protocol-Version": headers.get("mcp-protocol-version", "2025-03-26")}
            if method_name == "initialize":
                new_session = secrets.token_urlsafe(24)
                self._sessions[new_session] = hashlib.sha256(token.encode()).hexdigest()
                result = {"protocolVersion": "2025-03-26", "capabilities": {"tools": {"listChanged": False}},
                          "serverInfo": {"name": "portable-cli-mcp-connecter", "version": "0.1.0"}}
                response_headers["Mcp-Session-Id"] = new_session
            elif self._sessions.get(session) != hashlib.sha256(token.encode()).hexdigest():
                await self._response(writer, 404, {"error": "valid MCP session required"}); return
            elif method_name == "notifications/initialized":
                await self._response(writer, 202, None); return
            elif method_name == "ping":
                result = {}
            elif method_name == "tools/list":
                result = {"tools": self.gateway.list_tools(token)}
            elif method_name == "tools/call":
                name = params.get("name", "")
                if "__" not in name:
                    raise ValueError("invalid tool name")
                provider, capability = name.split("__", 1)
                capability = capability.replace("__", ".")
                payload = await self.gateway.call_tool(token, provider, capability, params.get("arguments") or {})
                result = {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
                          "structuredContent": payload, "isError": False}
            else:
                await self._response(writer, 400, {"jsonrpc":"2.0","id":rpc_id,
                    "error":{"code":-32601,"message":"method not found"}}); return
            if rpc_id is None:
                await self._response(writer, 202, None); return
            await self._response(writer, 200, {"jsonrpc":"2.0","id":rpc_id,"result":result}, response_headers)
        except GatewayAuthorizationError:
            await self._response(writer, 403, {"error": "insufficient scope"})
        except (ValueError, TypeError, json.JSONDecodeError, asyncio.IncompleteReadError) as exc:
            await self._response(writer, 400, {"error": str(exc)[:300]})
        except (asyncio.TimeoutError, ConnectionError):
            await self._response(writer, 400, {"error": "request timed out or connection closed"})
        except Exception:
            await self._response(writer, 500, {"error": "internal server error"})
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass
