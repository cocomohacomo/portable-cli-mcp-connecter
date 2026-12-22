import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from portable_cli_mcp.http_transport import MCPStreamableHTTPServer, _log_level_allows


class FakeGateway:
    def __init__(self):
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.cancelled = False
        self.shutdown_cancelled = asyncio.Event()

        class FakeStore:
            def get_run_by_request_id(inner_self, request_id):
                return {"run_id": request_id, "state": "cancelled", "error_code": None}

        class FakeBridge:
            store = FakeStore()

        self.bridge = FakeBridge()

    def list_tools(self, _token):
        return [{
            "name": "demo__session__send",
            "description": "Fake tool for HTTP transport tests.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "prompt": {"type": "string"},
                    "region": {"type": "string", "x-mcp-header": "Region"},
                },
                "required": ["prompt"],
            },
        }]

    async def call_tool(self, _token, _provider, _capability, arguments, **kwargs):
        if arguments.get("request_id") == "cancel-http":
            self.started.set()
            await self.release.wait()
        if arguments.get("request_id") == "close-block":
            self.started.set()
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                self.shutdown_cancelled.set()
                raise
            return {"ok": True}
        publisher = kwargs.get("event_publisher")
        if publisher is not None:
            await publisher({
                "jsonrpc": "2.0",
                "method": "notifications/progress",
                "params": {"progressToken": kwargs.get("progress_token"), "progress": 1},
            })
        return {"ok": True}

    async def cancel_tool(self, _token, _provider, _capability, _request_id):
        self.cancelled = True
        self.release.set()
        return {"run_id": "cancel-http", "state": "cancelled", "error_code": None}


class MCPHTTPTransportTests(unittest.IsolatedAsyncioTestCase):
    def test_log_level_filters_message_notifications_only(self):
        message = {
            "jsonrpc": "2.0",
            "method": "notifications/message",
            "params": {"level": "info", "data": "test"},
        }
        self.assertFalse(_log_level_allows(None, message))
        self.assertFalse(_log_level_allows("warning", message))
        self.assertTrue(_log_level_allows("info", message))
        self.assertTrue(_log_level_allows("debug", message))
        progress = {"jsonrpc": "2.0", "method": "notifications/progress", "params": {}}
        self.assertTrue(_log_level_allows(None, progress))

    async def asyncSetUp(self):
        self.server = MCPStreamableHTTPServer(
            FakeGateway(), port=0, token_validator=lambda token: token == "test-token"
        )
        await self.server.start()
        self.port = self.server.sockets[0].getsockname()[1]

    async def asyncTearDown(self):
        await self.server.close()

    async def request(self, method, body=None, *, session=None, accept="application/json, text/event-stream",
                      last_event_id=None):
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        raw = b"" if body is None else json.dumps(body).encode("utf-8")
        headers = [
            f"{method} /mcp HTTP/1.1",
            f"Host: 127.0.0.1:{self.port}",
            "Authorization: Bearer test-token",
            f"Accept: {accept}",
            "Connection: close" if method != "GET" else "Connection: keep-alive",
        ]
        if body is not None:
            headers.extend(["Content-Type: application/json", f"Content-Length: {len(raw)}"])
        if session:
            headers.append(f"Mcp-Session-Id: {session}")
            headers.append("MCP-Protocol-Version: 2025-03-26")
        if last_event_id is not None:
            headers.append(f"Last-Event-ID: {last_event_id}")
        writer.write(("\r\n".join(headers) + "\r\n\r\n").encode("ascii") + raw)
        await writer.drain()
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3)
        parsed = {}
        for line in head.decode("latin-1").split("\r\n")[1:]:
            if ":" in line:
                key, value = line.split(":", 1)
                parsed[key.lower()] = value.strip()
        status = int(head.split(b" ", 2)[1])
        return reader, writer, status, parsed

    async def initialize(self):
        reader, writer, status, headers = await self.request(
            "POST", {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
        )
        self.assertEqual(status, 200)
        length = int(headers["content-length"])
        await reader.readexactly(length)
        writer.close()
        await writer.wait_closed()
        return headers["mcp-session-id"]


    async def restart(self, session_db):
        await self.server.close()
        self.server = MCPStreamableHTTPServer(
            FakeGateway(), port=0, token_validator=lambda token: token in ("test-token", "other-token"),
            session_db=session_db)
        await self.server.start()
        self.port = self.server.sockets[0].getsockname()[1]

    async def test_a_session_survives_a_restart_only_for_its_owner(self):
        async def status(method, body=None, **options):
            _, writer, code, _ = await self.request(method, body, **options)
            writer.close()
            return code

        ping = {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "security.sqlite3"
            await self.restart(database)
            session = await self.initialize()
            self.assertNotIn(session.encode(), database.read_bytes())
            await self.restart(database)
            self.assertIsNone(self.server._session_store.restore(session, self.server._token_owner("other-token")))
            self.assertEqual(await status("POST", ping, session=session), 200)
            self.assertEqual(await status("POST", ping, session="unknown"), 404)
            await self.restart(database)
            self.assertEqual(await status("GET", session=session, last_event_id=7), 200)
            self.assertEqual(await status("DELETE", session=session), 200)
            await self.restart(database)
            self.assertEqual(await status("POST", ping, session=session), 404)
            await self.server.close()

    async def test_2026_server_discover_requires_protocol_and_method_headers(self):
        body = {
            "jsonrpc": "2.0", "id": "modern-ping", "method": "server/discover",
            "params": {"_meta": {
                "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                "io.modelcontextprotocol/clientInfo": {"name": "test-client", "version": "1.0"},
                "io.modelcontextprotocol/clientCapabilities": {},
            }},
        }
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        raw = json.dumps(body).encode()
        writer.write((
            f"POST /mcp HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n"
            "Authorization: Bearer test-token\r\nContent-Type: application/json\r\n"
            "Accept: application/json, text/event-stream\r\n"
            "MCP-Protocol-Version: 2026-07-28\r\nMcp-Method: server/discover\r\n"
            f"Content-Length: {len(raw)}\r\nConnection: close\r\n\r\n"
        ).encode() + raw)
        await writer.drain()
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3)
        headers = {}
        for line in head.decode("latin-1").split("\r\n")[1:]:
            if ":" in line:
                key, value = line.split(":", 1)
                headers[key.lower()] = value.strip()
        self.assertEqual(int(head.split(b" ", 2)[1]), 200)
        response = json.loads(await reader.readexactly(int(headers["content-length"])))
        self.assertEqual(response["result"]["resultType"], "complete")
        self.assertIn("tools", response["result"]["capabilities"])
        writer.close()
        await writer.wait_closed()



    async def test_2026_accepts_bounded_chunked_request_body(self):
        body = {
            "jsonrpc": "2.0", "id": "chunked-discover", "method": "server/discover",
            "params": {"_meta": {
                "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                "io.modelcontextprotocol/clientInfo": {"name": "test-client", "version": "1.0"},
                "io.modelcontextprotocol/clientCapabilities": {},
            }},
        }
        raw = json.dumps(body).encode()
        split = len(raw) // 2
        chunks = (
            f"{split:X}\r\n".encode() + raw[:split] + b"\r\n"
            + f"{len(raw)-split:X}\r\n".encode() + raw[split:] + b"\r\n0\r\n\r\n"
        )
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        writer.write((
            f"POST /mcp HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n"
            "Authorization: Bearer test-token\r\nContent-Type: application/json\r\n"
            "Accept: application/json, text/event-stream\r\n"
            "MCP-Protocol-Version: 2026-07-28\r\nMcp-Method: server/discover\r\n"
            "Transfer-Encoding: chunked\r\nConnection: close\r\n\r\n"
        ).encode() + chunks)
        await writer.drain()
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3)
        headers = {}
        for line in head.decode("latin-1").split("\r\n")[1:]:
            if ":" in line:
                key, value = line.split(":", 1)
                headers[key.lower()] = value.strip()
        response = json.loads(await reader.readexactly(int(headers["content-length"])))
        self.assertEqual(int(head.split(b" ", 2)[1]), 200)
        self.assertEqual(response["id"], "chunked-discover")
        writer.close()
        await writer.wait_closed()

    async def test_2026_body_version_without_required_header_is_header_mismatch(self):
        body = {
            "jsonrpc": "2.0", "id": "modern-missing-header", "method": "server/discover",
            "params": {"_meta": {
                "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                "io.modelcontextprotocol/clientInfo": {"name": "test-client", "version": "1.0"},
                "io.modelcontextprotocol/clientCapabilities": {},
            }},
        }
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        raw = json.dumps(body).encode()
        writer.write((
            f"POST /mcp HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n"
            "Authorization: Bearer test-token\r\nContent-Type: application/json\r\n"
            "Accept: application/json, text/event-stream\r\n"
            "Mcp-Method: server/discover\r\n"
            f"Content-Length: {len(raw)}\r\nConnection: close\r\n\r\n"
        ).encode() + raw)
        await writer.drain()
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3)
        headers = {}
        for line in head.decode("latin-1").split("\r\n")[1:]:
            if ":" in line:
                key, value = line.split(":", 1)
                headers[key.lower()] = value.strip()
        response = json.loads(await reader.readexactly(int(headers["content-length"])))
        self.assertEqual(int(head.split(b" ", 2)[1]), 400)
        self.assertEqual(response["error"]["code"], -32020)
        writer.close()
        await writer.wait_closed()



    async def test_2026_custom_parameter_header_requires_matching_body_value(self):
        body = {
            "jsonrpc": "2.0", "id": "param-header", "method": "tools/call",
            "params": {
                "name": "demo__session__send",
                "arguments": {"prompt": "hello", "region": "東京"},
                "_meta": {
                    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                    "io.modelcontextprotocol/clientInfo": {"name": "test-client", "version": "1.0"},
                    "io.modelcontextprotocol/clientCapabilities": {},
                },
            },
        }
        async def send(header_value):
            reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
            raw = json.dumps(body, ensure_ascii=False).encode()
            header = "" if header_value is None else f"Mcp-Param-Region: {header_value}\r\n"
            writer.write((
                f"POST /mcp HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n"
                "Authorization: Bearer test-token\r\nContent-Type: application/json\r\n"
                "Accept: application/json, text/event-stream\r\n"
                "MCP-Protocol-Version: 2026-07-28\r\nMcp-Method: tools/call\r\n"
                "Mcp-Name: demo__session__send\r\n"
                + header
                + f"Content-Length: {len(raw)}\r\nConnection: close\r\n\r\n"
            ).encode() + raw)
            await writer.drain()
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3)
            headers = {}
            for line in head.decode("latin-1").split("\r\n")[1:]:
                if ":" in line:
                    key, value = line.split(":", 1)
                    headers[key.lower()] = value.strip()
            payload = await reader.readexactly(int(headers["content-length"]))
            writer.close()
            await writer.wait_closed()
            return int(head.split(b" ", 2)[1]), json.loads(payload)

        missing_status, missing = await send(None)
        self.assertEqual(missing_status, 400)
        self.assertEqual(missing["error"]["code"], -32020)
        mismatch_status, mismatch = await send("us-west1")
        self.assertEqual(mismatch_status, 400)
        self.assertEqual(mismatch["error"]["code"], -32020)
        encoded_status, encoded = await send("=?base64?5p2x5Lqs?=")
        self.assertEqual(encoded_status, 200)
        self.assertIn("result", encoded)

    async def test_2026_subscriptions_listen_acknowledges_supported_subset(self):
        body = {
            "jsonrpc": "2.0", "id": "listen-1", "method": "subscriptions/listen",
            "params": {
                "notifications": {"toolsListChanged": True, "resourcesListChanged": True},
                "_meta": {
                    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                    "io.modelcontextprotocol/clientInfo": {"name": "test-client", "version": "1.0"},
                    "io.modelcontextprotocol/clientCapabilities": {},
                },
            },
        }
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        raw = json.dumps(body).encode()
        writer.write((
            f"POST /mcp HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n"
            "Authorization: Bearer test-token\r\nContent-Type: application/json\r\n"
            "Accept: application/json, text/event-stream\r\n"
            "MCP-Protocol-Version: 2026-07-28\r\nMcp-Method: subscriptions/listen\r\n"
            f"Content-Length: {len(raw)}\r\nConnection: keep-alive\r\n\r\n"
        ).encode() + raw)
        await writer.drain()
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3)
        self.assertIn(b"text/event-stream", head)
        frame = await asyncio.wait_for(reader.readuntil(b"\n\n"), 3)
        data = next(line[6:] for line in frame.decode().split("\n") if line.startswith("data: "))
        acknowledgement = json.loads(data)
        self.assertEqual(acknowledgement["method"], "notifications/subscriptions/acknowledged")
        subscription_id = acknowledgement["params"]["_meta"]["io.modelcontextprotocol/subscriptionId"]
        self.assertIsInstance(subscription_id, str)
        self.assertGreaterEqual(len(subscription_id), 16)
        self.assertEqual(acknowledgement["params"]["notifications"], {})
        writer.close()
        await writer.wait_closed()

    async def test_2026_unsupported_version_uses_reserved_error_code(self):
        body = {
            "jsonrpc": "2.0", "id": 31, "method": "server/discover",
            "params": {"_meta": {
                "io.modelcontextprotocol/protocolVersion": "2026-08-01",
                "io.modelcontextprotocol/clientInfo": {"name": "test-client", "version": "1.0"},
                "io.modelcontextprotocol/clientCapabilities": {},
            }},
        }
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        raw = json.dumps(body).encode()
        writer.write((
            f"POST /mcp HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n"
            "Authorization: Bearer test-token\r\nContent-Type: application/json\r\n"
            "Accept: application/json, text/event-stream\r\n"
            "MCP-Protocol-Version: 2026-08-01\r\nMcp-Method: server/discover\r\n"
            f"Content-Length: {len(raw)}\r\nConnection: close\r\n\r\n"
        ).encode() + raw)
        await writer.drain()
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3)
        headers = {}
        for line in head.decode("latin-1").split("\r\n")[1:]:
            if ":" in line:
                key, value = line.split(":", 1)
                headers[key.lower()] = value.strip()
        response = json.loads(await reader.readexactly(int(headers["content-length"])))
        self.assertEqual(int(head.split(b" ", 2)[1]), 400)
        self.assertEqual(response["error"]["code"], -32022)
        self.assertEqual(response["error"]["data"]["requested"], "2026-08-01")
        writer.close()
        await writer.wait_closed()

    async def test_2026_rejects_get_transport(self):
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        writer.write((
            f"GET /mcp HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n"
            "Authorization: Bearer test-token\r\n"
            "MCP-Protocol-Version: 2026-07-28\r\n"
            "Accept: application/json, text/event-stream\r\n\r\n"
        ).encode())
        await writer.drain()
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3)
        self.assertEqual(int(head.split(b" ", 2)[1]), 405)
        writer.close()
        await writer.wait_closed()


    async def test_2026_request_scoped_sse_emits_progress_then_final_response(self):
        body = {
            "jsonrpc": "2.0", "id": "modern-stream", "method": "tools/call",
            "params": {
                "name": "demo__session__send",
                "arguments": {"prompt": "hello from modern MCP"},
                "_meta": {
                    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                    "io.modelcontextprotocol/clientInfo": {"name": "test-client", "version": "1.0"},
                "io.modelcontextprotocol/clientCapabilities": {},
                    "progressToken": "modern-progress",
                },
            },
        }
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        raw = json.dumps(body).encode()
        writer.write((
            f"POST /mcp HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n"
            "Authorization: Bearer test-token\r\nContent-Type: application/json\r\n"
            "Accept: application/json, text/event-stream\r\n"
            "MCP-Protocol-Version: 2026-07-28\r\nMcp-Method: tools/call\r\n"
            "Mcp-Name: =?base64?ZGVtb19fc2Vzc2lvbl9fc2VuZA==?=\r\n"
            f"Content-Length: {len(raw)}\r\nConnection: close\r\n\r\n"
        ).encode() + raw)
        await writer.drain()
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3)
        self.assertIn(b"text/event-stream", head)
        frames = []
        for _ in range(2):
            frames.append(await asyncio.wait_for(reader.readuntil(b"\n\n"), 3))
        self.assertIn(b"notifications/progress", frames[0])
        self.assertIn(b'"id":"modern-stream"', frames[1])
        writer.close()
        await writer.wait_closed()


    async def test_legacy_protocol_version_is_bound_to_session(self):
        init_body = {"jsonrpc": "2.0", "id": 11, "method": "initialize", "params": {}}
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        raw = json.dumps(init_body).encode()
        writer.write((
            f"POST /mcp HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n"
            "Authorization: Bearer test-token\r\nContent-Type: application/json\r\n"
            "Accept: application/json, text/event-stream\r\n"
            "MCP-Protocol-Version: 2025-11-25\r\n"
            f"Content-Length: {len(raw)}\r\nConnection: close\r\n\r\n"
        ).encode() + raw)
        await writer.drain()
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3)
        headers = {}
        for line in head.decode("latin-1").split("\r\n")[1:]:
            if ":" in line:
                key, value = line.split(":", 1)
                headers[key.lower()] = value.strip()
        response = json.loads(await reader.readexactly(int(headers["content-length"])))
        self.assertEqual(response["result"]["protocolVersion"], "2025-11-25")
        session = headers["mcp-session-id"]
        writer.close()
        await writer.wait_closed()

        body = {"jsonrpc": "2.0", "id": 12, "method": "tools/list", "params": {}}
        raw = json.dumps(body).encode()
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        writer.write((
            f"POST /mcp HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n"
            "Authorization: Bearer test-token\r\nContent-Type: application/json\r\n"
            "Accept: application/json, text/event-stream\r\n"
            "MCP-Protocol-Version: 2025-11-25\r\n"
            f"Mcp-Session-Id: {session}\r\n"
            f"Content-Length: {len(raw)}\r\nConnection: close\r\n\r\n"
        ).encode() + raw)
        await writer.drain()
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3)
        headers = {}
        for line in head.decode("latin-1").split("\r\n")[1:]:
            if ":" in line:
                key, value = line.split(":", 1)
                headers[key.lower()] = value.strip()
        self.assertEqual(int(head.split(b" ", 2)[1]), 200)
        response = json.loads(await reader.readexactly(int(headers["content-length"])))
        self.assertEqual(response["id"], 12)
        writer.close()
        await writer.wait_closed()



    async def test_server_shutdown_cancels_active_modern_provider_call(self):
        body = {
            "jsonrpc": "2.0", "id": "shutdown-call", "method": "tools/call",
            "params": {
                "name": "demo__session__send",
                "arguments": {"request_id": "close-block", "arguments": {}},
                "_meta": {
                    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                    "io.modelcontextprotocol/clientInfo": {"name": "test-client", "version": "1.0"},
                    "io.modelcontextprotocol/clientCapabilities": {},
                    "progressToken": "shutdown-progress",
                },
            },
        }
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        raw = json.dumps(body).encode()
        writer.write((
            f"POST /mcp HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n"
            "Authorization: Bearer test-token\r\nContent-Type: application/json\r\n"
            "Accept: application/json, text/event-stream\r\n"
            "MCP-Protocol-Version: 2026-07-28\r\nMcp-Method: tools/call\r\n"
            "Mcp-Name: demo__session__send\r\n"
            f"Content-Length: {len(raw)}\r\nConnection: keep-alive\r\n\r\n"
        ).encode() + raw)
        await writer.drain()
        await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3)
        await asyncio.wait_for(self.server.gateway.started.wait(), 3)
        await self.server.close()
        self.assertTrue(self.server.gateway.shutdown_cancelled.is_set())
        writer.close()
        await writer.wait_closed()

    async def test_2026_sse_disconnect_requests_provider_cancellation(self):
        body = {
            "jsonrpc": "2.0", "id": "modern-cancel", "method": "tools/call",
            "params": {
                "name": "demo__session__send",
                "arguments": {"request_id": "cancel-http", "arguments": {}},
                "_meta": {
                    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                    "io.modelcontextprotocol/clientInfo": {"name": "test-client", "version": "1.0"},
                "io.modelcontextprotocol/clientCapabilities": {},
                    "progressToken": "modern-cancel-progress",
                },
            },
        }
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        raw = json.dumps(body).encode()
        writer.write((
            f"POST /mcp HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n"
            "Authorization: Bearer test-token\r\nContent-Type: application/json\r\n"
            "Accept: application/json, text/event-stream\r\n"
            "MCP-Protocol-Version: 2026-07-28\r\nMcp-Method: tools/call\r\n"
            "Mcp-Name: demo__session__send\r\n"
            f"Content-Length: {len(raw)}\r\nConnection: keep-alive\r\n\r\n"
        ).encode() + raw)
        await writer.drain()
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3)
        self.assertIn(b"text/event-stream", head)
        await asyncio.wait_for(self.server.gateway.started.wait(), 3)
        writer.close()
        await writer.wait_closed()
        for _ in range(30):
            if self.server.gateway.cancelled:
                break
            await asyncio.sleep(0.1)
        self.assertTrue(self.server.gateway.cancelled, "disconnect did not request provider cancellation")


    async def test_anonymous_loopback_requires_explicit_opt_in(self):
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        writer.write((
            f"GET /mcp HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n"
            "Accept: text/event-stream\r\nConnection: close\r\n\r\n"
        ).encode())
        await writer.drain()
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3)
        self.assertEqual(int(head.split(b" ", 2)[1]), 401)
        writer.close()
        await writer.wait_closed()

        anonymous_server = MCPStreamableHTTPServer(
            FakeGateway(), port=0, token_validator=lambda _token: False,
            allow_anonymous_loopback=True,
        )
        await anonymous_server.start()
        try:
            port = anonymous_server.sockets[0].getsockname()[1]
            body = {
                "jsonrpc": "2.0", "id": 21, "method": "server/discover",
                "params": {"_meta": {
                    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
                    "io.modelcontextprotocol/clientInfo": {"name": "test-client", "version": "1.0"},
                "io.modelcontextprotocol/clientCapabilities": {},
                }},
            }
            raw = json.dumps(body).encode()
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write((
                f"POST /mcp HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                "Content-Type: application/json\r\nAccept: application/json, text/event-stream\r\n"
                "MCP-Protocol-Version: 2026-07-28\r\nMcp-Method: server/discover\r\n"
                f"Content-Length: {len(raw)}\r\nConnection: close\r\n\r\n"
            ).encode() + raw)
            await writer.drain()
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3)
            self.assertEqual(int(head.split(b" ", 2)[1]), 200)
            writer.close()
            await writer.wait_closed()
        finally:
            await anonymous_server.close()

    async def test_get_sse_replays_events_after_last_event_id(self):
        session = await self.initialize()
        event_id = await self.server.publish_event({
            "jsonrpc": "2.0", "method": "notifications/message",
            "params": {"level": "info", "data": "worker-ready"},
        }, token="test-token", session_id=session)
        reader, writer, status, headers = await self.request(
            "GET", session=session, accept="text/event-stream", last_event_id=0
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers["content-type"], "text/event-stream")
        frame = await asyncio.wait_for(reader.readuntil(b"\n\n"), 3)
        self.assertIn(f"id: {event_id}".encode(), frame)
        self.assertIn(b"event: message", frame)
        self.assertIn(b"worker-ready", frame)
        writer.close()
        await writer.wait_closed()

    async def test_post_requires_both_accept_types_and_returns_json_for_simple_request(self):
        session = await self.initialize()
        reader, writer, status, headers = await self.request(
            "POST",
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            session=session,
            accept="application/json, text/event-stream",
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers["content-type"], "application/json")
        response = json.loads(await reader.readexactly(int(headers["content-length"])))
        self.assertEqual(response["id"], 2)
        writer.close()
        await writer.wait_closed()


    async def test_sse_replay_isolated_per_mcp_session(self):
        first = await self.initialize()
        second = await self.initialize()
        first_id = await self.server.publish_event(
            {"jsonrpc": "2.0", "method": "notifications/message", "params": {"data": "first"}},
            token="test-token", session_id=first,
        )
        second_id = await self.server.publish_event(
            {"jsonrpc": "2.0", "method": "notifications/message", "params": {"data": "second"}},
            token="test-token", session_id=second,
        )
        self.assertEqual(first_id, 1)
        self.assertEqual(second_id, 1)
        self.assertEqual(len(self.server._events[first]), 1)
        self.assertEqual(len(self.server._events[second]), 1)
        with self.assertRaises(ValueError):
            await self.server.publish_event(
                {"jsonrpc": "2.0", "method": "notifications/message"},
                token="test-token", session_id="not-a-session",
            )



    async def test_session_delete_terminates_open_sse_stream(self):
        session = await self.initialize()
        stream_reader, stream_writer, status, _ = await self.request(
            "GET", session=session, accept="text/event-stream", last_event_id=0
        )
        self.assertEqual(status, 200)
        _, delete_writer, delete_status, _ = await self.request(
            "DELETE", session=session
        )
        self.assertEqual(delete_status, 200)
        delete_writer.close()
        await delete_writer.wait_closed()
        remaining = await asyncio.wait_for(stream_reader.read(), 3)
        self.assertEqual(remaining, b"")
        stream_writer.close()
        await stream_writer.wait_closed()

    async def test_tools_call_progress_is_forwarded_to_session_sse(self):
        session = await self.initialize()
        stream_reader, stream_writer, status, headers = await self.request(
            "GET", session=session, accept="text/event-stream", last_event_id=0
        )
        self.assertEqual(status, 200)
        request_body = {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "demo__session__send",
                "arguments": {"request_id": "http-stream", "arguments": {}},
                "_meta": {
                    "progressToken": "progress-http",
                    "portable-cli-mcp": {"stream": True},
                },
            },
        }
        response_reader, response_writer, post_status, post_headers = await self.request(
            "POST", request_body, session=session
        )
        self.assertEqual(post_status, 200)
        self.assertIn("text/event-stream", post_headers.get("content-type", ""))
        post_stream = await asyncio.wait_for(response_reader.read(), 3)
        response_writer.close()
        await response_writer.wait_closed()
        self.assertIn(b"notifications/progress", post_stream)
        self.assertIn(b"progress-http", post_stream)
        self.assertIn(b'"id":3', post_stream)
        frame = await asyncio.wait_for(stream_reader.readuntil(b"\n\n"), 3)
        self.assertIn(b"notifications/progress", frame)
        self.assertIn(b"progress-http", frame)
        stream_writer.close()
        await stream_writer.wait_closed()


    async def test_notifications_cancelled_stops_active_tool_call(self):
        session = await self.initialize()
        body = {
            "jsonrpc": "2.0",
            "id": "tool-call-1",
            "method": "tools/call",
            "params": {
                "name": "demo__session__send",
                "arguments": {"request_id": "cancel-http", "arguments": {}},
            },
        }
        raw = json.dumps(body).encode("utf-8")
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        writer.write((
            f"POST /mcp HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n"
            "Authorization: Bearer test-token\r\nContent-Type: application/json\r\n"
            f"Mcp-Session-Id: {session}\r\nMCP-Protocol-Version: 2025-03-26\r\n"
            "Accept: application/json, text/event-stream\r\n"
            f"Content-Length: {len(raw)}\r\nConnection: close\r\n\r\n"
        ).encode("ascii") + raw)
        await writer.drain()
        await asyncio.wait_for(self.server.gateway.started.wait(), 3)

        cancel_reader, cancel_writer, status, _ = await self.request(
            "POST",
            {"jsonrpc": "2.0", "method": "notifications/cancelled",
             "params": {"requestId": "tool-call-1", "reason": "user cancelled"}},
            session=session,
        )
        self.assertEqual(status, 202)
        cancel_writer.close()
        await cancel_writer.wait_closed()
        response_head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3)
        headers = {}
        for line in response_head.decode("latin-1").split("\r\n")[1:]:
            if ":" in line:
                key, value = line.split(":", 1)
                headers[key.lower()] = value.strip()
        response = json.loads(await reader.readexactly(int(headers["content-length"])))
        self.assertTrue(self.server.gateway.cancelled)
        self.assertEqual(response["result"]["structuredContent"]["run"]["state"], "cancelled")
        self.assertTrue(response["result"]["isError"])
        writer.close()
        await writer.wait_closed()

    async def test_rejects_replay_outside_bounded_window(self):
        session = await self.initialize()
        # Seed the bounded replay buffer directly: this test verifies the
        # expired-cursor response, not the per-event publication path. Avoid
        # 513 condition notifications that can starve slower CI event loops.
        self.server._events[session] = [
            (event_id, {
                "jsonrpc": "2.0", "method": "notifications/message",
                "params": {"index": event_id},
            })
            for event_id in range(2, 514)
        ]
        self.server._session_event_ids[session] = 513
        reader, writer, status, headers = await self.request(
            "GET", session=session, accept="text/event-stream", last_event_id=0
        )
        self.assertEqual(status, 409)
        # Consume the complete HTTP error body before closing the client
        # transport. Leaving unread response bytes can stall wait_closed on
        # some asyncio/Python combinations.
        body_length = int(headers.get("content-length", "0"))
        if body_length:
            await asyncio.wait_for(reader.readexactly(body_length), 3)
        writer.close()
        await asyncio.wait_for(writer.wait_closed(), 3)


if __name__ == "__main__":
    unittest.main()
