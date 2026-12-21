from __future__ import annotations

import asyncio
import json
import unittest

from portable_cli_mcp.ipc import AuthenticatedIPCClient, AuthenticatedIPCServer, IPCError


SECRET = "test-secret-" + ("x" * 48)


class AuthenticatedIPCHardeningTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        async def echo(params):
            return {"echo": params.get("value")}

        self.server = AuthenticatedIPCServer({"echo": echo}, SECRET)
        self.port = await self.server.start()
        self.client = AuthenticatedIPCClient("127.0.0.1", self.port, SECRET)

    async def asyncTearDown(self):
        await self.server.close()

    async def test_authenticated_request_round_trip_and_correlation(self):
        result = await self.client.call("echo", {"value": "hello"})
        self.assertEqual(result, {"echo": "hello"})

    async def test_unknown_method_fails_closed(self):
        with self.assertRaisesRegex(IPCError, "method not found"):
            await self.client.call("not-registered")

    async def test_handler_exception_does_not_leak_exception_message(self):
        async def broken(_params):
            raise RuntimeError("private-token-value")

        server = AuthenticatedIPCServer({"broken": broken}, SECRET)
        port = await server.start()
        try:
            client = AuthenticatedIPCClient("127.0.0.1", port, SECRET)
            with self.assertRaisesRegex(IPCError, "RuntimeError"):
                await client.call("broken")
        finally:
            await server.close()


    async def test_provider_ipc_error_message_is_redacted(self):
        async def broken(_params):
            raise IPCError("secret-provider-detail")

        server = AuthenticatedIPCServer({"broken": broken}, SECRET)
        port = await server.start()
        try:
            client = AuthenticatedIPCClient("127.0.0.1", port, SECRET)
            with self.assertRaisesRegex(IPCError, "IPCError") as raised:
                await client.call("broken")
            self.assertNotIn("secret-provider-detail", str(raised.exception))
        finally:
            await server.close()

    async def test_invalid_authentication_is_rejected(self):
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        try:
            writer.write((json.dumps({
                "jsonrpc": "2.0", "id": "bad-auth", "auth": "wrong",
                "method": "echo", "params": {},
            }) + "\n").encode())
            await writer.drain()
            response = json.loads(await asyncio.wait_for(reader.readline(), 1))
            self.assertEqual(response["id"], "bad-auth")
            self.assertEqual(response["error"]["message"], "unauthorized")
        finally:
            writer.close()
            await writer.wait_closed()

    async def test_oversized_request_is_not_dispatched(self):
        calls = 0

        async def count(_params):
            nonlocal calls
            calls += 1
            return True

        server = AuthenticatedIPCServer({"count": count}, SECRET, max_message_bytes=128)
        port = await server.start()
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write((json.dumps({
                "jsonrpc": "2.0", "id": "large", "auth": SECRET,
                "method": "count", "params": {"padding": "x" * 512},
            }) + "\n").encode())
            await writer.drain()
            await asyncio.wait_for(reader.readline(), 1)
            self.assertEqual(calls, 0)
        finally:
            writer.close()
            await writer.wait_closed()
            await server.close()

    async def test_non_loopback_bind_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "loopback"):
            AuthenticatedIPCServer({}, SECRET, host="0.0.0.0")


if __name__ == "__main__":
    unittest.main()
