"""MCP Streamable HTTP endpoint with JSON and resumable SSE delivery.

The server always binds to loopback. Requests that arrive through a tunnel are served
only for the configured public host name, and only with OAuth access tokens.
SSE replay is bounded to the most recent 512 published JSON-RPC messages.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import ipaddress
import json
import secrets
import sqlite3
import time
from collections import OrderedDict, deque
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

from .gateway import MCPGatewayService, GatewayAuthorizationError, MissingRequiredClientCapability
from .oauth import OAuthProvider


class MCPHTTPError(RuntimeError):
    pass


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object member")
        result[key] = value
    return result


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"non-standard JSON constant: {value}")


def _strict_json_loads(payload: bytes) -> Any:
    """Decode RFC JSON without duplicate members or NaN/Infinity extensions."""
    return json.loads(
        payload,
        object_pairs_hook=_unique_json_object,
        parse_constant=_reject_json_constant,
    )


_HTTP_TOKEN_CHARS = frozenset(
    "!#$%&'*+-.^_`|~0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
)


_MCP_LOG_LEVELS = ("debug", "info", "notice", "warning", "error", "critical", "alert", "emergency")


def _log_level_allows(configured_level: str | None, notification: dict[str, Any]) -> bool:
    if notification.get("method") != "notifications/message":
        return True
    if configured_level not in _MCP_LOG_LEVELS:
        return False
    params = notification.get("params")
    if not isinstance(params, dict):
        return False
    message_level = params.get("level")
    if message_level not in _MCP_LOG_LEVELS:
        return False
    return _MCP_LOG_LEVELS.index(message_level) >= _MCP_LOG_LEVELS.index(configured_level)


def _accepts_media_type(header: str, media_type: str) -> bool:
    for item in header.split(","):
        parts = [part.strip() for part in item.split(";")]
        if not parts or parts[0].lower() != media_type:
            continue
        quality = 1.0
        for parameter in parts[1:]:
            if parameter.lower().startswith("q="):
                try:
                    quality = float(parameter[2:])
                except ValueError:
                    quality = 0.0
                break
        if 0.0 < quality <= 1.0:
            return True
    return False


def _mcp_request_id(
    token: str, scope: str, rpc_id: str | int, tool_name: str, arguments: dict[str, Any]
) -> str:
    """Derive the ledger request ID. ``scope`` is what makes the JSON-RPC ID unique.

    Clients restart JSON-RPC IDs for every connection, so without it a repeated
    prompt in a new conversation would be mistaken for a retry of the old one.
    """
    fingerprint = hashlib.sha256(json.dumps(
        {"tool": tool_name, "arguments": arguments},
        ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")).hexdigest()[:16]
    token_fingerprint = hashlib.sha256(f"{token}\0{scope}".encode("utf-8")).hexdigest()[:12]
    rpc_fingerprint = hashlib.sha256(json.dumps(
        rpc_id, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")).hexdigest()[:12]
    return f"mcp-{token_fingerprint}-{rpc_fingerprint}-{fingerprint}"


def _mcp_tool_result(
    payload: Any, server_meta: dict[str, Any] | None = None, *, modern: bool = False
) -> dict[str, Any]:
    if isinstance(payload, dict) and (
        isinstance(payload.get("content"), list) or payload.get("resultType") == "input_required"
    ):
        result = dict(payload)
    else:
        value = payload if isinstance(payload, dict) else {"value": payload}
        state = value.get("run", {}).get("state")
        result = {
            "content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}],
            "isError": state in ("failed", "cancelled", "unknown"),
        }
        if isinstance(value.get("text"), str) and "run" in value:
            # The agent's answer as plain text, once: a JSON copy would only
            # use up the client's result size limit.
            result["content"][0]["text"] = value["text"]
        elif not modern:
            result["structuredContent"] = value
    if modern and result.get("resultType") != "input_required":
        result["resultType"] = "complete"
    if server_meta is not None:
        result.setdefault("_meta", server_meta)
    return result


def _contains_mcp_header_annotation(value: Any) -> bool:
    if isinstance(value, dict):
        return "x-mcp-header" in value or any(
            _contains_mcp_header_annotation(child) for child in value.values()
        )
    if isinstance(value, list):
        return any(_contains_mcp_header_annotation(child) for child in value)
    return False


def _mcp_header_parameters(schema: Any) -> list[tuple[tuple[str, ...], str, dict[str, Any]]]:
    """Collect valid x-mcp-header declarations reachable only via properties."""
    if not isinstance(schema, dict):
        return []
    found: list[tuple[tuple[str, ...], str, dict[str, Any]]] = []
    seen: set[str] = set()
    token_chars = "!#$%&'*+-.^_" + chr(96) + "|~"

    def visit(node: Any, path: tuple[str, ...]) -> None:
        if not isinstance(node, dict):
            return
        if "x-mcp-header" in node:
            header_name = node["x-mcp-header"]
            value_type = node.get("type")
            if (
                not path
                or not isinstance(header_name, str)
                or not header_name
                or any(not (char.isascii() and (char.isalnum() or char in token_chars)) for char in header_name)
                or header_name.lower() in seen
                or value_type not in ("string", "integer", "boolean")
            ):
                raise ValueError("invalid x-mcp-header annotation")
            if value_type == "integer":
                for bound in ("minimum", "maximum"):
                    if bound in node and (
                        isinstance(node[bound], bool)
                        or not isinstance(node[bound], int)
                        or abs(node[bound]) > (2**53 - 1)
                    ):
                        raise ValueError("x-mcp-header integer bounds exceed JavaScript safe range")
            seen.add(header_name.lower())
            found.append((path, header_name, node))
        for key, child in node.items():
            if key == "x-mcp-header":
                continue
            if key == "properties" and isinstance(child, dict):
                for property_name, property_schema in child.items():
                    visit(property_schema, path + (property_name,))
            elif _contains_mcp_header_annotation(child):
                raise ValueError("x-mcp-header must be reachable only through properties")

    visit(schema, ())
    return found


def _nested_argument(arguments: dict[str, Any], path: tuple[str, ...]) -> Any:
    current: Any = arguments
    for key in path:
        if not isinstance(current, dict) or key not in current:
            return None
        current = current[key]
    return current


def _decode_mcp_header_value(value: str) -> str:
    if value.startswith("=?base64?") and value.endswith("?="):
        encoded = value[len("=?base64?"):-2]
        try:
            return base64.b64decode(encoded, validate=True).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError, ValueError) as exc:
            raise ValueError("invalid Base64 sentinel in Mcp-Param header") from exc
    try:
        value.encode("ascii")
    except UnicodeEncodeError as exc:
        raise ValueError("non-ASCII Mcp-Param value requires Base64 sentinel") from exc
    if value != value.strip() or any(
        not (char == "\t" or 0x20 <= ord(char) <= 0x7E) for char in value
    ):
        raise ValueError("invalid characters in Mcp-Param header")
    return value


def _validate_mcp_parameter_headers(
    schema: dict[str, Any], arguments: dict[str, Any], headers: dict[str, str]
) -> None:
    for path, name, property_schema in _mcp_header_parameters(schema):
        header_key = f"mcp-param-{name}".lower()
        present = _nested_argument(arguments, path)
        header_value = headers.get(header_key)
        if present is None:
            if header_value is not None:
                raise ValueError(f"unexpected {header_key} for absent/null argument")
            continue
        if header_value is None:
            raise ValueError(f"missing {header_key} for parameter {'.'.join(path)}")
        decoded = _decode_mcp_header_value(header_value)
        kind = property_schema["type"]
        if kind == "string":
            if not isinstance(present, str) or decoded != present:
                raise ValueError(f"{header_key} does not match body parameter")
        elif kind == "integer":
            if (
                isinstance(present, bool) or not isinstance(present, int)
                or abs(present) > (2**53 - 1)
            ):
                raise ValueError(f"{'.'.join(path)} must be a safe integer")
            try:
                matches = int(decoded, 10) == present
            except ValueError:
                matches = False
            if not matches:
                raise ValueError(f"{header_key} does not match body parameter")
        elif kind == "boolean":
            if not isinstance(present, bool) or decoded != ("true" if present else "false"):
                raise ValueError(f"{header_key} does not match body parameter")


async def _read_http_body(
    reader: asyncio.StreamReader, headers: dict[str, str], max_bytes: int
) -> bytes:
    transfer_encoding = headers.get("transfer-encoding", "").strip().lower()
    if transfer_encoding:
        if transfer_encoding != "chunked" or "content-length" in headers:
            raise ValueError("unsupported or ambiguous Transfer-Encoding")
        body = bytearray()
        while True:
            line = await asyncio.wait_for(reader.readline(), 10)
            if not line.endswith(b"\r\n"):
                raise ValueError("invalid chunk-size line")
            size_text = line[:-2].split(b";", 1)[0].strip()
            try:
                size = int(size_text, 16)
            except ValueError as exc:
                raise ValueError("invalid chunk size") from exc
            if size < 0:
                raise ValueError("invalid negative chunk size")
            if size == 0:
                while True:
                    trailer = await asyncio.wait_for(reader.readline(), 10)
                    if trailer in (b"\r\n", b"\n", b""):
                        return bytes(body)
                    if b":" not in trailer:
                        raise ValueError("invalid chunk trailer")
            if len(body) + size > max_bytes:
                raise OverflowError("request too large")
            chunk = await asyncio.wait_for(reader.readexactly(size), 10)
            ending = await asyncio.wait_for(reader.readexactly(2), 10)
            if ending != b"\r\n":
                raise ValueError("invalid chunk terminator")
            body.extend(chunk)
    try:
        length = int(headers.get("content-length", "-1"))
    except ValueError as exc:
        raise ValueError("invalid Content-Length") from exc
    if length < 0:
        raise ValueError("Content-Length or chunked Transfer-Encoding required")
    if length > max_bytes:
        raise OverflowError("request too large")
    return await asyncio.wait_for(reader.readexactly(length), 10)


class _SessionStore:
    """Remembers MCP sessions across restarts.

    Clients should start over when a session is gone, but some keep using the
    old one, and then every call fails after a restart. Only digests are kept.
    """

    _LIFETIME_SECONDS = 30 * 86_400

    def __init__(self, path: str | Path) -> None:
        self.path = path
        with self._connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS mcp_sessions(
                session_digest TEXT PRIMARY KEY, owner TEXT NOT NULL,
                protocol_version TEXT NOT NULL, used_at REAL NOT NULL)""")
            db.execute("DELETE FROM mcp_sessions WHERE used_at<?", (time.time() - self._LIFETIME_SECONDS,))

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        try:
            yield db
        finally:
            db.close()

    @staticmethod
    def _digest(session: str) -> str:
        return hashlib.sha256(session.encode()).hexdigest()

    def add(self, session: str, owner: str, version: str) -> None:
        with self._connect() as db:
            db.execute("INSERT OR REPLACE INTO mcp_sessions VALUES(?,?,?,?)",
                       (self._digest(session), owner, version, time.time()))

    def restore(self, session: str, owner: str) -> str | None:
        """The session's protocol version, if this owner started it."""
        with self._connect() as db:
            row = db.execute("""UPDATE mcp_sessions SET used_at=? WHERE session_digest=? AND owner=?
                AND used_at>=? RETURNING protocol_version""",
                (time.time(), self._digest(session), owner, time.time() - self._LIFETIME_SECONDS)).fetchone()
        return None if row is None else str(row[0])

    def remove(self, session: str) -> None:
        with self._connect() as db:
            db.execute("DELETE FROM mcp_sessions WHERE session_digest=?", (self._digest(session),))


class _UnauthenticatedLimiter:
    """Bounds public requests that carry no valid access token, per client and in total."""

    WINDOW_SECONDS = 60.0
    PER_CLIENT = 30
    TOTAL = 300
    MAX_CLIENTS = 1000

    def __init__(self) -> None:
        self._started = time.monotonic()
        self._total = 0
        self._clients: OrderedDict[str, int] = OrderedDict()

    def allow(self, client: str) -> bool:
        now = time.monotonic()
        if now - self._started >= self.WINDOW_SECONDS:
            self._started, self._total = now, 0
            self._clients.clear()
        self._total += 1
        self._clients[client] = self._clients.get(client, 0) + 1
        if len(self._clients) > self.MAX_CLIENTS:
            self._clients.popitem(last=False)
        return self._total <= self.TOTAL and self._clients.get(client, 0) <= self.PER_CLIENT


class MCPStreamableHTTPServer:
    def __init__(
        self,
        gateway: MCPGatewayService,
        *,
        host: str = "127.0.0.1",
        port: int = 8765,
        max_body_bytes: int = 1_000_000,
        token_validator: Callable[[str], bool] | None = None,
        allow_anonymous_loopback: bool = False,
        oauth: OAuthProvider | None = None,
        session_db: str | Path | None = None,
    ) -> None:
        if oauth is not None and allow_anonymous_loopback:
            # A tunnel connects from loopback, so this would expose the server.
            raise ValueError("anonymous loopback access cannot be combined with a public URL")
        if host not in ("127.0.0.1", "::1", "localhost"):
            raise ValueError("MCP HTTP must bind to loopback; remote access requires a secured tunnel")
        if not 0 <= port <= 65535:
            raise ValueError("port must be 0..65535")
        if not 1024 <= max_body_bytes <= 16_000_000:
            raise ValueError("max_body_bytes must be between 1024 and 16000000")
        self.gateway, self.host, self.port = gateway, host, port
        self.max_body_bytes = max_body_bytes
        self.oauth = oauth
        local_token_validator = token_validator or (lambda _token: False)
        base_token_validator = (
            local_token_validator if oauth is None
            else lambda value: oauth.authenticate(value) or local_token_validator(value)
        )
        self.allow_anonymous_loopback = bool(allow_anonymous_loopback)
        self.token_validator = (
            lambda value: value == "__anonymous_loopback__" or base_token_validator(value)
            if self.allow_anonymous_loopback else base_token_validator(value)
        )
        self._server: asyncio.AbstractServer | None = None
        self._sessions: dict[str, str] = {}
        self._session_protocol_versions: dict[str, str] = {}
        self._session_log_levels: dict[str, str] = {}
        self._events: dict[str, deque[tuple[int, dict[str, Any]]]] = {}
        self._session_event_ids: dict[str, int] = {}
        self._event_condition = asyncio.Condition()
        self._sse_writers: set[asyncio.StreamWriter] = set()
        self._active_calls: dict[tuple[str, str], dict[str, Any]] = {}
        self._modern_tasks: set[asyncio.Task] = set()
        self._subscription_tasks: set[asyncio.Task] = set()
        self._connection_tasks: set[asyncio.Task] = set()
        self._shutdown_event = asyncio.Event()
        self._limiter = _UnauthenticatedLimiter()
        self._session_store = None if session_db is None else _SessionStore(session_db)

    def _restore_session(self, session: str | None, owner: str, last_event_id: str) -> None:
        if self._session_store is None or not session or session in self._sessions:
            return
        version = self._session_store.restore(session, owner)
        if version is None:
            return
        self._sessions[session] = owner
        self._session_protocol_versions[session] = version
        self._session_log_levels[session] = ""
        # Events from before the restart are gone; go on counting after them.
        if last_event_id.isascii() and last_event_id.isdigit() and len(last_event_id) < 16:
            self._session_event_ids[session] = int(last_event_id)

    async def _rate_limited(self, writer: asyncio.StreamWriter, headers: dict[str, str]) -> bool:
        """Count one unauthenticated public request; answer 429 and return True over the limit."""
        # The tunnel appends the address it saw, so only the last entry is trustworthy.
        client = headers.get("x-forwarded-for", "").rsplit(",", 1)[-1].strip()
        if self._limiter.allow(client):
            return False
        await self._response(writer, 429, {"error": "too many requests"}, {"Retry-After": "60"})
        return True

    def _token_owner(self, token: str) -> str:
        """Digest that owns a session; stable across OAuth access-token refreshes."""
        grant_id = None if self.oauth is None else self.oauth.grant_id(token)
        identity = token if grant_id is None else f"oauth-grant:{grant_id}"
        return hashlib.sha256(identity.encode()).hexdigest()

    async def _handle_oauth(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
        method: str, target: str, headers: dict[str, str],
    ) -> None:
        body = b""
        if method == "POST":
            try:
                body = await _read_http_body(reader, headers, 16_384)
            except OverflowError:
                await self._response(writer, 413, {"error": "request too large"})
                return
        path, _, query = target.partition("?")
        content_type = headers.get("content-type", "").split(";", 1)[0].strip().lower()
        response = self.oauth.handle(method, path, query, content_type, body)
        await self._response(writer, response.status, response.body, response.headers)

    async def start(self) -> None:
        if self._server is not None:
            raise MCPHTTPError("MCP HTTP server already started")
        self._server = await asyncio.start_server(self._handle, self.host, self.port, limit=65536)

    @property
    def sockets(self):
        return () if self._server is None else tuple(self._server.sockets or ())

    async def close(self) -> None:
        self._shutdown_event.set()
        # Stop accepting new connections immediately, but defer wait_closed().
        # asyncio.Server.wait_closed() also waits for accepted client connections
        # to finish. Waiting here deadlocks shutdown when an active request is
        # blocked on a provider call, because those handlers are cancelled below.
        server = self._server
        if server is not None:
            server.close()
            self._server = None
        subscription_tasks = tuple(self._subscription_tasks)
        if subscription_tasks:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*subscription_tasks, return_exceptions=True),
                    timeout=1.0,
                )
            except TimeoutError:
                for task in subscription_tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.wait_for(
                    asyncio.gather(*subscription_tasks, return_exceptions=True), timeout=1.0
                )
        async with self._event_condition:
            self._event_condition.notify_all()
        active = tuple(self._active_calls.values())
        self._active_calls.clear()
        for call in active:
            task = call["task"]
            if not task.done():
                task.cancel()
        if active:
            await asyncio.wait_for(
                asyncio.gather(*(call["task"] for call in active), return_exceptions=True),
                timeout=5.0,
            )
        modern_tasks = tuple(self._modern_tasks)
        self._modern_tasks.clear()
        for task in modern_tasks:
            if not task.done():
                task.cancel()
        if modern_tasks:
            await asyncio.wait_for(
                asyncio.gather(*modern_tasks, return_exceptions=True), timeout=5.0
            )
        self._sessions.clear()
        self._session_protocol_versions.clear()
        self._session_log_levels.clear()
        self._events.clear()
        self._session_event_ids.clear()
        for writer in tuple(self._sse_writers):
            writer.close()
        self._sse_writers.clear()
        current_task = asyncio.current_task()
        connection_tasks = tuple(
            task for task in self._connection_tasks if task is not current_task and not task.done()
        )
        for task in connection_tasks:
            task.cancel()
        if connection_tasks:
            await asyncio.wait_for(
                asyncio.gather(*connection_tasks, return_exceptions=True), timeout=5.0
            )
        # All accepted handlers have now been cancelled/closed. Only now can
        # wait_closed() complete without waiting on handlers that shutdown itself
        # has not yet had a chance to stop.
        if server is not None:
            await asyncio.wait_for(server.wait_closed(), timeout=5.0)

    async def publish_event(self, message: dict[str, Any], *, token: str, session_id: str) -> int:
        """Publish a JSON-RPC message to one bearer identity and its replay buffer."""
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            raise ValueError("SSE event must be a JSON-RPC 2.0 object")
        if not isinstance(token, str) or not self.token_validator(token):
            raise ValueError("valid bearer token is required to publish an SSE event")
        if not isinstance(session_id, str) or not session_id or self._sessions.get(session_id) != self._token_owner(token):
            raise ValueError("valid MCP session is required to publish an SSE event")
        encoded = json.dumps(message, ensure_ascii=False, separators=(",", ":"))
        if len(encoded.encode("utf-8")) > self.max_body_bytes:
            raise ValueError("SSE event exceeds configured size limit")
        async with self._event_condition:
            event_id = self._session_event_ids.get(session_id, 0) + 1
            self._session_event_ids[session_id] = event_id
            events = self._events.setdefault(session_id, deque(maxlen=512))
            events.append((event_id, dict(message)))
            self._event_condition.notify_all()
            return event_id

    async def _sse_stream(
        self,
        writer: asyncio.StreamWriter,
        last_event_id: int,
        token: str,
        session_id: str,
        protocol_version: str,
    ) -> None:
        self._sse_writers.add(writer)
        cursor = last_event_id
        try:
            writer.write(
                (
                    "HTTP/1.1 200 OK\r\n"
                    "Content-Type: text/event-stream\r\n"
                    "Cache-Control: no-cache, no-store\r\n"
                    "Connection: keep-alive\r\n"
                    "MCP-Protocol-Version: 2025-03-26\r\n\r\n"
                ).encode("ascii")
            )
            await writer.drain()
            token_digest = self._token_owner(token)
            while not writer.is_closing():
                if not self.token_validator(token) or self._sessions.get(session_id) != token_digest:
                    return
                async with self._event_condition:
                    events = self._events.get(session_id, ())
                    if events and cursor < events[0][0] - 1:
                        writer.write(b'event: reset\ndata: {"reason":"replay_window_expired"}\n\n')
                        await writer.drain()
                        return
                    pending = [(event_id, message) for event_id, message in events if event_id > cursor]
                    if not pending:
                        try:
                            await asyncio.wait_for(self._event_condition.wait(), 15.0)
                        except TimeoutError:
                            pending = []
                        else:
                            events = self._events.get(session_id, ())
                            pending = [(event_id, message) for event_id, message in events if event_id > cursor]
                if not self.token_validator(token) or self._sessions.get(session_id) != token_digest:
                    return
                if not pending:
                    writer.write(b": keep-alive\n\n")
                    await writer.drain()
                    continue
                for event_id, message in pending:
                    data = json.dumps(message, ensure_ascii=False, separators=(",", ":"))
                    writer.write(f"id: {event_id}\nevent: message\ndata: {data}\n\n".encode("utf-8"))
                    cursor = event_id
                await writer.drain()
        except (ConnectionError, OSError, asyncio.CancelledError):
            return
        finally:
            self._sse_writers.discard(writer)

    async def _sse_messages_response(
        self,
        writer: asyncio.StreamWriter,
        messages: list[dict[str, Any]],
        headers: dict[str, str] | None = None,
    ) -> None:
        """Send ordered JSON-RPC notifications followed by the request result."""
        extra = {
            "Content-Type": "text/event-stream",
            "Cache-Control": "no-store",
            "Connection": "close",
        }
        extra.update(headers or {})
        head = (
            "HTTP/1.1 200 OK\r\n"
            + "".join(f"{key}: {value}\r\n" for key, value in extra.items())
            + "\r\n"
        )
        chunks = [head.encode("ascii")]
        for message in messages:
            data = json.dumps(message, ensure_ascii=False, separators=(",", ":"))
            chunks.append(f"event: message\ndata: {data}\n\n".encode("utf-8"))
        writer.writelines(chunks)
        await writer.drain()

    async def _sse_response(
        self,
        writer: asyncio.StreamWriter,
        payload: Any,
        headers: dict[str, str] | None = None,
    ) -> None:
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        extra = {
            "Content-Type": "text/event-stream",
            "Cache-Control": "no-store",
            "Connection": "close",
        }
        extra.update(headers or {})
        head = (
            "HTTP/1.1 200 OK\r\n"
            + "".join(f"{key}: {value}\r\n" for key, value in extra.items())
            + "\r\n"
        )
        writer.write(head.encode("ascii") + f"event: message\ndata: {data}\n\n".encode("utf-8"))
        await writer.drain()

    async def _response(
        self,
        writer: asyncio.StreamWriter,
        status: int,
        payload: Any = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        if isinstance(payload, bytes):
            body = payload
        else:
            body = b"" if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        phrases = {
            200: "OK",
            201: "Created",
            202: "Accepted",
            302: "Found",
            400: "Bad Request",
            401: "Unauthorized",
            403: "Forbidden",
            404: "Not Found",
            405: "Method Not Allowed",
            406: "Not Acceptable",
            409: "Conflict",
            413: "Payload Too Large",
            429: "Too Many Requests",
            500: "Internal Server Error",
        }
        extra = {
            "Content-Type": "application/json",
            "Content-Length": str(len(body)),
            "Cache-Control": "no-store",
            "Connection": "close",
        }
        extra.update(headers or {})
        head = (
            f"HTTP/1.1 {status} {phrases.get(status, 'Error')}\r\n"
            + "".join(f"{key}: {value}\r\n" for key, value in extra.items())
            + "\r\n"
        )
        writer.write(head.encode("ascii") + body)
        await writer.drain()

    @staticmethod
    def _decode_mcp_name(value: str) -> str:
        """Decode the 2026 MCP Base64 sentinel or validate a plain header value."""
        if value.startswith("=?base64?") and value.endswith("?="):
            encoded = value[len("=?base64?"):-2]
            try:
                return base64.b64decode(encoded, validate=True).decode("utf-8")
            except (binascii.Error, UnicodeDecodeError, ValueError) as exc:
                raise ValueError("invalid Base64-encoded Mcp-Name") from exc
        try:
            value.encode("ascii")
        except UnicodeEncodeError as exc:
            raise ValueError("Mcp-Name must use Base64 sentinel for non-ASCII values") from exc
        if value != value.strip() or any(ord(char) < 0x20 or ord(char) > 0x7e for char in value):
            raise ValueError("Mcp-Name contains invalid header characters")
        return value

    async def _handle_2026_request(
        self, writer: asyncio.StreamWriter, message: dict[str, Any],
        headers: dict[str, str], token: str,
    ) -> None:
        """Handle the stateless 2026-07-28 Streamable HTTP profile."""
        rpc_id = message.get("id")
        method_name = message.get("method")
        params = message.get("params", {})
        if not isinstance(params, dict):
            await self._response(writer, 400, {"jsonrpc": "2.0", "id": rpc_id,
                "error": {"code": -32602, "message": "params must be an object"}})
            return
        meta = params.get("_meta")
        if not isinstance(meta, dict):
            await self._response(writer, 400, {"jsonrpc": "2.0", "id": rpc_id,
                "error": {"code": -32602, "message": "params._meta must be an object"}})
            return
        protocol_version = meta.get("io.modelcontextprotocol/protocolVersion")
        client_capabilities = meta.get("io.modelcontextprotocol/clientCapabilities")
        client_info = meta.get("io.modelcontextprotocol/clientInfo")
        if not isinstance(protocol_version, str) or not protocol_version:
            await self._response(writer, 400, {"jsonrpc": "2.0", "id": rpc_id,
                "error": {"code": -32602, "message": "protocolVersion is required"}})
            return
        if not isinstance(client_capabilities, dict):
            await self._response(writer, 400, {"jsonrpc": "2.0", "id": rpc_id,
                "error": {"code": -32602, "message": "clientCapabilities is required and must be an object"}})
            return
        if client_info is not None and (
            not isinstance(client_info, dict)
            or not isinstance(client_info.get("name"), str)
            or not client_info.get("name")
            or not isinstance(client_info.get("version"), str)
            or not client_info.get("version")
        ):
            await self._response(writer, 400, {"jsonrpc": "2.0", "id": rpc_id,
                "error": {"code": -32602, "message": "clientInfo requires non-empty name and version strings"}})
            return
        if headers.get("mcp-protocol-version") != protocol_version:
            await self._response(writer, 400, {"jsonrpc": "2.0", "id": rpc_id,
                "error": {"code": -32020, "message": "HeaderMismatch: protocol version",
                          "data": {"header": headers.get("mcp-protocol-version"),
                                   "body": protocol_version}}})
            return
        if protocol_version != "2026-07-28":
            await self._response(writer, 400, {"jsonrpc": "2.0", "id": rpc_id,
                "error": {"code": -32022, "message": "Unsupported protocol version",
                          "data": {"supported": ["2026-07-28"], "requested": protocol_version}}})
            return
        if headers.get("mcp-method") != method_name:
            await self._response(writer, 400, {"jsonrpc": "2.0", "id": rpc_id,
                "error": {"code": -32020, "message": "HeaderMismatch: Mcp-Method"}})
            return
        accept = headers.get("accept", "")
        if (
            not _accepts_media_type(accept, "application/json")
            or not _accepts_media_type(accept, "text/event-stream")
        ):
            await self._response(writer, 406, {"jsonrpc": "2.0", "id": rpc_id,
                "error": {"code": -32600, "message": "Accept must include application/json and text/event-stream"}})
            return
        if method_name == "tools/call":
            name = params.get("name")
            if not isinstance(name, str) or not name:
                await self._response(writer, 400, {"jsonrpc": "2.0", "id": rpc_id,
                    "error": {"code": -32602, "message": "tools/call requires params.name"}})
                return
            try:
                header_name = self._decode_mcp_name(headers.get("mcp-name", ""))
            except ValueError:
                header_name = None
            if header_name != name:
                await self._response(writer, 400, {"jsonrpc": "2.0", "id": rpc_id,
                    "error": {"code": -32020, "message": "HeaderMismatch: Mcp-Name"}})
                return
        elif "mcp-name" in headers:
            await self._response(writer, 400, {"jsonrpc": "2.0", "id": rpc_id,
                "error": {"code": -32020, "message": "Mcp-Name is not valid for this method"}})
            return

        if rpc_id is None:
            # The 2026 transport does not define client notifications in the
            # core profile. Reject rather than silently treating old initialize
            # lifecycle notifications as stateful session operations.
            await self._response(writer, 202)
            return
        if isinstance(rpc_id, bool) or not isinstance(rpc_id, (str, int)):
            await self._response(writer, 400, {"jsonrpc": "2.0", "id": None,
                "error": {"code": -32600, "message": "invalid JSON-RPC id"}})
            return

        server_meta = {
            "io.modelcontextprotocol/serverInfo": {
                "name": "portable-cli-mcp-connecter", "version": "0.1.0"
            }
        }
        if method_name == "server/discover":
            result: dict[str, Any] = {
                "resultType": "complete",
                "supportedVersions": ["2026-07-28", "2025-11-25", "2025-06-18", "2025-03-26"],
                "capabilities": {"tools": {}},
                "_meta": server_meta,
                "ttlMs": 0,
                "cacheScope": "private",
            }
        elif method_name == "tools/list":
            tools = self.gateway.list_tools(token)
            valid_tools = []
            for tool in tools:
                try:
                    _mcp_header_parameters(tool.get("inputSchema", {}))
                except ValueError:
                    continue
                valid_tools.append(tool)
            result = {
                "resultType": "complete",
                "tools": valid_tools,
                "_meta": server_meta,
                "ttlMs": 0,
                "cacheScope": "private",
            }
        elif method_name == "subscriptions/listen":
            requested = params.get("notifications")
            if not isinstance(requested, dict):
                await self._response(writer, 400, {"jsonrpc": "2.0", "id": rpc_id,
                    "error": {"code": -32602, "message": "subscriptions/listen requires notifications object"}})
                return
            for key in ("toolsListChanged", "promptsListChanged", "resourcesListChanged"):
                if key in requested and not isinstance(requested[key], bool):
                    await self._response(writer, 400, {"jsonrpc": "2.0", "id": rpc_id,
                        "error": {"code": -32602, "message": f"notifications.{key} must be a boolean"}})
                    return
            resource_subscriptions = requested.get("resourceSubscriptions", [])
            if (
                not isinstance(resource_subscriptions, list)
                or len(resource_subscriptions) > 1000
                or any(not isinstance(uri, str) or not urlsplit(uri).scheme for uri in resource_subscriptions)
            ):
                await self._response(writer, 400, {"jsonrpc": "2.0", "id": rpc_id,
                    "error": {"code": -32602, "message": "resourceSubscriptions must be a list of absolute URIs"}})
                return
            # This gateway does not currently emit list-change or resource-change
            # notifications, so acknowledge an empty supported subset.
            accepted: dict[str, Any] = {}
            subscription_id = secrets.token_urlsafe(18)
            current = asyncio.current_task()
            if current is not None:
                self._subscription_tasks.add(current)
            self._sse_writers.add(writer)
            try:
                writer.write((
                    "HTTP/1.1 200 OK\r\n"
                    "Content-Type: text/event-stream\r\n"
                    "Cache-Control: no-cache, no-store\r\n"
                    "X-Accel-Buffering: no\r\n"
                    "Connection: keep-alive\r\n"
                    "MCP-Protocol-Version: 2026-07-28\r\n\r\n"
                ).encode("ascii"))
                await writer.drain()
                acknowledgement = {
                    "jsonrpc": "2.0",
                    "method": "notifications/subscriptions/acknowledged",
                    "params": {
                        "_meta": {"io.modelcontextprotocol/subscriptionId": subscription_id},
                        "notifications": accepted,
                    },
                }
                data = json.dumps(acknowledgement, ensure_ascii=False, separators=(",", ":"))
                writer.write(f"event: message\ndata: {data}\n\n".encode("utf-8"))
                await writer.drain()
                while not writer.is_closing() and not self._shutdown_event.is_set():
                    try:
                        await asyncio.wait_for(self._shutdown_event.wait(), 1.0)
                    except TimeoutError:
                        writer.write(b": keep-alive\n\n")
                        await writer.drain()
                if self._shutdown_event.is_set() and not writer.is_closing():
                    response = {
                        "jsonrpc": "2.0", "id": rpc_id,
                        "result": {
                            "resultType": "complete",
                            "_meta": {
                                **server_meta,
                                "io.modelcontextprotocol/subscriptionId": subscription_id,
                            },
                        },
                    }
                    data = json.dumps(response, ensure_ascii=False, separators=(",", ":"))
                    writer.write(f"event: message\ndata: {data}\n\n".encode("utf-8"))
                    await writer.drain()
            except (ConnectionError, OSError, asyncio.CancelledError):
                pass
            finally:
                self._sse_writers.discard(writer)
                if current is not None:
                    self._subscription_tasks.discard(current)
            return
        elif method_name == "tools/call":
            tool_name = params["name"]
            if "__" in tool_name:
                provider, capability = tool_name.split("__", 1)
                capability = capability.replace("__", ".")
            else:
                provider = getattr(self.gateway, "default_provider", None)
                if not isinstance(provider, str) or not provider:
                    await self._response(writer, 400, {"jsonrpc": "2.0", "id": rpc_id,
                        "error": {"code": -32602, "message": "invalid tool name"}})
                    return
                capability = tool_name
            arguments = params.get("arguments", {})
            if not isinstance(arguments, dict):
                await self._response(writer, 400, {"jsonrpc": "2.0", "id": rpc_id,
                    "error": {"code": -32602, "message": "arguments must be an object"}})
                return
            tool_definition = next(
                (item for item in self.gateway.list_tools(token) if item.get("name") == tool_name),
                None,
            )
            if tool_definition is None:
                await self._response(writer, 404, {"jsonrpc": "2.0", "id": rpc_id,
                    "error": {"code": -32601, "message": "tool not found"}})
                return
            if tool_definition is not None:
                raw_for_headers = (
                    arguments.get("arguments")
                    if "request_id" in arguments and isinstance(arguments.get("arguments"), dict)
                    else arguments
                )
                try:
                    _validate_mcp_parameter_headers(
                        tool_definition.get("inputSchema", {}), raw_for_headers, headers
                    )
                except ValueError as exc:
                    await self._response(writer, 400, {"jsonrpc": "2.0", "id": rpc_id,
                        "error": {"code": -32020, "message": str(exc)[:300]}})
                    return
            if "request_id" in arguments and "arguments" in arguments:
                gateway_arguments = arguments
                request_id = gateway_arguments.get("request_id")
                if not isinstance(request_id, str) or not request_id:
                    await self._response(writer, 400, {"jsonrpc": "2.0", "id": rpc_id,
                        "error": {"code": -32602, "message": "invalid request_id"}})
                    return
            else:
                request_id = _mcp_request_id(
                    token, secrets.token_urlsafe(18), rpc_id, tool_name, arguments)
                gateway_arguments = {"request_id": request_id, "arguments": arguments}
            extension = meta.get("portable-cli-mcp", {})
            if not isinstance(extension, dict) or not isinstance(extension.get("stream", False), bool):
                await self._response(writer, 400, {"jsonrpc": "2.0", "id": rpc_id,
                    "error": {"code": -32602, "message": "invalid portable-cli-mcp metadata"}})
                return
            progress_token = meta.get("progressToken")
            log_level = meta.get("io.modelcontextprotocol/logLevel")
            valid_log_levels = {"debug", "info", "notice", "warning", "error", "critical", "alert", "emergency"}
            if log_level is not None and (
                not isinstance(log_level, str) or log_level not in valid_log_levels
            ):
                await self._response(writer, 400, {"jsonrpc": "2.0", "id": rpc_id,
                    "error": {"code": -32602, "message": "invalid logLevel"}})
                return
            if progress_token is not None and (
                isinstance(progress_token, bool) or not isinstance(progress_token, (str, int))
            ):
                await self._response(writer, 400, {"jsonrpc": "2.0", "id": rpc_id,
                    "error": {"code": -32602, "message": "invalid progressToken"}})
                return
            use_sse = progress_token is not None or extension.get("stream", False) or log_level is not None
            notifications: asyncio.Queue = asyncio.Queue(maxsize=64)

            async def publish(notification: dict[str, Any]) -> None:
                if notification.get("method") == "notifications/message" and log_level is None:
                    return
                await notifications.put(notification)

            task = asyncio.create_task(self.gateway.call_tool(
                token, provider, capability, gateway_arguments,
                progress_token=progress_token,
                stream=extension.get("stream", False),
                event_publisher=publish if use_sse else None,
                client_capabilities=client_capabilities,
            ))
            self._modern_tasks.add(task)
            task.add_done_callback(self._modern_tasks.discard)
            if use_sse:
                self._sse_writers.add(writer)
                writer.write((
                    "HTTP/1.1 200 OK\r\n"
                    "Content-Type: text/event-stream\r\n"
                    "Cache-Control: no-cache, no-store\r\n"
                    "X-Accel-Buffering: no\r\n"
                    "Connection: close\r\n"
                    "MCP-Protocol-Version: 2026-07-28\r\n\r\n"
                ).encode("ascii"))
                await writer.drain()
                try:
                    while not task.done() or not notifications.empty():
                        try:
                            event = await asyncio.wait_for(notifications.get(), 1.0)
                        except TimeoutError:
                            writer.write(b": keep-alive\n\n")
                            await writer.drain()
                            continue
                        data = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
                        writer.write(f"event: message\ndata: {data}\n\n".encode("utf-8"))
                        await writer.drain()
                    try:
                        payload = await task
                        response = {"jsonrpc": "2.0", "id": rpc_id,
                            "result": _mcp_tool_result(payload, server_meta, modern=True)}
                    except MissingRequiredClientCapability as exc:
                        response = {"jsonrpc": "2.0", "id": rpc_id,
                            "error": {"code": -32021, "message": str(exc),
                                      "data": {"requiredCapabilities": exc.required_capabilities}}}
                    except (ValueError, TypeError) as exc:
                        response = {"jsonrpc": "2.0", "id": rpc_id,
                            "error": {"code": -32602, "message": str(exc)[:300]}}
                    except GatewayAuthorizationError:
                        response = {"jsonrpc": "2.0", "id": rpc_id,
                            "error": {"code": -32601, "message": "tool not found"}}
                    except Exception:
                        response = {"jsonrpc": "2.0", "id": rpc_id,
                            "error": {"code": -32603, "message": "tool execution failed"}}
                    data = json.dumps(response, ensure_ascii=False, separators=(",", ":"))
                    writer.write(f"event: message\ndata: {data}\n\n".encode("utf-8"))
                    await writer.drain()
                except (ConnectionError, OSError, asyncio.CancelledError):
                    if not task.done():
                        try:
                            await self.gateway.cancel_tool(token, provider, capability, request_id)
                        except Exception:
                            pass
                        task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    raise
                finally:
                    self._sse_writers.discard(writer)
                return
            try:
                payload = await task
            except MissingRequiredClientCapability as exc:
                await self._response(writer, 400, {"jsonrpc": "2.0", "id": rpc_id,
                    "error": {"code": -32021, "message": str(exc),
                              "data": {"requiredCapabilities": exc.required_capabilities}}},
                    {"MCP-Protocol-Version": "2026-07-28"})
                return
            except (ValueError, TypeError) as exc:
                await self._response(writer, 400, {"jsonrpc": "2.0", "id": rpc_id,
                    "error": {"code": -32602, "message": str(exc)[:300]}},
                    {"MCP-Protocol-Version": "2026-07-28"})
                return
            except GatewayAuthorizationError:
                await self._response(writer, 403, {"jsonrpc": "2.0", "id": rpc_id,
                    "error": {"code": -32601, "message": "tool not found"}},
                    {"MCP-Protocol-Version": "2026-07-28"})
                return
            except Exception:
                await self._response(writer, 500, {"jsonrpc": "2.0", "id": rpc_id,
                    "error": {"code": -32603, "message": "tool execution failed"}},
                    {"MCP-Protocol-Version": "2026-07-28"})
                return
            result = _mcp_tool_result(payload, server_meta, modern=True)
        else:
            await self._response(writer, 404, {"jsonrpc": "2.0", "id": rpc_id,
                "error": {"code": -32601, "message": "method not found"}})
            return
        await self._response(writer, 200, {"jsonrpc": "2.0", "id": rpc_id, "result": result},
            {"MCP-Protocol-Version": "2026-07-28"})

    async def _handle(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        current_task = asyncio.current_task()
        if current_task is not None:
            self._connection_tasks.add(current_task)
        try:
            line = await asyncio.wait_for(reader.readline(), 5)
            if not line:
                return
            if not line.endswith(b"\r\n") or len(line) > 8192:
                await self._response(writer, 400, {"error": "invalid request line"})
                return
            try:
                parts = line[:-2].decode("ascii").split(" ")
            except UnicodeDecodeError:
                parts = []
            if (
                len(parts) != 3 or any(not part for part in parts)
                or parts[2] != "HTTP/1.1"
            ):
                await self._response(writer, 400, {"error": "invalid HTTP/1.1 request line"})
                return
            method, path, _ = parts
            headers: dict[str, str] = {}
            header_bytes = 0
            while True:
                line = await asyncio.wait_for(reader.readline(), 5)
                header_bytes += len(line)
                if header_bytes > 32768 or len(headers) >= 100 or len(line) > 8192:
                    await self._response(writer, 400, {"error": "HTTP headers exceed limits"})
                    return
                if line == b"\r\n":
                    break
                if not line.endswith(b"\r\n") or b":" not in line:
                    await self._response(writer, 400, {"error": "malformed HTTP header"})
                    return
                raw_key, raw_value = line[:-2].decode("latin-1").split(":", 1)
                if (
                    not raw_key or any(char not in _HTTP_TOKEN_CHARS for char in raw_key)
                    or raw_key.lower() in headers
                    or any(ord(char) < 0x20 and char != "\t" or ord(char) == 0x7f for char in raw_value)
                ):
                    await self._response(writer, 400, {"error": "invalid or duplicate HTTP header"})
                    return
                headers[raw_key.lower()] = raw_value.strip()

            via_public_host = self.oauth is not None and self.oauth.matches_host(headers.get("host", ""))
            if via_public_host and self.oauth.handles(path.partition("?")[0]):
                if await self._rate_limited(writer, headers):
                    return
                await self._handle_oauth(reader, writer, method, path, headers)
                return
            if path != "/mcp":
                await self._response(writer, 404, {"error": "not found"})
                return
            auth = headers.get("authorization", "")
            challenge = "Bearer" if self.oauth is None else self.oauth.challenge
            anonymous_loopback = False
            if not auth.startswith("Bearer "):
                peer = writer.get_extra_info("peername")
                peer_host = peer[0] if isinstance(peer, tuple) and peer else ""
                try:
                    peer_is_loopback = ipaddress.ip_address(peer_host).is_loopback
                except ValueError:
                    peer_is_loopback = False
                if not self.allow_anonymous_loopback or not peer_is_loopback:
                    if via_public_host and await self._rate_limited(writer, headers):
                        return
                    await self._response(
                        writer, 401, {"error": "bearer token required"},
                        {"WWW-Authenticate": challenge},
                    )
                    return
                token = "__anonymous_loopback__"
                anonymous_loopback = True
            else:
                token = auth[7:].strip()
            # Locally issued tokens are not meant for the public endpoint.
            accepts = self.oauth.authenticate if via_public_host else self.token_validator
            if not anonymous_loopback and not accepts(token):
                if via_public_host and await self._rate_limited(writer, headers):
                    return
                await self._response(
                    writer, 401, {"error": "invalid or expired bearer token"},
                    {"WWW-Authenticate": challenge},
                )
                return
            host_header = headers.get("host", "").lower()
            try:
                parsed_host = urlsplit("//" + host_header)
                host_name = parsed_host.hostname
                _host_port = parsed_host.port
                valid_host = (
                    bool(host_header)
                    and host_name in {"localhost", "127.0.0.1", "::1"}
                    and parsed_host.username is None
                    and parsed_host.password is None
                    and not parsed_host.path
                    and not parsed_host.query
                    and not parsed_host.fragment
                )
            except ValueError:
                valid_host = False
            if not valid_host and not via_public_host:
                await self._response(writer, 400, {"error": "invalid Host header"})
                return
            origin = headers.get("origin")
            if origin:
                try:
                    parsed_origin = urlsplit(origin)
                    _origin_port = parsed_origin.port
                    valid_origin = (
                        parsed_origin.scheme in ("http", "https")
                        and parsed_origin.hostname in ("localhost", "127.0.0.1", "::1")
                        and parsed_origin.username is None
                        and parsed_origin.password is None
                        and not parsed_origin.path
                        and not parsed_origin.query
                        and not parsed_origin.fragment
                    )
                except ValueError:
                    valid_origin = False
                if via_public_host:
                    valid_origin = origin in (self.oauth.issuer, "https://claude.ai")
                if not valid_origin:
                    await self._response(writer, 403, {"error": "Origin not allowed"})
                    return

            if headers.get("mcp-protocol-version") == "2026-07-28" and method != "POST":
                await self._response(writer, 405,
                    {"error": "2026-07-28 Streamable HTTP requires POST"},
                    {"Allow": "POST"})
                return

            token_digest = self._token_owner(token)
            self._restore_session(headers.get("mcp-session-id"), token_digest, headers.get("last-event-id", ""))
            if method == "GET":
                session = headers.get("mcp-session-id", "")
                if self._sessions.get(session) != token_digest:
                    await self._response(writer, 404, {"error": "valid MCP session required"})
                    return
                if not _accepts_media_type(headers.get("accept", ""), "text/event-stream"):
                    await self._response(writer, 406, {"error": "GET requires text/event-stream"})
                    return
                try:
                    last_event_id = int(headers.get("last-event-id", "0"))
                except ValueError:
                    await self._response(writer, 400, {"error": "invalid Last-Event-ID"})
                    return
                if last_event_id < 0:
                    await self._response(writer, 400, {"error": "invalid Last-Event-ID"})
                    return
                visible = self._events.get(session, ())
                if visible and last_event_id < visible[0][0] - 1:
                    await self._response(writer, 409, {"error": "event replay window expired"})
                    return
                if last_event_id > self._session_event_ids.get(session, 0):
                    await self._response(writer, 400, {"error": "Last-Event-ID is ahead of this session"})
                    return
                session_version = self._session_protocol_versions.get(session, "2025-03-26")
                if headers.get("mcp-protocol-version") not in (None, session_version):
                    await self._response(writer, 400, {"error": "MCP-Protocol-Version does not match session"})
                    return
                if session_version != "2025-03-26" and headers.get("mcp-protocol-version") != session_version:
                    await self._response(writer, 400, {"error": "MCP-Protocol-Version is required"})
                    return
                await self._sse_stream(writer, last_event_id, token, session, session_version)
                return

            if method == "DELETE":
                session = headers.get("mcp-session-id", "")
                if self._sessions.get(session) != token_digest:
                    await self._response(writer, 404)
                    return
                session_version = self._session_protocol_versions.get(session, "2025-03-26")
                if headers.get("mcp-protocol-version") not in (None, session_version):
                    await self._response(writer, 400, {"error": "MCP-Protocol-Version does not match session"})
                    return
                if session_version != "2025-03-26" and headers.get("mcp-protocol-version") != session_version:
                    await self._response(writer, 400, {"error": "MCP-Protocol-Version is required"})
                    return
                self._sessions.pop(session, None)
                self._session_protocol_versions.pop(session, None)
                self._session_log_levels.pop(session, None)
                self._events.pop(session, None)
                self._session_event_ids.pop(session, None)
                if self._session_store is not None:
                    self._session_store.remove(session)
                async with self._event_condition:
                    self._event_condition.notify_all()
                await self._response(writer, 200)
                return

            if method != "POST":
                await self._response(
                    writer, 405, {"error": "GET, POST or DELETE required"},
                    {"Allow": "GET, POST, DELETE"},
                )
                return
            if headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
                await self._response(writer, 400, {"error": "Content-Type must be application/json"})
                return
            accept = headers.get("accept", "application/json")
            if (
                not _accepts_media_type(accept, "application/json")
                or not _accepts_media_type(accept, "text/event-stream")
            ):
                await self._response(writer, 406, {"error": "Accept must include application/json and text/event-stream"})
                return

            try:
                body = await _read_http_body(reader, headers, self.max_body_bytes)
            except OverflowError:
                await self._response(writer, 413, {"error": "request too large"})
                return
            except (ValueError, asyncio.IncompleteReadError, TimeoutError):
                await self._response(writer, 400, {"error": "invalid or incomplete HTTP request body"})
                return
            modern_transport = headers.get("mcp-protocol-version") == "2026-07-28"
            try:
                message = _strict_json_loads(body)
            except (json.JSONDecodeError, ValueError, UnicodeDecodeError):
                if modern_transport:
                    await self._response(writer, 400, {"jsonrpc": "2.0", "id": None,
                        "error": {"code": -32700, "message": "Parse error"}})
                else:
                    await self._response(writer, 400, {"error": "invalid JSON"})
                return
            if isinstance(message, dict) and message.get("jsonrpc") == "2.0":
                if (
                    not isinstance(message.get("method"), str)
                    or not message.get("method")
                    or ("id" in message and (
                        message["id"] is None
                        or isinstance(message["id"], bool)
                        or not isinstance(message["id"], (str, int))
                    ))
                    or ("params" in message and not isinstance(message["params"], dict))
                ):
                    await self._response(writer, 400, {"jsonrpc": "2.0", "id": None,
                        "error": {"code": -32600, "message": "Invalid Request"}})
                    return
            if isinstance(message, dict) and message.get("jsonrpc") == "2.0" and "id" not in message and not headers.get("mcp-session-id"):
                await self._response(writer, 202)
                return
            if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                if modern_transport:
                    await self._response(writer, 400, {"jsonrpc": "2.0", "id": None,
                        "error": {"code": -32600, "message": "Invalid Request"}})
                else:
                    await self._response(writer, 400, {"error": "invalid JSON-RPC message"})
                return

            request_params = message.get("params")
            request_meta = request_params.get("_meta", {}) if isinstance(request_params, dict) else {}
            body_protocol_version = (
                request_meta.get("io.modelcontextprotocol/protocolVersion")
                if isinstance(request_meta, dict) else None
            )
            if (
                headers.get("mcp-protocol-version") == "2026-07-28"
                or (
                    isinstance(body_protocol_version, str)
                    and body_protocol_version.startswith("2026-")
                )
            ):
                if method != "POST":
                    await self._response(writer, 405, {"error": "2026-07-28 Streamable HTTP requires POST"}, {"Allow": "POST"})
                    return
                await self._handle_2026_request(writer, message, headers, token)
                return

            method_name = message.get("method")
            params = message.get("params") or {}
            if not isinstance(params, dict):
                await self._response(writer, 400, {"error": "JSON-RPC params must be an object"})
                return
            rpc_id = message.get("id")
            session = headers.get("mcp-session-id")
            requested_version = headers.get("mcp-protocol-version")
            supported_legacy_versions = {"2025-03-26", "2025-06-18", "2025-11-25"}
            if requested_version is not None and requested_version not in supported_legacy_versions:
                await self._response(writer, 400, {"jsonrpc": "2.0", "id": rpc_id,
                    "error": {"code": -32022, "message": "Unsupported protocol version",
                              "data": {"supported": ["2026-07-28", "2025-11-25", "2025-06-18", "2025-03-26"],
                                       "requested": requested_version}}})
                return
            if method_name == "initialize":
                negotiated_version = requested_version or "2025-03-26"
            else:
                negotiated_version = self._session_protocol_versions.get(session or "")
                if negotiated_version is None:
                    await self._response(writer, 404, {"error": "valid MCP session required"})
                    return
                if requested_version is not None and requested_version != negotiated_version:
                    await self._response(writer, 400, {"error": "MCP-Protocol-Version does not match session"})
                    return
                if negotiated_version != "2025-03-26" and requested_version is None:
                    await self._response(writer, 400, {"error": "MCP-Protocol-Version is required"})
                    return
            response_headers = {"MCP-Protocol-Version": negotiated_version}
            if method_name == "initialize":
                new_session = secrets.token_urlsafe(24)
                self._sessions[new_session] = token_digest
                self._session_protocol_versions[new_session] = negotiated_version
                self._session_log_levels[new_session] = ""
                if self._session_store is not None:
                    self._session_store.add(new_session, token_digest, negotiated_version)
                result = {
                    "protocolVersion": negotiated_version,
                    "capabilities": {"tools": {"listChanged": False}, "logging": {}},
                    "serverInfo": {"name": "portable-cli-mcp-connecter", "version": "0.1.0"},
                }
                response_headers["Mcp-Session-Id"] = new_session
            elif self._sessions.get(session) != token_digest:
                await self._response(writer, 404, {"error": "valid MCP session required"})
                return
            elif method_name == "notifications/initialized":
                await self._response(writer, 202)
                return
            elif method_name == "logging/setLevel":
                level = params.get("level")
                valid_levels = {"debug", "info", "notice", "warning", "error", "critical", "alert", "emergency"}
                if not isinstance(level, str) or level not in valid_levels:
                    await self._response(writer, 400, {"jsonrpc": "2.0", "id": rpc_id,
                        "error": {"code": -32602, "message": "invalid logging level"}})
                    return
                self._session_log_levels[session or ""] = level
                result = {}
            elif method_name == "notifications/cancelled":
                target_id = params.get("requestId")
                if isinstance(target_id, bool) or not isinstance(target_id, (str, int)):
                    raise ValueError("notifications/cancelled requires a string or integer requestId")
                active_key = (session or "", json.dumps(target_id, separators=(",", ":")))
                active = self._active_calls.get(active_key)
                if active is not None:
                    task = active["task"]
                    outcome = None
                    try:
                        outcome = await self.gateway.cancel_tool(
                            token,
                            active["provider"],
                            active["capability"],
                            active["request_id"],
                        )
                    except Exception:
                        # The provider's cancellation outcome is uncertain. The
                        # running task is still stopped locally and its bridge
                        # records UNKNOWN unless a terminal state already won.
                        pass
                    finally:
                        if not task.done():
                            task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
                    if outcome is not None:
                        try:
                            await self.publish_event({
                                "jsonrpc": "2.0",
                                "method": "notifications/message",
                                "params": {
                                    "level": "warning" if outcome["state"] == "unknown" else "info",
                                    "logger": "portable-cli-mcp",
                                    "data": {
                                        "event_type": "run.cancellation",
                                        "request_id": active["request_id"],
                                        "state": outcome["state"],
                                        "error_code": outcome.get("error_code"),
                                    },
                                },
                            }, token=token, session_id=session or "")
                        except Exception:
                            pass
                await self._response(writer, 202)
                return
            elif method_name == "ping":
                result = {}
            elif method_name == "tools/list":
                result = {"tools": self.gateway.list_tools(token)}
            elif method_name == "tools/call":
                name = params.get("name", "")
                if not isinstance(name, str) or not name:
                    raise ValueError("invalid tool name")
                if "__" in name:
                    provider, capability = name.split("__", 1)
                    capability = capability.replace("__", ".")
                else:
                    provider = getattr(self.gateway, "default_provider", None)
                    if not isinstance(provider, str) or not provider:
                        raise ValueError("invalid tool name")
                    capability = name
                meta = params.get("_meta") or {}
                if not isinstance(meta, dict):
                    raise ValueError("tools/call _meta must be an object")
                progress_token = meta.get("progressToken")
                extension = meta.get("portable-cli-mcp") or {}
                if not isinstance(extension, dict):
                    raise ValueError("_meta.portable-cli-mcp must be an object")
                stream_requested = extension.get("stream", False)
                legacy_log_level = self._session_log_levels.get(session or "", "")
                legacy_notifications: list[dict[str, Any]] = []
                if not isinstance(stream_requested, bool):
                    raise ValueError("_meta.portable-cli-mcp.stream must be a boolean")
                async def publish_to_session(notification: dict[str, Any]) -> None:
                    if not _log_level_allows(legacy_log_level or None, notification):
                        return
                    await self.publish_event(
                        notification, token=token, session_id=session or ""
                    )
                    # Streamable HTTP clients may consume progress on the POST
                    # response itself rather than opening a separate GET SSE stream.
                    legacy_notifications.append(dict(notification))
                if isinstance(rpc_id, bool) or not isinstance(rpc_id, (str, int)):
                    raise ValueError("tools/call requires a string or integer JSON-RPC id")
                tool_arguments = params.get("arguments") or {}
                if not isinstance(tool_arguments, dict):
                    raise ValueError("tools/call arguments must be an object")
                if "request_id" in tool_arguments and "arguments" in tool_arguments:
                    gateway_arguments = tool_arguments
                    internal_request_id = gateway_arguments.get("request_id")
                    if not isinstance(internal_request_id, str) or not internal_request_id:
                        raise ValueError("invalid request_id")
                else:
                    internal_request_id = _mcp_request_id(
                        token, session or "", rpc_id, name, tool_arguments)
                    gateway_arguments = {"request_id": internal_request_id, "arguments": tool_arguments}
                active_key = (session or "", json.dumps(rpc_id, separators=(",", ":")))
                if active_key in self._active_calls:
                    raise ValueError("JSON-RPC request id is already active in this session")
                task = asyncio.create_task(self.gateway.call_tool(
                    token, provider, capability, gateway_arguments,
                    progress_token=progress_token,
                    stream=stream_requested,
                    event_publisher=publish_to_session if (progress_token is not None or stream_requested or legacy_log_level) else None,
                ))
                active_call = {
                    "task": task,
                    "provider": provider,
                    "capability": capability,
                    "request_id": internal_request_id,
                }
                self._active_calls[active_key] = active_call
                # Let the call create its durable run before a concurrent
                # notifications/cancelled request can look it up.
                await asyncio.sleep(0)
                try:
                    payload = await task
                except asyncio.CancelledError:
                    current = asyncio.current_task()
                    if current is not None and current.cancelling():
                        raise
                    run = self.gateway.bridge.store.get_run_by_request_id(internal_request_id)
                    payload = {
                        "run": run,
                        "duplicate": False,
                        "result": {"cancelled": run["state"] == "cancelled"},
                    }
                finally:
                    if self._active_calls.get(active_key) is active_call:
                        self._active_calls.pop(active_key, None)
                result = _mcp_tool_result(payload)
            else:
                await self._response(
                    writer, 400,
                    {"jsonrpc": "2.0", "id": rpc_id,
                     "error": {"code": -32601, "message": "method not found"}},
                )
                return

            if rpc_id is None:
                await self._response(writer, 202)
                return
            response_message = {"jsonrpc": "2.0", "id": rpc_id, "result": result}
            if (
                method_name == "tools/call"
                and progress_token is not None
                and _accepts_media_type(accept, "text/event-stream")
            ):
                await self._sse_messages_response(
                    writer, [*legacy_notifications, response_message], response_headers
                )
            elif "text/event-stream" in accept and "application/json" not in accept:
                await self._sse_response(writer, response_message, response_headers)
            else:
                await self._response(writer, 200, response_message, response_headers)

        except GatewayAuthorizationError:
            await self._response(writer, 403, {"error": "insufficient scope"})
        except (ValueError, TypeError, json.JSONDecodeError, asyncio.IncompleteReadError) as exc:
            await self._response(writer, 400, {"error": str(exc)[:300]})
        except (asyncio.TimeoutError, ConnectionError, OSError):
            try:
                await self._response(writer, 400, {"error": "request timed out or connection closed"})
            except (ConnectionError, OSError):
                pass
        except Exception:
            try:
                await self._response(writer, 500, {"error": "internal server error"})
            except (ConnectionError, OSError):
                pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass
            finally:
                # Keep the handler visible to close() until its transport is
                # fully closed; otherwise loop teardown can inherit a task
                # that the server no longer tracks.
                if current_task is not None:
                    self._connection_tasks.discard(current_task)
