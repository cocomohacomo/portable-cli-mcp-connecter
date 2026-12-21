"""Loopback-only fake MCP server for the official conformance harness."""
from __future__ import annotations

import asyncio
from typing import Any

from portable_cli_mcp.http_transport import MCPStreamableHTTPServer


class ConformanceGateway:
    def list_tools(self, _token: str) -> list[dict[str, Any]]:
        return [{
            "name": "conformance__echo",
            "description": "Echo a text value for protocol conformance tests.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "request_id": {"type": "string", "description": "Unique invocation ID"},
                    "text": {"type": "string", "description": "Text to echo"},
                },
                "required": ["request_id", "text"],
            },
        }]

    async def call_tool(
        self, _token: str, _provider: str, _capability: str,
        arguments: dict[str, Any], **kwargs: Any,
    ) -> dict[str, Any]:
        publisher = kwargs.get("event_publisher")
        if publisher is not None and kwargs.get("progress_token") is not None:
            await publisher({
                "jsonrpc": "2.0",
                "method": "notifications/progress",
                "params": {
                    "progressToken": kwargs["progress_token"],
                    "progress": 1,
                    "total": 1,
                },
            })
        return {
            "run": {"run_id": arguments["request_id"], "state": "succeeded"},
            "result": {"text": arguments["text"]},
            "duplicate": False,
        }

    async def cancel_tool(self, _token: str, _provider: str, _capability: str, request_id: str):
        return {"run_id": request_id, "state": "cancelled", "error_code": None}


async def main() -> None:
    server = MCPStreamableHTTPServer(
        ConformanceGateway(),
        host="127.0.0.1",
        port=8765,
        allow_anonymous_loopback=True,
    )
    await server.start()
    try:
        await asyncio.Event().wait()
    finally:
        await server.close()


if __name__ == "__main__":
    asyncio.run(main())
