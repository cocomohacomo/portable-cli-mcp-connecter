import asyncio
import json
import unittest

from portable_cli_mcp.http_transport import MCPStreamableHTTPServer


class FakeGateway:
    def list_tools(self, _token):
        return []

    async def call_tool(self, _token, _provider, _capability, _arguments, **kwargs):
        publisher = kwargs.get("event_publisher")
        if publisher is not None:
            await publisher({
                "jsonrpc": "2.0",
                "method": "notifications/progress",
                "params": {"progressToken": kwargs.get("progress_token"), "progress": 1},
            })
        return {"ok": True}


class MCPHTTPTransportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.server = MCPStreamableHTTPServer(
            FakeGateway(), port=0, token_validator=lambda token: token == "test-token"
        )
        await self.server.start()
        self.port = self.server.sockets[0].getsockname()[1]

    async def asyncTearDown(self):
        await self.server.close()

    async def request(self, method, body=None, *, session=None, accept="application/json",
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

    async def test_post_can_negotiate_single_event_sse_response(self):
        session = await self.initialize()
        reader, writer, status, headers = await self.request(
            "POST",
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            session=session,
            accept="text/event-stream",
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers["content-type"], "text/event-stream")
        frame = await asyncio.wait_for(reader.readuntil(b"\n\n"), 3)
        self.assertIn(b"event: message", frame)
        self.assertIn(b'"id":2', frame)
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
        await response_reader.readexactly(int(post_headers["content-length"]))
        response_writer.close()
        await response_writer.wait_closed()
        frame = await asyncio.wait_for(stream_reader.readuntil(b"\\n\\n"), 3)
        self.assertIn(b"notifications/progress", frame)
        self.assertIn(b"progress-http", frame)
        stream_writer.close()
        await stream_writer.wait_closed()

    async def test_rejects_replay_outside_bounded_window(self):
        session = await self.initialize()
        for index in range(513):
            await self.server.publish_event({
                "jsonrpc": "2.0", "method": "notifications/message",
                "params": {"index": index},
            }, token="test-token", session_id=session)
        reader, writer, status, _ = await self.request(
            "GET", session=session, accept="text/event-stream", last_event_id=0
        )
        self.assertEqual(status, 409)
        writer.close()
        await writer.wait_closed()


if __name__ == "__main__":
    unittest.main()
