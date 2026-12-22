"""Loopback-only fake MCP server for the official conformance harness."""
from __future__ import annotations

import asyncio
from typing import Any

from portable_cli_mcp.http_transport import MCPStreamableHTTPServer
from portable_cli_mcp.gateway import MissingRequiredClientCapability


class ConformanceGateway:
    default_provider = "conformance"

    def list_tools(self, _token: str) -> list[dict[str, Any]]:
        schema = {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        }
        return [
            {
                "name": "test_simple_text",
                "description": "Echo a text value for protocol conformance tests.",
                "inputSchema": schema,
            },
            {
                "name": "test_tool_with_progress",
                "description": "Emit progress before returning a text result.",
                "inputSchema": schema,
            },
            {
                "name": "test_missing_capability",
                "description": "Requires sampling client capability.",
                "inputSchema": {"type": "object", "properties": {}},
            },
            {
                "name": "test_streaming_elicitation",
                "description": "Return an inputRequired result instead of an independent request.",
                "inputSchema": {"type": "object", "properties": {}},
            },
            {
                "name": "test_logging_tool",
                "description": "Emit a log notification only when requested.",
                "inputSchema": {"type": "object", "properties": {}},
            },
            {
                "name": "test_tool_with_logging",
                "description": "Emit a log notification when requested.",
                "inputSchema": {"type": "object", "properties": {}},
            },
            {
                "name": "test_error_handling",
                "description": "Return an intentional tool error for conformance tests.",
                "inputSchema": {"type": "object", "properties": {}},
            },
            {
                "name": "test_x_mcp_header",
                "description": "Validate a mirrored region header.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "region": {"type": "string", "x-mcp-header": "Region"},
                    },
                    "required": ["region"],
                },
            },
        ]

    async def call_tool(
        self, _token: str, _provider: str, _capability: str,
        arguments: dict[str, Any], **kwargs: Any,
    ) -> dict[str, Any]:
        publisher = kwargs.get("event_publisher")
        if _capability == "test_tool_with_progress" and publisher is not None and kwargs.get("progress_token") is not None:
            for progress in (1, 2, 3):
                await publisher({
                    "jsonrpc": "2.0",
                    "method": "notifications/progress",
                    "params": {
                        "progressToken": kwargs["progress_token"],
                        "progress": progress,
                        "total": 3,
                    },
                })
        if _capability in ("test_tool_with_logging", "test_logging_tool") and publisher is not None:
            for index in range(3):
                await publisher({
                    "jsonrpc": "2.0",
                    "method": "notifications/message",
                    "params": {
                        "level": "info",
                        "logger": "conformance",
                        "data": f"fixture log {index + 1}",
                    },
                })
        raw = arguments.get("arguments", {})
        client_capabilities = kwargs.get("client_capabilities") or {}
        if _capability == "test_missing_capability" and "sampling" not in client_capabilities:
            raise MissingRequiredClientCapability({"sampling": {}})
        if _capability == "test_streaming_elicitation":
            if "elicitation" not in client_capabilities:
                raise MissingRequiredClientCapability({"elicitation": {}})
            return {
                "resultType": "input_required",
                "inputRequests": {
                    "user_name": {
                        "method": "elicitation/create",
                        "params": {
                            "mode": "form",
                            "message": "What is your name?",
                            "requestedSchema": {
                                "type": "object",
                                "properties": {"name": {"type": "string"}},
                                "required": ["name"],
                            },
                        },
                    },
                },
                "requestState": "conformance-elicitation",
            }
        if _capability == "test_x_mcp_header":
            return {
                "content": [{"type": "text", "text": f"region={raw.get('region', '<none>')}"}],
                "isError": False,
            }
        if _capability == "test_error_handling":
            return {
                "content": [{"type": "text", "text": "This tool intentionally returns an error for testing"}],
                "isError": True,
            }
        return {
            "content": [{"type": "text", "text": raw.get("text", "hello from MCP")}],
            "isError": False,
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
