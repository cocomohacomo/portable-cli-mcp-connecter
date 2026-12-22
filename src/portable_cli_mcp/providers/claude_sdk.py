"""Official Claude Agent SDK adapter.

The SDK is imported lazily so the portable runtime remains usable without Claude
installed. Only the SDK's public bidirectional client API is used.
"""
from __future__ import annotations

import asyncio
import importlib.metadata
import importlib.util
from typing import Any, Mapping

from ..adapter import AdapterError, AdapterEvent, AdapterHealth, AdapterRequest, AdapterResult
from ..capabilities import Capability, CapabilityStatus, ProviderCapabilities


def _plain(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Mapping):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if hasattr(value, "model_dump"):
        return _plain(value.model_dump(mode="json"))
    if hasattr(value, "__dict__"):
        return {k: _plain(v) for k, v in vars(value).items() if not k.startswith("_")}
    return str(value)


class ClaudeAgentSDKAdapter:
    provider_id = "claude"
    adapter_version = "0.1.0"

    def __init__(self, *, cwd: str | None = None, permission_mode: str | None = None,
                 model: str | None = None, max_turns: int | None = None,
                 hooks: Mapping[str, Any] | None = None,
                 approval_broker: Any | None = None, approval_timeout: float = 120.0,
                 allowed_tools: list[str] | None = None,
                 disallowed_tools: list[str] | None = None,
                 mcp_servers: Mapping[str, Any] | None = None,
                 setting_sources: list[str] | None = None,
                 strict_mcp_config: bool = True) -> None:
        self.cwd = cwd
        self.permission_mode = permission_mode
        self.model = model
        self.max_turns = max_turns
        self._hooks = dict(hooks or {})
        self.approval_broker = approval_broker
        self.approval_timeout = approval_timeout
        self.allowed_tools = list(allowed_tools or [])
        self.disallowed_tools = list(disallowed_tools or [])
        self.mcp_servers = dict(mcp_servers or {})
        self.setting_sources = list(setting_sources) if setting_sources is not None else []
        self.strict_mcp_config = bool(strict_mcp_config)
        self._sdk: Any = None
        self._client: Any = None
        self._lock = asyncio.Lock()
        self._started = False
        self._version = "not-installed"
        self._session_id: str | None = None
        self._active_request: str | None = None

    async def detect_capabilities(self) -> ProviderCapabilities:
        try:
            available = importlib.util.find_spec("claude_agent_sdk") is not None
        except (ImportError, ValueError):
            available = False
        if available:
            try:
                self._version = importlib.metadata.version("claude-agent-sdk")
            except importlib.metadata.PackageNotFoundError:
                self._version = "installed-version-unknown"
        caps = tuple(Capability(
            capability_id=cid, title=title, status=CapabilityStatus.UNKNOWN,
            interface="claude-agent-sdk",
            limitations=("SDK import/connectivity does not prove operation-level parity; behavioral verification required",),
            evidence=("official-claude-agent-sdk-public-api",),
        ) for cid, title in (
            ("session.send", "Send prompt"), ("session.stream", "Stream messages"),
            ("session.cancel", "Interrupt active turn"), ("session.resume", "Resume session"),
            ("session.list", "List sessions"), ("session.info", "Read session metadata"),
            ("session.messages", "Read session transcript"), ("session.fork", "Fork session"),
            ("session.delete", "Delete session"), ("session.rename", "Rename session"),
            ("session.tag", "Tag session"), ("session.subagents", "List subagents"),
            ("session.subagent_messages", "Read subagent transcript"),
            ("permission.request", "Permission decisions"), ("hooks", "Lifecycle hooks"),
            ("tools.invoke", "Native tool execution"), ("mcp.connect", "MCP server connections"),
            ("files.diff", "File changes and diffs"), ("terminal.io", "Terminal I/O"),
        ))
        return ProviderCapabilities(
            self.provider_id, self._version, self.adapter_version, "claude-agent-sdk", caps,
            diagnostics=(("sdk=present" if available else "sdk=missing"),
                         "capability_status=unknown_until_behavioral_verification"),
        )

    async def start(self) -> None:
        try:
            import claude_agent_sdk
            from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient
        except ImportError as exc:
            raise AdapterError("claude-agent-sdk is not installed") from exc
        self._sdk = claude_agent_sdk
        self._options_type = ClaudeAgentOptions
        self._client_type = ClaudeSDKClient
        self._started = True

    async def _permission_callback(self, tool_name: str, input_data: dict[str, Any], context: Any):
        from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny
        if self.approval_broker is None:
            return PermissionResultDeny(message="No approval bridge is configured")
        request_id = self._active_request or self._session_id or "claude"
        try:
            decision = await self.approval_broker.request(
                "claude", request_id,
                {"tool_name": tool_name, "input": _plain(input_data),
                 "suggestions": _plain(getattr(context, "suggestions", ()))},
                timeout=self.approval_timeout,
            )
        except (TimeoutError, asyncio.TimeoutError):
            return PermissionResultDeny(message="Approval expired or was not received")
        if decision.get("allow") is True:
            return PermissionResultAllow()
        return PermissionResultDeny(message="Tool call denied by the approval bridge")

    def _build_options(self, *, resume: str | None = None):
        options: dict[str, Any] = {
            "setting_sources": self.setting_sources,
            "strict_mcp_config": self.strict_mcp_config,
        }
        if self.cwd is not None:
            options["cwd"] = self.cwd
        if self.permission_mode is not None:
            options["permission_mode"] = self.permission_mode
        elif self.approval_broker is not None:
            options["permission_mode"] = "default"
        if self.model is not None:
            options["model"] = self.model
        if self.max_turns is not None:
            options["max_turns"] = self.max_turns
        if self._hooks:
            options["hooks"] = self._hooks
        if self.allowed_tools:
            options["allowed_tools"] = self.allowed_tools
        if self.disallowed_tools:
            options["disallowed_tools"] = self.disallowed_tools
        if self.mcp_servers:
            options["mcp_servers"] = self.mcp_servers
        if self.approval_broker is not None:
            options["can_use_tool"] = self._permission_callback
        if resume is not None:
            options["resume"] = resume
        return self._options_type(**options)

    def _new_client(self):
        return self._client_type(options=self._build_options())

    async def _connect(self):
        if not self._started:
            raise AdapterError("Claude Agent SDK adapter is not started")
        if self._client is None:
            self._client = self._new_client()
            await self._client.connect()
        return self._client

    async def invoke(self, request: AdapterRequest) -> AdapterResult:
        if request.operation in {
            "session.info", "session.messages", "session.delete",
            "session.rename", "session.tag", "session.subagents",
            "session.subagent_messages",
        }:
            if not self._started or self._sdk is None:
                raise AdapterError("Claude Agent SDK adapter is not started")
            session_id = request.session_id or request.payload.get("session_id")
            if not isinstance(session_id, str) or not session_id:
                raise ValueError("session_id is required")
            directory = request.payload.get("directory", self.cwd)
            if directory is not None and not isinstance(directory, str):
                raise ValueError("directory must be a string or null")
            limit = request.payload.get("limit")
            offset = request.payload.get("offset", 0)
            if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 0):
                raise ValueError("limit must be a non-negative integer")
            if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
                raise ValueError("offset must be a non-negative integer")
            if request.operation == "session.info":
                value = await asyncio.to_thread(self._sdk.get_session_info, session_id, directory=directory)
                return AdapterResult(request.request_id, "completed", {"session": _plain(value)})
            if request.operation == "session.messages":
                value = await asyncio.to_thread(
                    self._sdk.get_session_messages, session_id,
                    directory=directory, limit=limit, offset=offset,
                )
                return AdapterResult(request.request_id, "completed", {
                    "session_id": session_id, "messages": [_plain(item) for item in value],
                    "limit": limit, "offset": offset,
                })
            if request.operation == "session.delete":
                await asyncio.to_thread(self._sdk.delete_session, session_id, directory=directory)
                return AdapterResult(request.request_id, "completed", {"deleted": True, "session_id": session_id})
            if request.operation == "session.rename":
                title = request.payload.get("title")
                if not isinstance(title, str) or not title.strip():
                    raise ValueError("title must be a non-empty string")
                await asyncio.to_thread(self._sdk.rename_session, session_id, title, directory=directory)
                return AdapterResult(request.request_id, "completed", {"renamed": True, "session_id": session_id, "title": title.strip()})
            if request.operation == "session.tag":
                tag = request.payload.get("tag")
                if tag is not None and not isinstance(tag, str):
                    raise ValueError("tag must be a string or null")
                await asyncio.to_thread(self._sdk.tag_session, session_id, tag, directory=directory)
                return AdapterResult(request.request_id, "completed", {"tagged": True, "session_id": session_id, "tag": tag})
            if request.operation == "session.subagents":
                value = await asyncio.to_thread(self._sdk.list_subagents, session_id, directory=directory)
                return AdapterResult(request.request_id, "completed", {"session_id": session_id, "agent_ids": list(value)})
            agent_id = request.payload.get("agent_id")
            if not isinstance(agent_id, str) or not agent_id:
                raise ValueError("agent_id is required")
            value = await asyncio.to_thread(
                self._sdk.get_subagent_messages, session_id, agent_id,
                directory=directory, limit=limit, offset=offset,
            )
            return AdapterResult(request.request_id, "completed", {
                "session_id": session_id, "agent_id": agent_id,
                "messages": [_plain(item) for item in value],
                "limit": limit, "offset": offset,
            })
        if request.operation == "session.list":
            if not self._started or self._sdk is None:
                raise AdapterError("Claude Agent SDK adapter is not started")
            limit = request.payload.get("limit")
            offset = request.payload.get("offset", 0)
            include_worktrees = request.payload.get("include_worktrees", True)
            if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 0):
                raise ValueError("limit must be a non-negative integer")
            if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
                raise ValueError("offset must be a non-negative integer")
            if not isinstance(include_worktrees, bool):
                raise ValueError("include_worktrees must be a boolean")
            directory = request.payload.get("directory", self.cwd)
            if directory is not None and not isinstance(directory, str):
                raise ValueError("directory must be a string or null")
            sessions = await asyncio.to_thread(
                self._sdk.list_sessions,
                directory=directory,
                limit=limit,
                offset=offset,
                include_worktrees=include_worktrees,
            )
            return AdapterResult(
                request.request_id, "completed",
                {"sessions": [_plain(item) for item in sessions],
                 "limit": limit, "offset": offset},
            )
        if request.operation == "session.fork":
            if not self._started or self._sdk is None:
                raise AdapterError("Claude Agent SDK adapter is not started")
            session_id = request.session_id or request.payload.get("session_id")
            if not isinstance(session_id, str) or not session_id:
                raise ValueError("session_id is required")
            up_to_message_id = request.payload.get("up_to_message_id")
            title = request.payload.get("title")
            if up_to_message_id is not None and not isinstance(up_to_message_id, str):
                raise ValueError("up_to_message_id must be a string")
            if title is not None and not isinstance(title, str):
                raise ValueError("title must be a string")
            directory = request.payload.get("directory", self.cwd)
            if directory is not None and not isinstance(directory, str):
                raise ValueError("directory must be a string or null")
            forked = await asyncio.to_thread(
                self._sdk.fork_session,
                session_id,
                directory=directory,
                up_to_message_id=up_to_message_id,
                title=title,
            )
            forked_id = getattr(forked, "session_id", None)
            if not isinstance(forked_id, str) or not forked_id:
                raise AdapterError("Claude SDK fork_session returned no session_id")
            return AdapterResult(
                request.request_id, "completed",
                {"forked": True, "source_session_id": session_id,
                 "session_id": forked_id},
                forked_id,
            )
        if request.operation == "session.resume":
            session_id = request.session_id or request.payload.get("session_id")
            if not isinstance(session_id, str) or not session_id:
                raise ValueError("session_id is required")
            old, self._client = self._client, None
            if old is not None:
                await old.disconnect()
            self._client = self._client_type(options=self._build_options(resume=session_id))
            await self._client.connect()
            self._session_id = session_id
            return AdapterResult(request.request_id, "completed", {"resumed": True}, session_id)
        if request.operation != "session.send":
            raise AdapterError(f"Unsupported Claude SDK operation: {request.operation}")
        requested_session = request.session_id or request.payload.get("session_id")
        if requested_session and requested_session != self._session_id:
            await self.invoke(AdapterRequest(request.request_id, "session.resume",
                                              {"session_id": requested_session}, requested_session))
        prompt = request.payload.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("prompt must be a non-empty string")
        async with self._lock:
            client = await self._connect()
            self._active_request = request.request_id
            try:
                await client.query(prompt)
                messages = []
                async for message in client.receive_response():
                    plain = _plain(message)
                    messages.append(plain)
                    sid = getattr(message, "session_id", None)
                    if sid:
                        self._session_id = str(sid)
                return AdapterResult(request.request_id, "completed",
                                     {"messages": messages}, self._session_id)
            finally:
                self._active_request = None

    async def stream(self, request: AdapterRequest):
        if request.operation != "session.stream":
            raise AdapterError(f"Unsupported Claude SDK stream operation: {request.operation}")
        prompt = request.payload.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("prompt must be a non-empty string")
        async with self._lock:
            client = await self._connect()
            self._active_request = request.request_id
            sequence = 0
            try:
                await client.query(prompt)
                async for message in client.receive_response():
                    sequence += 1
                    sid = getattr(message, "session_id", None)
                    if sid:
                        self._session_id = str(sid)
                    yield AdapterEvent(
                        event_id=f"claude-{request.request_id}-{sequence}",
                        sequence=sequence,
                        event_type=type(message).__name__,
                        payload={"message": _plain(message)},
                    )
            finally:
                self._active_request = None

    async def cancel(self, request_id: str) -> bool:
        if self._client is None or self._active_request != request_id:
            return False
        await self._client.interrupt()
        return True

    async def health(self) -> AdapterHealth:
        return AdapterHealth("ready" if self._started else "stopped", self._started, self._version)

    async def close(self) -> None:
        self._started = False
        client, self._client = self._client, None
        if client is not None:
            await client.disconnect()
        self._active_request = None
