"""Transport-neutral MCP gateway service with mandatory authorization."""
from __future__ import annotations

import re
from typing import Any, Callable, Mapping

from .adapter import AdapterRequest
from .bridge import SessionEventBridge
from .capabilities import CapabilityRegistry


class GatewayAuthorizationError(PermissionError):
    """The caller is not authorized for the requested capability."""


Authorizer = Callable[[str, str], bool]


def _tool_name(provider_id: str, capability_id: str) -> str:
    value = f"{provider_id}__{capability_id}".replace(".", "__").replace("-", "_")
    if not re.fullmatch(r"[A-Za-z0-9_]{1,128}", value):
        raise ValueError("provider/capability ID cannot be represented as an MCP tool name")
    return value


class MCPGatewayService:
    """Capability-driven tool catalog and invocation service.

    HTTP/Streamable-HTTP transport is intentionally a separate layer. This
    service never accepts an unauthenticated invocation; the transport must
    supply a verified bearer token and an authorizer backed by the token broker.
    """

    def __init__(
        self,
        registry: CapabilityRegistry,
        bridge: SessionEventBridge,
        authorizer: Authorizer,
    ) -> None:
        self.registry = registry
        self.bridge = bridge
        self.authorizer = authorizer

    def list_tools(self, access_token: str) -> list[dict[str, Any]]:
        if not access_token:
            raise GatewayAuthorizationError("missing access token")
        tools = []
        for provider in self.registry.list_providers():
            for capability in provider.capabilities:
                if not capability.executable:
                    continue
                scope = f"{provider.provider_id}:{capability.capability_id}"
                if not self.authorizer(access_token, scope):
                    continue
                tools.append({
                    "name": _tool_name(provider.provider_id, capability.capability_id),
                    "description": capability.description or capability.title,
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "request_id": {"type": "string", "minLength": 1, "maxLength": 200},
                            "session_id": {"type": ["string", "null"]},
                            "arguments": dict(capability.input_schema),
                        },
                        "required": ["request_id", "arguments"],
                        "additionalProperties": False,
                    },
                    "annotations": {
                        "readOnlyHint": False,
                        "destructiveHint": False,
                        "idempotentHint": False,
                        "openWorldHint": True,
                    },
                })
        return sorted(tools, key=lambda item: item["name"])

    async def call_tool(
        self,
        access_token: str,
        provider_id: str,
        capability_id: str,
        arguments: Mapping[str, Any],
    ) -> dict[str, Any]:
        if not access_token:
            raise GatewayAuthorizationError("missing access token")
        scope = f"{provider_id}:{capability_id}"
        if not self.authorizer(access_token, scope):
            raise GatewayAuthorizationError("token lacks required capability scope")
        capability = self.registry.resolve(provider_id, capability_id, require_available=True)
        if not isinstance(arguments, Mapping):
            raise ValueError("tool arguments must be an object")
        request_id = arguments.get("request_id")
        if not isinstance(request_id, str) or not request_id.strip():
            raise ValueError("request_id is required")
        payload = arguments.get("arguments")
        if not isinstance(payload, Mapping):
            raise ValueError("arguments must be an object")
        request = AdapterRequest(
            request_id=request_id,
            operation=capability.capability_id,
            payload=payload,
            session_id=arguments.get("session_id"),
        )
        run, result, created = await self.bridge.execute(provider_id, request)
        return {
            "run": run,
            "duplicate": not created,
            "result": None if result is None else {
                "request_id": result.request_id,
                "status": result.status,
                "payload": dict(result.payload),
                "provider_session_id": result.provider_session_id,
                "usage": dict(result.usage),
            },
        }

    def read_capabilities(self, access_token: str) -> dict[str, Any]:
        if not access_token:
            raise GatewayAuthorizationError("missing access token")
        providers = []
        for provider in self.registry.list_providers():
            if self.authorizer(access_token, f"{provider.provider_id}:capabilities:read"):
                providers.append(provider.to_dict())
        return {"schema_version": 1, "providers": providers}
