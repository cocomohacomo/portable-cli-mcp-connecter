"""Transport-neutral MCP gateway service with mandatory authorization."""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import math
from typing import Any, Awaitable, Callable, Mapping

from .store import TERMINAL_STATES, IdempotencyConflict, StoreError

from .adapter import AdapterRequest
from .bridge import SessionEventBridge
from .capabilities import CapabilityRegistry


class GatewayAuthorizationError(PermissionError):
    """The caller is not authorized for the requested capability."""


class MissingRequiredClientCapability(PermissionError):
    def __init__(self, required_capabilities: dict[str, Any]) -> None:
        super().__init__("Missing required client capability")
        self.required_capabilities = required_capabilities


# A Claude chat gives a tool call 240 seconds, but Claude Code sessions were seen
# to give up after 60, which loses the run_id. Answer before the shorter limit;
# longer runs continue in the background.
# https://claude.com/docs/connectors/building#design-within-the-size-and-timeout-limits
MAX_WAIT_SECONDS = 45.0
MAX_ACTIVE_RUNS = 8

# Reads a session.send run back from the ledger; it never calls the provider.
RUN_RESULT = "run.result"
_RUN_RESULT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "run_id": {"type": "string", "minLength": 1, "maxLength": 100,
                   "description": "The run_id returned by the send tool."},
        "wait_seconds": {"type": "integer", "minimum": 0, "maximum": int(MAX_WAIT_SECONDS),
                         "description": "How long to wait for the run to finish. Default: the maximum."},
    },
    "required": ["run_id"],
    "additionalProperties": False,
}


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
        self.max_wait_seconds = MAX_WAIT_SECONDS
        # Runs outlive the HTTP request that started them.
        self._runs: dict[str, asyncio.Task] = {}

    async def close(self) -> None:
        """Stop background runs; the bridge records their outcome as unknown."""
        tasks = tuple(self._runs.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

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
                description = capability.description or capability.title
                if capability.capability_id == "session.send":
                    result_tool = _tool_name(provider.provider_id, RUN_RESULT)
                    description += (
                        f" A run that takes longer than {self.max_wait_seconds:.0f} seconds keeps going in the "
                        f"background and returns a run_id; call {result_tool} with it to get the answer."
                    )
                    tools.append({
                        "name": result_tool,
                        "description": "Wait for a run started by "
                                       f"{_tool_name(provider.provider_id, 'session.send')} and return its answer. "
                                       "Call it again while the run is still in progress.",
                        "inputSchema": _RUN_RESULT_SCHEMA,
                        "annotations": {"readOnlyHint": True},
                    })
                tools.append({
                    "name": _tool_name(provider.provider_id, capability.capability_id),
                    "description": description,
                    "inputSchema": dict(capability.input_schema),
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
        client_capabilities: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not access_token:
            raise GatewayAuthorizationError("missing access token")
        # Whoever may start a run may also read its answer.
        scope = f"{provider_id}:{'session.send' if capability_id == RUN_RESULT else capability_id}"
        if not self.authorizer(access_token, scope):
            raise GatewayAuthorizationError("token lacks required capability scope")
        if capability_id == RUN_RESULT:
            return await self._run_result(provider_id, arguments.get("arguments"))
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
        if arguments.get("session_id") is not None:
            # Continuing a session is a separate operation; do not let it ride
            # on session.send while it is still unverified for this provider.
            resume = self.registry.get_provider(provider_id).get("session.resume")
            if resume is not None and not resume.executable:
                raise ValueError("session_id is not supported: session.resume is not verified")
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
        if stream:
            try:
                self.bridge.store.get_run_by_request_id(request_id)
                duplicate = True
            except StoreError:
                duplicate = False
            streamed = 0
            async for event in self.bridge.stream(provider_id, request):
                streamed += 1
                if event_publisher is not None and not duplicate:
                    event_payload = {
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
                                "data": event_payload,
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

        if capability.capability_id == "session.send":
            run, result, created = await self._send(provider_id, request)
        else:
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
        response = {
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
        if capability.capability_id == "session.send":
            if response["result"] is None:
                response["result"] = self._stored_result(run)
            response["text"] = self._run_text(run, response["result"])
        return response

    async def _send(self, provider_id: str, request: AdapterRequest):
        """Run in the background and wait only as long as one tool call may take."""
        request_id = request.request_id
        task = self._runs.get(request_id)
        created = task is None
        if task is None:
            if len(self._runs) >= MAX_ACTIVE_RUNS:
                raise ValueError(f"{MAX_ACTIVE_RUNS} runs are already in progress; wait for one to finish")
            task = asyncio.create_task(self.bridge.execute(provider_id, request))
            self._runs[request_id] = task
            task.add_done_callback(lambda done: self._run_finished(request_id, done))
        else:
            # Never runs it twice; raises if the same ID carries a different request.
            await self.bridge.execute(provider_id, request)
        # asyncio.wait leaves the run alone when this caller times out or goes away.
        await asyncio.wait({task}, timeout=self.max_wait_seconds)
        if not task.done():
            return self.bridge.store.get_run_by_request_id(request_id), None, created
        try:
            run, result, executed = task.result()
            return run, result, created and executed
        except IdempotencyConflict:
            raise
        except Exception:
            # The ledger holds what is known about the failure, including UNKNOWN.
            return self.bridge.store.get_run_by_request_id(request_id), None, created

    def _run_finished(self, request_id: str, task: asyncio.Task) -> None:
        self._runs.pop(request_id, None)
        if not task.cancelled():
            task.exception()  # Mark as retrieved; the ledger already records it.

    async def _run_result(self, provider_id: str, arguments: Any) -> dict[str, Any]:
        if not isinstance(arguments, Mapping):
            raise ValueError("arguments must be an object")
        _validate_schema(arguments, _RUN_RESULT_SCHEMA)
        store = self.bridge.store
        try:
            run = store.get_run(arguments["run_id"])
        except StoreError:
            run = None
        if run is None or run["provider"] != provider_id:
            raise ValueError("no such run")
        task = self._runs.get(run["request_id"])
        if task is not None:
            await asyncio.wait({task}, timeout=min(
                self.max_wait_seconds, arguments.get("wait_seconds", self.max_wait_seconds)))
            run = store.get_run(run["run_id"])
        result = self._stored_result(run)
        return {"run": run, "duplicate": False, "result": result, "text": self._run_text(run, result)}

    def _stored_result(self, run: Mapping[str, Any]) -> dict[str, Any] | None:
        for event in self.bridge.store.get_events(run["run_id"]):
            if event["event_type"] == "adapter.result":
                return json.loads(event["payload_json"])
        return None

    @staticmethod
    def _run_text(run: Mapping[str, Any], result: Mapping[str, Any] | None) -> str:
        """The tool result as the calling model reads it: the answer, then the run state."""
        run_id, state = run["run_id"], run["state"]
        if state not in TERMINAL_STATES:
            result_tool = _tool_name(run["provider"], RUN_RESULT)
            return (f"The agent is still working (run_id: {run_id}). "
                    f"Call {result_tool} with this run_id to wait for the answer. Do not send the task again.")
        payload = result["payload"] if result is not None else {}
        lines = [str(payload["text"])] if payload.get("text") else []
        if payload.get("truncated"):
            lines.append("[The answer was cut off because it is too long.]")
        if state == "unknown":
            lines.append("[It is not known whether the agent finished. Check the outcome before sending the task again.]")
        elif state != "succeeded":
            lines.append(f"[The run {state}: {payload.get('error') or run.get('error_code') or 'no details'}]")
        lines.append(f"[run_id: {run_id}, state: {state}]")
        return "\n\n".join(lines)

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
        try:
            return await self.bridge.cancel(provider_id, request_id)
        finally:
            task = self._runs.get(request_id)
            if task is not None:
                task.cancel()

    def read_capabilities(self, access_token: str) -> dict[str, Any]:
        if not access_token:
            raise GatewayAuthorizationError("missing access token")
        providers = []
        for provider in self.registry.list_providers():
            if self.authorizer(access_token, f"{provider.provider_id}:capabilities:read"):
                providers.append(provider.to_dict())
        return {"schema_version": 1, "providers": providers}
