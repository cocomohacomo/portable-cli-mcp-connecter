"""Transport-neutral MCP gateway service with mandatory authorization."""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
import time
from typing import Any, Awaitable, Callable, Mapping

from .adapter import AdapterRequest
from .bridge import SessionEventBridge
from .capabilities import Capability, CapabilityRegistry, ProviderCapabilities
from .security import ApprovalBroker
from .store import TERMINAL_STATES, IdempotencyConflict, StoreError, redact_sensitive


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

# Tools around session.send. They share its scope, read the ledger, and never
# start provider work of their own.
RUN_RESULT, RUN_CANCEL, RUN_LIST = "run.result", "run.cancel", "run.list"
APPROVAL_DECIDE = "approval.decide"
_RUN_ID = {"type": "string", "minLength": 1, "maxLength": 100, "description": "The run_id returned by the send tool."}
_SESSION_ID = {
    "type": "string", "minLength": 1, "maxLength": 100,
    "description": "Continue this earlier conversation, with everything the agent did and learned in it. "
                   "Use the session_id shown with an earlier answer. Leave it out to start a new conversation.",
}
_RUN_RESULT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "run_id": _RUN_ID,
        "wait_seconds": {"type": "integer", "minimum": 0, "maximum": int(MAX_WAIT_SECONDS),
                         "description": "How long to wait for the run to finish. Default: the maximum."},
    },
    "required": ["run_id"],
    "additionalProperties": False,
}
_RUN_CANCEL_SCHEMA: dict[str, Any] = {
    "type": "object", "properties": {"run_id": _RUN_ID}, "required": ["run_id"], "additionalProperties": False,
}
_RUN_LIST_SCHEMA: dict[str, Any] = {"type": "object", "properties": {}, "additionalProperties": False}
_APPROVAL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "approval_id": {"type": "string", "minLength": 1, "maxLength": 100},
        "action": {"type": "string", "minLength": 1, "maxLength": 20_000,
                   "description": "The requested action, copied exactly, so that the user sees what is decided."},
        "allow": {"type": "boolean", "description": "true to let the agent do it, false to refuse."},
    },
    "required": ["approval_id", "action", "allow"],
    "additionalProperties": False,
}
_MAX_ACTION_CHARS = 4_000


def _action(details: Mapping[str, Any]) -> str:
    """What an approval would allow, in full, or visibly cut."""
    name, tool_input = details.get("tool_name"), details.get("tool_input")
    if isinstance(name, str) and isinstance(tool_input, Mapping):
        rest = {key: value for key, value in tool_input.items() if key not in ("command", "description")}
        if isinstance(tool_input.get("command"), str):
            text = f"{name}: {tool_input['command']}"
            if rest:
                text += f" {json.dumps(rest, ensure_ascii=False)}"
        else:
            text = f"{name}: {json.dumps(dict(tool_input), ensure_ascii=False)}"
    else:
        text = json.dumps(dict(details), ensure_ascii=False)
    text = text.strip()
    if len(text) > _MAX_ACTION_CHARS:
        text = f"{text[:_MAX_ACTION_CHARS]}… [cut; {len(text)} characters in total]"
    return text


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
        *,
        approvals: ApprovalBroker | None = None,
        remote_approvals: bool = True,
    ) -> None:
        self.approvals = approvals
        self.remote_approvals = remote_approvals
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
                # Continuing is a session.send argument; alone, session.resume does nothing useful.
                if not capability.executable or capability.capability_id == "session.resume":
                    continue
                scope = f"{provider.provider_id}:{capability.capability_id}"
                if not self.authorizer(access_token, scope):
                    continue
                if capability.capability_id == "session.send":
                    tools.extend(self._send_tools(provider, capability))
                    continue
                tools.append({
                    "name": _tool_name(provider.provider_id, capability.capability_id),
                    "description": capability.description or capability.title,
                    "inputSchema": dict(capability.input_schema),
                })
        return sorted(tools, key=lambda item: item["name"])

    def _send_tools(self, provider: ProviderCapabilities, capability: Capability) -> list[dict[str, Any]]:
        def name(capability_id: str) -> str:
            return _tool_name(provider.provider_id, capability_id)

        send = name("session.send")
        tools = [
            {"name": send,
             "description": f"{capability.description or capability.title} A run that takes longer than "
                            f"{self.max_wait_seconds:.0f} seconds keeps going in the background and returns a "
                            f"run_id; call {name(RUN_RESULT)} with it to follow the work and get the answer. "
                            "Several runs can work at the same time.",
             "inputSchema": self._send_schema(provider, capability)},
            {"name": name(RUN_RESULT),
             "description": f"Wait for a run started by {send} and return its answer. While it is still working, "
                            "return what the agent has done so far and any action it needs approval for. "
                            "Call it again until the run has finished.",
             "inputSchema": _RUN_RESULT_SCHEMA, "annotations": {"readOnlyHint": True}},
            {"name": name(RUN_LIST),
             "description": f"List the latest runs started by {send} with their run_id, state and session_id, "
                            "for example to find a run whose reply was lost.",
             "inputSchema": _RUN_LIST_SCHEMA, "annotations": {"readOnlyHint": True}},
            {"name": name(RUN_CANCEL),
             "description": f"Stop a run started by {send}. What the agent already did stays done.",
             "inputSchema": _RUN_CANCEL_SCHEMA},
        ]
        if self.approvals is not None and self.remote_approvals:
            tools.append({
                "name": name(APPROVAL_DECIDE),
                "description": "Answer an approval request of a running agent. The action runs on the user's "
                               "computer. Show the user the exact action and call this only with the decision they "
                               "made for it; never decide yourself. Then returns the run like "
                               f"{name(RUN_RESULT)}.",
                "inputSchema": _APPROVAL_SCHEMA,
                "annotations": {"readOnlyHint": False, "destructiveHint": True},
            })
        return tools

    @staticmethod
    def _send_schema(provider: ProviderCapabilities, capability: Capability) -> dict[str, Any]:
        schema = dict(capability.input_schema)
        resume = provider.get("session.resume")
        if resume is not None and resume.executable:
            schema["properties"] = {**schema.get("properties", {}), "session_id": _SESSION_ID}
        return schema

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
        run_tools = {RUN_RESULT: self._run_result, RUN_LIST: self._run_list,
                     RUN_CANCEL: self._run_cancel, APPROVAL_DECIDE: self._approval_decide}
        # Whoever may start a run may also follow and stop it.
        scope = f"{provider_id}:{'session.send' if capability_id in run_tools else capability_id}"
        if not self.authorizer(access_token, scope):
            raise GatewayAuthorizationError("token lacks required capability scope")
        if capability_id in run_tools:
            values = arguments.get("arguments")
            if not isinstance(values, Mapping):
                raise ValueError("arguments must be an object")
            return await run_tools[capability_id](provider_id, values)
        capability = self.registry.resolve(provider_id, capability_id, require_available=True)
        if not isinstance(arguments, Mapping):
            raise ValueError("tool arguments must be an object")
        request_id = arguments.get("request_id")
        if not isinstance(request_id, str) or not request_id.strip():
            raise ValueError("request_id is required")
        payload = arguments.get("arguments")
        if not isinstance(payload, Mapping):
            raise ValueError("arguments must be an object")
        _validate_schema(payload, capability.input_schema if capability_id != "session.send" else
                         self._send_schema(self.registry.get_provider(provider_id), capability))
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
            response["text"] = await self._run_text(run, response["result"])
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
        await self._wait(provider_id, request_id, task, self.max_wait_seconds)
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

    async def _wait(self, provider_id: str, request_id: str, task: asyncio.Task, seconds: float) -> None:
        """Until the run ends, needs an approval, or the time is up."""
        deadline = time.monotonic() + seconds
        await asyncio.wait({task}, timeout=0)  # Let a new run enter the ledger.
        while not task.done() and not self._pending(provider_id, request_id):
            left = deadline - time.monotonic()
            if left <= 0:
                return
            await asyncio.wait({task}, timeout=min(0.5, left))

    def _pending(self, provider_id: str, request_id: str) -> list[dict[str, Any]]:
        if self.approvals is None:
            return []
        # Antigravity's requests carry an ID of their own, not that of the run.
        return [item for item in self.approvals.pending() if item["provider"] == provider_id
                and (item["request_id"] == request_id or item["request_id"] not in self._runs)]

    def _find_run(self, provider_id: str, run_id: str) -> dict[str, Any]:
        try:
            run = self.bridge.store.get_run(run_id)
        except StoreError:
            run = None
        if run is None or run["provider"] != provider_id:
            raise ValueError("no such run")
        return run

    async def _run_result(self, provider_id: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        _validate_schema(arguments, _RUN_RESULT_SCHEMA)
        run = self._find_run(provider_id, arguments["run_id"])
        return await self._follow(run, min(
            self.max_wait_seconds, arguments.get("wait_seconds", self.max_wait_seconds)))

    async def _follow(self, run: dict[str, Any], seconds: float) -> dict[str, Any]:
        task = self._runs.get(run["request_id"])
        if task is not None:
            await self._wait(run["provider"], run["request_id"], task, seconds)
            run = self.bridge.store.get_run(run["run_id"])
        result = self._stored_result(run)
        return {"run": run, "duplicate": False, "result": result, "text": await self._run_text(run, result)}

    async def _run_cancel(self, provider_id: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        _validate_schema(arguments, _RUN_CANCEL_SCHEMA)
        run = self._find_run(provider_id, arguments["run_id"])
        if run["state"] in TERMINAL_STATES:
            return await self._follow(run, 0)
        progress = await self.bridge.adapters.progress(provider_id, run["request_id"])
        run = await self._cancel(provider_id, run["request_id"])
        if progress.get("session_id") and run["provider_session_id"] is None:
            run = {**run, "provider_session_id": progress["session_id"]}
        # The caller asked for this end, so it is not reported as an error.
        text = await self._run_text(run, self._stored_result(run))
        return {"run": {} if run["state"] == "cancelled" else run, "text": text}

    async def _run_list(self, provider_id: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        _validate_schema(arguments, _RUN_LIST_SCHEMA)
        lines = []
        for run in self.bridge.store.list_runs(provider_id):
            lines.append(f"{run['created_at'][:19]}Z run_id: {run['run_id']}, state: {run['state']}, "
                         f"session_id: {run['provider_session_id'] or '-'}")
        return {"run": {}, "text": "\n".join(lines) or "No runs yet."}

    async def _approval_decide(self, provider_id: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        if self.approvals is None or not self.remote_approvals:
            raise GatewayAuthorizationError("approvals are decided on the computer itself")
        _validate_schema(arguments, _APPROVAL_SCHEMA)
        pending = next((item for item in self.approvals.pending()
                        if item["approval_id"] == arguments["approval_id"] and item["provider"] == provider_id), None)
        if pending is None:
            raise ValueError("no such pending approval; it may have expired")
        # Clients show the arguments when they ask the user, so they must be true.
        if arguments["action"].strip() != _action(pending["details"]):
            raise ValueError("action does not match the requested action; copy it exactly")
        if not self.approvals.decide(pending["approval_id"], allow=arguments["allow"]):
            raise ValueError("no such pending approval; it may have expired")
        request_id = pending["request_id"]
        if request_id not in self._runs:
            active = [item for item in self.bridge.store.list_runs(provider_id) if item["request_id"] in self._runs]
            if not active:
                return {"run": {}, "text": "The decision was recorded."}
            request_id = active[0]["request_id"]
        return await self._follow(self.bridge.store.get_run_by_request_id(request_id), self.max_wait_seconds)

    def _stored_result(self, run: Mapping[str, Any]) -> dict[str, Any] | None:
        for event in self.bridge.store.get_events(run["run_id"]):
            if event["event_type"] == "adapter.result":
                return json.loads(event["payload_json"])
        return None

    async def _run_text(self, run: Mapping[str, Any], result: Mapping[str, Any] | None) -> str:
        """The tool result as the calling model reads it: the answer, then the run state."""
        run_id, state, provider_id = run["run_id"], run["state"], run["provider"]
        if state not in TERMINAL_STATES:
            return await self._progress_text(run)
        payload = result["payload"] if result is not None else {}
        lines = [str(payload["text"])] if payload.get("text") else []
        if payload.get("truncated"):
            lines.append("[The answer was cut off because it is too long.]")
        if state == "unknown":
            lines.append("[It is not known whether the agent finished. Check the outcome before sending the task again.]")
        elif state == "cancelled":
            lines.append("[The run was stopped. What it had already done stays done.]")
        elif state != "succeeded":
            lines.append(f"[The run {state}: {payload.get('error') or run.get('error_code') or 'no details'}]")
        session_id = run.get("provider_session_id") or (result or {}).get("provider_session_id")
        resume = self.registry.get_provider(provider_id).get("session.resume")
        if session_id and resume is not None and resume.executable:
            lines.append(f"[run_id: {run_id}, state: {state}, session_id: {session_id} "
                         f"(pass it to {_tool_name(provider_id, 'session.send')} to continue this conversation)]")
        else:
            lines.append(f"[run_id: {run_id}, state: {state}]")
        return "\n\n".join(lines)

    async def _progress_text(self, run: Mapping[str, Any]) -> str:
        run_id, provider_id = run["run_id"], run["provider"]
        lines = []
        activity = (await self.bridge.adapters.progress(provider_id, run["request_id"])).get("activity")
        if activity:
            lines.append("Latest activity:\n" + "\n".join(f"- {line}" for line in redact_sensitive(activity)))
        pending = self._pending(provider_id, run["request_id"])
        for item in pending:
            left = max(0, int(item["expires_at"] - time.time()))
            request = (f"The agent needs approval within {left} seconds (approval_id: {item['approval_id']}) "
                       f"for this action:\n{_action(item['details'])}")
            if self.remote_approvals:
                request += ("\nShow the user the exact action and ask whether to allow it. Then call "
                            f"{_tool_name(provider_id, APPROVAL_DECIDE)} with their decision.")
            else:
                request += "\nOnly the user can allow it, on the computer itself (approval-list, approval-decide)."
            lines.append(request)
        follow = _tool_name(provider_id, RUN_RESULT)
        lines.append(f"The agent is {'waiting' if pending else 'still working'} (run_id: {run_id}). "
                     + ("" if pending and self.remote_approvals else
                        f"Call {follow} with this run_id to wait for the answer. ")
                     + "Do not send the task again.")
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
        return await self._cancel(provider_id, request_id)

    async def _cancel(self, provider_id: str, request_id: str) -> dict[str, Any]:
        try:
            return await self.bridge.cancel(provider_id, request_id)
        finally:
            if self.approvals is not None:
                self.approvals.withdraw(provider_id, request_id)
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
