"""Transport-neutral MCP gateway service with mandatory authorization."""
from __future__ import annotations

import re
import hashlib
import math
from typing import Any, Awaitable, Callable, Mapping

from .store import StoreError

from .adapter import AdapterRequest
from .bridge import SessionEventBridge
from .capabilities import CapabilityRegistry


class GatewayAuthorizationError(PermissionError):
    """The caller is not authorized for the requested capability."""


Authorizer = Callable[[str, str], bool]
EventPublisher = Callable[[dict[str, Any]], Awaitable[None]]


def _tool_name(provider_id: str, capability_id: str) -> str:
    value = f"{provider_id}__{capability_id}".replace(".", "__").replace("-", "_")
    if len(value) > 128:
        suffix = hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]
        value = value[:111] + "_" + suffix
    if not re.fullmatch(r"[A-Za-z0-9_]{1,128}", value):
        raise ValueError("provider/capability ID cannot be represented as an MCP tool name")
    return value


def _validate_schema(value: Any, schema: Mapping[str, Any], path: str = "arguments") -> None:
    expected = schema.get("type")
    types = expected if isinstance(expected, list) else [expected]
    checks = {
        "object": lambda item: isinstance(item, Mapping),
        "array": lambda item: isinstance(item, list),
        "string": lambda item: isinstance(item, str),
        "integer": lambda item: isinstance(item, int) and not isinstance(item, bool),
        "number": lambda item: isinstance(item, (int, float)) and not isinstance(item, bool),
        "boolean": lambda item: isinstance(item, bool),
        "null": lambda item: item is None,
    }
    if expected is not None and not any(checks.get(kind, lambda _: False)(value) for kind in types):
        raise ValueError(f"{path} must match JSON Schema type {expected}")
    if "enum" in schema and value not in schema["enum"]:
        raise ValueError(f"{path} is not an allowed value")
    if isinstance(value, str):
        if len(value) < schema.get("minLength", 0):
            raise ValueError(f"{path} is shorter than minLength")
        if len(value) > schema.get("maxLength", float("inf")):
            raise ValueError(f"{path} exceeds maxLength")
    if isinstance(value, Mapping):
        for key in schema.get("required", []):
            if key not in value:
                raise ValueError(f"{path}.{key} is required")
        properties = schema.get("properties", {})
        if schema.get("additionalProperties") is False:
            extra = set(value) - set(properties)
            if extra:
                raise ValueError(f"{path} contains unsupported properties: {', '.join(sorted(extra))}")
        for key, item in value.items():
            if key in properties:
                _validate_schema(item, properties[key], f"{path}.{key}")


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
                            "timeout_seconds": {"type": "number", "minimum": 0.05, "maximum": 3600},
                            "arguments": dict(capability.input_schema),
                        },
                        "required": ["request_id", "arguments"],
                        "additionalProperties": False,
                    },
                })
        return sorted(tools, key=lambda item: item["name"])

    async def call_tool(
        self,
        access_token: str,
        provider_id: str,
        capability_id: str,
        arguments: Mapping[str, Any],
        *,
        progress_token: str | int | float | None = None,
        stream: bool = False,
        event_publisher: EventPublisher | None = None,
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
        _validate_schema(payload, capability.input_schema)
        request = AdapterRequest(
            request_id=request_id,
            operation=capability.capability_id,
            payload=payload,
            session_id=arguments.get("session_id"),
            timeout_seconds=arguments.get("timeout_seconds"),
        )
        if not isinstance(stream, bool):
            raise ValueError("stream must be a boolean")
        if progress_token is not None:
            if isinstance(progress_token, bool) or not isinstance(progress_token, (str, int, float)):
                raise ValueError("progressToken must be a string or number")
            if isinstance(progress_token, float) and not math.isfinite(progress_token):
                raise ValueError("progressToken must be finite")
        if stream and progress_token is None:
            raise ValueError("stream mode requires an MCP progressToken")
            try:
                self.bridge.store.get_run_by_request_id(request_id)
                duplicate = True
            except StoreError:
                duplicate = False
            streamed = 0
            async for event in self.bridge.stream(provider_id, request):
                streamed += 1
                if event_publisher is not None and not duplicate:
                    payload = {
                        "run_id": event["run_id"],
                        "sequence": event["sequence"],
                        "event_type": event["event_type"],
                        "payload": event["payload"],
                    }
                    for notification in (
                        {
                            "jsonrpc": "2.0",
                            "method": "notifications/message",
                            "params": {
                                "level": "info",
                                "logger": "portable-cli-mcp",
                                "data": payload,
                            },
                        },
                        {
                            "jsonrpc": "2.0",
                            "method": "notifications/progress",
                            "params": {
                                "progressToken": progress_token,
                                "progress": streamed,
                                "message": event["event_type"],
                            },
                        },
                    ):
                        try:
                            await event_publisher(notification)
                        except Exception:
                            # A disconnected observer must not interrupt a provider
                            # operation whose outcome can still be recorded.
                            continue
            run = self.bridge.store.get_run_by_request_id(request_id)
            if event_publisher is not None and not duplicate:
                try:
                    await event_publisher({
                        "jsonrpc": "2.0",
                        "method": "notifications/message",
                        "params": {
                            "level": "info" if run["state"] == "succeeded" else "warning",
                            "logger": "portable-cli-mcp",
                            "data": {
                                "run_id": run["run_id"],
                                "event_type": "run.terminal",
                                "state": run["state"],
                                "error_code": run.get("error_code"),
                            },
                        },
                    })
                except Exception:
                    pass
            return {
                "run": run,
                "duplicate": duplicate,
                "result": {"streamed_events": streamed, "streaming": True},
            }

        run, result, created = await self.bridge.execute(provider_id, request)
        if event_publisher is not None and progress_token is not None and created:
            try:
                await event_publisher({
                    "jsonrpc": "2.0",
                    "method": "notifications/message",
                    "params": {
                        "level": "info" if run["state"] == "succeeded" else "warning",
                        "logger": "portable-cli-mcp",
                        "data": {
                            "run_id": run["run_id"],
                            "event_type": "run.terminal",
                            "state": run["state"],
                            "error_code": run.get("error_code"),
                        },
                    },
                })
                await event_publisher({
                    "jsonrpc": "2.0",
                    "method": "notifications/progress",
                    "params": {
                        "progressToken": progress_token,
                        "progress": 1,
                        "message": run["state"],
                    },
                })
            except Exception:
                pass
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

    async def cancel_tool(
        self,
        access_token: str,
        provider_id: str,
        capability_id: str,
        request_id: str,
    ) -> dict[str, Any]:
        if not access_token:
            raise GatewayAuthorizationError("missing access token")
        scope = f"{provider_id}:{capability_id}"
        if not self.authorizer(access_token, scope):
            raise GatewayAuthorizationError("token lacks required capability scope")
        run = self.bridge.store.get_run_by_request_id(request_id)
        if run["provider"] != provider_id:
            raise ValueError("request provider does not match persisted run")
        operation = (run.get("request") or {}).get("operation")
        if operation != capability_id:
            raise ValueError("request capability does not match persisted run")
        return await self.bridge.cancel(provider_id, request_id)

    def read_capabilities(self, access_token: str) -> dict[str, Any]:
        if not access_token:
            raise GatewayAuthorizationError("missing access token")
        providers = []
        for provider in self.registry.list_providers():
            if self.authorizer(access_token, f"{provider.provider_id}:capabilities:read"):
                providers.append(provider.to_dict())
        return {"schema_version": 1, "providers": providers}
