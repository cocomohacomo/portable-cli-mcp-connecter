from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from portable_cli_mcp.security import ApprovalBroker, TokenBroker
from portable_cli_mcp.ipc import AuthenticatedIPCClient, AuthenticatedIPCServer, IPCError
from portable_cli_mcp.http_transport import MCPStreamableHTTPServer


class SecurityBrokerTests(unittest.IsolatedAsyncioTestCase):
    async def test_token_hash_scopes_expiry_and_revocation(self):
        with tempfile.TemporaryDirectory() as tmp:
            broker = TokenBroker(Path(tmp) / "tokens.sqlite3")
            token, token_id = broker.issue(["claude:*", "mcp:connect"])
            self.assertTrue(broker.authenticate(token))
            self.assertTrue(broker.authorize(token, "claude:session.send"))
            self.assertFalse(broker.authorize(token, "agy:session.new"))
            self.assertFalse(broker.authorize("wrong", "mcp:connect"))
            self.assertTrue(broker.revoke(token_id))
            self.assertFalse(broker.authorize(token, "mcp:connect"))

    async def test_approval_requires_explicit_decision(self):
        with tempfile.TemporaryDirectory() as tmp:
            broker = ApprovalBroker(Path(tmp) / "approvals.sqlite3", poll_interval=0.01)
            task = asyncio.create_task(broker.request("agy", "r1", {"tool": "shell"}, timeout=2))
            for _ in range(100):
                pending = broker.pending()
                if pending:
                    break
                await asyncio.sleep(0.01)
            self.assertEqual(pending[0]["details"]["tool"], "shell")
            secret_task = asyncio.create_task(broker.request("agy", "r2",
                {"authorization": "Bearer abc.def.ghi", "tool": "shell"}, timeout=2))
            for _ in range(100):
                pending = broker.pending()
                if len(pending) == 2:
                    break
                await asyncio.sleep(0.01)
            self.assertEqual(pending[1]["details"]["authorization"], "[REDACTED]")
            self.assertTrue(broker.decide(pending[0]["approval_id"], allow=False))
            result = await task
            self.assertFalse(result["allow"])
            self.assertTrue(broker.decide(pending[1]["approval_id"], allow=False))
            await secret_task


class IPCServerTests(unittest.IsolatedAsyncioTestCase):
    async def test_server_close_cancels_inflight_handler(self):
        started = asyncio.Event()
        cancelled = asyncio.Event()

        async def blocked(_params):
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise

        server = AuthenticatedIPCServer({"blocked": blocked}, "z" * 48)
        port = await server.start()
        client = AuthenticatedIPCClient("127.0.0.1", port, "z" * 48, timeout=5)
        request = asyncio.create_task(client.call("blocked", {}))
        await asyncio.wait_for(started.wait(), 2)
        await asyncio.wait_for(server.close(), timeout=2)
        self.assertTrue(cancelled.is_set())
        with self.assertRaises((IPCError, ConnectionError, OSError)):
            await asyncio.wait_for(request, 2)

    async def test_authenticated_loopback_rpc(self):
        server = AuthenticatedIPCServer({"echo": lambda p: asyncio.sleep(0, result=p)},
                                        "x" * 48)
        port = await server.start()
        try:
            client = AuthenticatedIPCClient("127.0.0.1", port, "x" * 48)
            self.assertEqual(await client.call("echo", {"value": 3}), {"value": 3})
            bad = AuthenticatedIPCClient("127.0.0.1", port, "y" * 48)
            with self.assertRaises(IPCError):
                await bad.call("echo", {})
        finally:
            await server.close()


class FakeGateway:
    def list_tools(self, token):
        if token != "secret":
            return []
        return [{"name": "demo__session__send"}]

    async def call_tool(self, token, provider, capability, arguments):
        return {"provider": provider, "capability": capability, "arguments": arguments}


class MCPHTTPTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.server = MCPStreamableHTTPServer(FakeGateway(), port=0, token_validator=lambda token: token == "secret")
        await self.server.start()
        self.port = self.server.sockets[0].getsockname()[1]

    async def asyncTearDown(self):
        await self.server.close()

    async def request(self, method, path, headers, payload=None):
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        body = b"" if payload is None else json.dumps(payload).encode()
        headers = {
            "Accept": "application/json, text/event-stream",
            **headers,
            "Content-Length": str(len(body)),
        }
        if headers.get("Mcp-Session-Id") and "MCP-Protocol-Version" not in headers:
            headers["MCP-Protocol-Version"] = "2025-03-26"
        writer.write((f"{method} {path} HTTP/1.1\r\nHost: localhost\r\n" +
                      "".join(f"{k}: {v}\r\n" for k,v in headers.items()) + "\r\n").encode() + body)
        await writer.drain()
        raw = await reader.read()
        writer.close()
        await writer.wait_closed()
        head, _, data = raw.partition(b"\r\n\r\n")
        status = int(head.split(b" ")[1])
        parsed_headers = {}
        for line in head.split(b"\r\n")[1:]:
            if b":" in line:
                k,v=line.split(b":",1); parsed_headers[k.decode().lower()]=v.decode().strip()
        return status, parsed_headers, json.loads(data) if data else None

    async def test_initialize_tools_list_and_bearer_requirement(self):
        status, _, _ = await self.request("POST", "/mcp", {}, {"jsonrpc":"2.0","id":1,"method":"initialize"})
        self.assertEqual(status, 401)
        auth={"Authorization":"Bearer secret","Content-Type":"application/json"}
        status, headers, payload = await self.request("POST", "/mcp", auth,
            {"jsonrpc":"2.0","id":1,"method":"initialize","params":{}})
        self.assertEqual(status, 200)
        session=headers["mcp-session-id"]
        status, _, tools = await self.request("POST", "/mcp",
            {**auth,"Mcp-Session-Id":session},
            {"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}})
        self.assertEqual(status, 200)
        self.assertEqual(tools["result"]["tools"][0]["name"], "demo__session__send")
        status, _, _ = await self.request("POST", "/mcp",
            {"Authorization":"Bearer secret","Content-Type":"application/json","Mcp-Session-Id":session},
            {"jsonrpc":"2.0","id":3,"method":"tools/list","params":{}})
        self.assertEqual(status, 200)
        status, _, _ = await self.request("POST", "/mcp",
            {"Authorization":"Bearer another-token","Mcp-Session-Id":session},
            {"jsonrpc":"2.0","id":4,"method":"tools/list","params":{}})
        self.assertEqual(status, 401)


if __name__ == "__main__":
    unittest.main()
