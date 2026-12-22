"""P0 regressions for ambiguous HTTP framing and non-standard JSON."""
from __future__ import annotations

import asyncio
import json
import unittest

from portable_cli_mcp.http_transport import MCPStreamableHTTPServer, _strict_json_loads


class MinimalGateway:
    def list_tools(self, _token):
        return []

    async def call_tool(self, *_args, **_kwargs):
        return {"ok": True}


class StrictHTTPJSONTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.server = MCPStreamableHTTPServer(
            MinimalGateway(), port=0, token_validator=lambda token: token == "test-token",
        )
        await self.server.start()
        self.port = self.server.sockets[0].getsockname()[1]

    async def asyncTearDown(self):
        await self.server.close()

    async def raw_request(self, body: bytes, extra_headers: list[str] | None = None,
                          request_line: str = "POST /mcp HTTP/1.1"):
        headers = [
            f"Host: 127.0.0.1:{self.port}",
            "Authorization: Bearer test-token",
            "Content-Type: application/json",
            "Accept: application/json, text/event-stream",
            f"Content-Length: {len(body)}",
        ]
        headers.extend(extra_headers or [])
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        writer.write((request_line + "\r\n" + "\r\n".join(headers)
                      + "\r\n\r\n").encode("ascii") + body)
        await writer.drain()
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3)
        parsed = {}
        for line in head.decode("latin-1").split("\r\n")[1:]:
            if ":" in line:
                key, value = line.split(":", 1)
                parsed[key.lower()] = value.strip()
        status = int(head.split(b" ", 2)[1])
        length = int(parsed.get("content-length", "0"))
        response = await asyncio.wait_for(reader.readexactly(length), 3) if length else b""
        writer.close()
        await writer.wait_closed()
        return status, response

    def test_duplicate_json_object_members_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "duplicate"):
            _strict_json_loads(b'{"method":"ping","method":"tools/list"}')

    def test_non_standard_numeric_constants_are_rejected(self):
        for value in (b"NaN", b"Infinity", b"-Infinity"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    _strict_json_loads(b'{"value":' + value + b"}")

    async def test_duplicate_http_headers_are_rejected_case_insensitively(self):
        body = b'{"jsonrpc":"2.0","id":1,"method":"ping","params":{}}'
        status, _ = await self.raw_request(body, [
            "host: 127.0.0.1",
        ])
        self.assertEqual(status, 400)

    async def test_duplicate_json_members_are_rejected_before_dispatch(self):
        body = b'{"jsonrpc":"2.0","jsonrpc":"2.0","id":1,"method":"ping","params":{}}'
        status, response = await self.raw_request(body)
        self.assertEqual(status, 400)
        self.assertIn(b"invalid JSON", response)

    async def test_null_jsonrpc_id_is_not_misclassified_as_notification(self):
        body = b'{"jsonrpc":"2.0","id":null,"method":"ping","params":{}}'
        status, response = await self.raw_request(body)
        self.assertEqual(status, 400)
        self.assertIn(b"Invalid Request", response)

    async def test_invalid_method_and_non_object_params_are_rejected(self):
        for body in (
            b'{"jsonrpc":"2.0","id":1,"method":"","params":{}}',
            b'{"jsonrpc":"2.0","id":1,"method":"ping","params":[]}',
            b'{"jsonrpc":"2.0","id":true,"method":"ping","params":{}}',
        ):
            with self.subTest(body=body):
                status, response = await self.raw_request(body)
                self.assertEqual(status, 400)
                self.assertIn(b"Invalid Request", response)

    async def test_non_standard_json_constants_are_rejected_over_http(self):
        body = b'{"jsonrpc":"2.0","id":1,"method":"ping","params":{"value":NaN}}'
        status, response = await self.raw_request(body)
        self.assertEqual(status, 400)
        self.assertIn(b"invalid JSON", response)

    async def test_only_http_1_1_request_line_is_accepted(self):
        body = b'{"jsonrpc":"2.0","id":1,"method":"ping","params":{}}'
        status, _ = await self.raw_request(body, request_line="POST /mcp HTTP/1.0")
        self.assertEqual(status, 400)


if __name__ == "__main__":
    unittest.main()
