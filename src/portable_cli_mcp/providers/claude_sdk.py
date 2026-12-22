"""Official Claude Agent SDK adapter.

The SDK is imported lazily so the portable runtime remains usable without Claude
installed. Only the SDK's public bidirectional client API is used.
"""
from __future__ import annotations

import asyncio
import importlib.metadata
import importlib.util
import math
import os
import re
from collections import deque
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from urllib.parse import urlsplit
from typing import Any, Mapping

from ..adapter import AdapterError, AdapterEvent, AdapterHealth, AdapterRequest, AdapterResult
from ..capabilities import Capability, CapabilityStatus, ProviderCapabilities
from .detection import identify_cli, resolve_command
from .send import SEND_INPUT_SCHEMA, SEND_LIMITATIONS, send_description, send_result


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


# Without it the SDK runs a bare model that lacks the CLI's tool guidance.
CLAUDE_CODE_PROMPT = {"type": "preset", "preset": "claude_code"}
# Long enough for a question to travel through a chat to a person and back.
DEFAULT_APPROVAL_SECONDS = 600.0
INTERRUPT_GRACE_SECONDS = 10.0
_MAX_ACTIVITY_CHARS = 200


def describe_tool_call(name: str, tool_input: Any) -> str:
    """One readable line: the command, file or query a tool call is about."""
    if isinstance(tool_input, Mapping):
        for key in ("command", "file_path", "notebook_path", "url", "query", "pattern", "description", "skill"):
            if isinstance(value := tool_input.get(key), str) and value:
                return f"{name}: {value}"
    return name


@dataclass
class _Run:
    session_id: str | None = None
    client: Any = None
    cancelled: bool = False
    stopper: asyncio.Task | None = None
    activity: deque[str] = field(default_factory=lambda: deque(maxlen=20))

    def note(self, block: Any, nested: bool) -> None:
        name, text = getattr(block, "name", None), getattr(block, "text", None)
        if isinstance(name, str):
            line = describe_tool_call(name, getattr(block, "input", None))
        elif isinstance(text, str) and text.strip():
            line = text
        else:
            return
        line = " ".join(line.split())
        if len(line) > _MAX_ACTIVITY_CHARS:
            line = line[:_MAX_ACTIVITY_CHARS] + "…"
        self.activity.append(("(subagent) " if nested else "") + line)


class ClaudeAgentSDKAdapter:
    provider_id = "claude"
    adapter_version = "0.3.0"

    def __init__(
        self, *, cwd: str | None = None, permission_mode: str | None = None,
        model: str | None = None, max_turns: int | None = None,
        hooks: Mapping[str, Any] | None = None,
        approval_broker: Any = None, approval_timeout: float = DEFAULT_APPROVAL_SECONDS,
        credential_broker: Any = None,
        allowed_tools: list[str] | None = None,
        disallowed_tools: list[str] | None = None,
        mcp_servers: Mapping[str, Any] | None = None,
        setting_sources: list[str] | None = None,
        system_prompt: str | None = None, add_dirs: list[str] | None = None,
        max_budget_usd: float | None = None, fallback_model: str | None = None,
        cli_path: str | None = None,
    ) -> None:
        # Anchored now: the SDK runs the CLI with `cwd`, not the portable root.
        self.cli_path = resolve_command(cli_path) if cli_path is not None else None
        self._cli_executable: str | None = self.cli_path
        self.cwd = cwd
        self.permission_mode = permission_mode
        self.model = model
        self.max_turns = max_turns
        self._hooks = dict(hooks or {})
        self._validate_hook_config(self._hooks)
        self.approval_broker = approval_broker
        self.credential_broker = credential_broker
        if isinstance(approval_timeout, bool) or not isinstance(approval_timeout, (int, float)) or not 1 <= approval_timeout <= 3600:
            raise ValueError("approval_timeout must be between 1 and 3600 seconds")
        self.approval_timeout = float(approval_timeout)
        self.allowed_tools = self._string_list(allowed_tools, "allowed_tools")
        self.disallowed_tools = self._string_list(disallowed_tools, "disallowed_tools")
        self.mcp_servers = self._validate_mcp_servers(mcp_servers if mcp_servers is not None else {})
        self.setting_sources = self._string_list(setting_sources, "setting_sources")
        self.system_prompt = system_prompt
        self.add_dirs = self._string_list(add_dirs, "add_dirs")
        self.max_budget_usd = max_budget_usd
        self.fallback_model = fallback_model
        if permission_mode not in (None, "default", "acceptEdits", "plan", "dontAsk", "auto"):
            raise ValueError("unsupported or unsafe permission mode")
        if max_budget_usd is not None:
            try:
                finite_budget = math.isfinite(float(max_budget_usd))
            except (OverflowError, TypeError, ValueError):
                finite_budget = False
            if (
                isinstance(max_budget_usd, bool)
                or not isinstance(max_budget_usd, (int, float))
                or not finite_budget or max_budget_usd <= 0
            ):
                raise ValueError("max_budget_usd must be a finite positive number")
        self._sdk: Any = None
        self._client: Any = None
        self._options_type: Any = None
        self._lock = asyncio.Lock()
        self._started = False
        self._version = "not-installed"
        self._session_id: str | None = None
        self._active_request: str | None = None
        self._runs: dict[str, _Run] = {}
        self._session_locks: dict[str, asyncio.Lock] = {}
        self._available_tools: list[str] = []

    @classmethod
    def _validate_hook_config(cls, hooks: Mapping[str, Any]) -> None:
        if not isinstance(hooks, Mapping):
            raise ValueError("hooks must be an object")
        for event, rules in hooks.items():
            if event != "PreToolUse" or not isinstance(rules, list):
                raise ValueError("only declarative PreToolUse deny hooks are supported")
            for rule in rules:
                if not isinstance(rule, Mapping):
                    raise ValueError("hook rule must be an object")
                matcher = rule.get("matcher")
                if matcher is not None and not isinstance(matcher, str):
                    raise ValueError("hook matcher must be a string or null")
                denied = cls._string_list(rule.get("deny_tools", []), "deny_tools")
                if not denied:
                    raise ValueError("PreToolUse deny hook requires at least one deny_tools entry")
                reason = rule.get("reason", "Blocked by portable CLI policy")
                if not isinstance(reason, str) or not reason:
                    raise ValueError("hook reason must be a non-empty string")

    @staticmethod
    def _string_list(value: Any, name: str) -> list[str]:
        if value is None:
            return []
        if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
            raise ValueError(f"{name} must be a list of non-empty strings")
        return list(value)

    @classmethod
    def _contains_portable_mcp_secret(cls, value: Any) -> bool:
        if isinstance(value, Mapping):
            for key, nested in value.items():
                normalized = re.sub(r"[^a-z0-9]", "", str(key).lower())
                # These are non-secret references/format controls used to look
                # up host-held credentials at connection time.
                if normalized in {"authref", "authheader", "authprefix"}:
                    continue
                if normalized in {"env", "headers"} or any(
                    marker in normalized
                    for marker in ("authorization", "token", "secret", "password", "apikey", "credential")
                ):
                    return True
                if cls._contains_portable_mcp_secret(nested):
                    return True
        elif isinstance(value, (list, tuple)):
            return any(cls._contains_portable_mcp_secret(item) for item in value)
        return False

    @classmethod
    def _validate_mcp_servers(cls, value: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(value, Mapping):
            raise ValueError("mcp_servers must be an object")
        result: dict[str, Any] = {}
        for name, config in value.items():
            if not isinstance(name, str) or not name or not isinstance(config, Mapping):
                raise ValueError("each MCP server needs a name and object configuration")
            if cls._contains_portable_mcp_secret(config):
                raise ValueError("MCP credentials must be supplied through a host credential provider, not worker config")
            kind = config.get("type")
            if kind is not None and kind not in ("http", "sse"):
                raise ValueError("MCP server type must be http or sse")
            if kind in ("http", "sse"):
                url = config.get("url")
                if not isinstance(url, str):
                    raise ValueError("remote MCP server requires a URL")
                parsed = urlsplit(url)
                if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
                    raise ValueError("remote MCP URL must be an HTTP(S) URL without embedded credentials")
            if "command" in config and not isinstance(config.get("command"), str):
                raise ValueError("MCP stdio command must be a string")
            auth_ref = config.get("auth_ref")
            if auth_ref is not None:
                if kind not in ("http", "sse") or not isinstance(auth_ref, str) or not auth_ref:
                    raise ValueError("auth_ref requires a remote HTTP/SSE MCP server and a non-empty reference")
                if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", auth_ref):
                    raise ValueError("MCP auth_ref must be a safe credential identifier")
                header = config.get("auth_header", "Authorization")
                prefix = config.get("auth_prefix", "Bearer ")
                if (
                    not isinstance(header, str)
                    or not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]{1,128}", header)
                    or not isinstance(prefix, str) or len(prefix) > 64
                    or any(ord(ch) < 32 or ord(ch) == 127 for ch in prefix)
                ):
                    raise ValueError("MCP auth header or prefix is invalid")
            elif "auth_header" in config or "auth_prefix" in config:
                raise ValueError("MCP auth_header and auth_prefix require auth_ref")
            result[name] = dict(config)
        return result

    def _resolved_mcp_servers(self) -> dict[str, Any]:
        resolved: dict[str, Any] = {}
        for name, config in self.mcp_servers.items():
            spec = dict(config)
            auth_ref = spec.pop("auth_ref", None)
            header = spec.pop("auth_header", "Authorization")
            prefix = spec.pop("auth_prefix", "Bearer ")
            if auth_ref is not None:
                broker = self.credential_broker
                if broker is None:
                    from ..security import HostCredentialBroker
                    broker = HostCredentialBroker()
                secret = broker.get("mcp", auth_ref)
                if (
                    not isinstance(secret, str) or not secret
                    or any(ord(ch) < 32 or ord(ch) == 127 for ch in secret)
                ):
                    raise AdapterError(f"host credential reference is unavailable or invalid for MCP server {name!r}")
                spec["headers"] = {header: prefix + secret}
            resolved[name] = spec
        return resolved

    async def _permission_callback(self, tool_name: str, input_data: dict[str, Any], context: Any,
                                   *, request_id: str | None = None):
        from claude_agent_sdk.types import PermissionResultAllow, PermissionResultDeny
        if self.approval_broker is None:
            return PermissionResultDeny(message="No approval broker is available; tool call denied")
        if tool_name == "AskUserQuestion":
            return PermissionResultDeny(message=(
                "Nobody can answer questions during this run. If you cannot go on without the answer, end your "
                "turn with the question; the caller can reply in this same conversation."))
        request_id = request_id or self._active_request or "claude-unbound"
        try:
            decision = await self.approval_broker.request(
                "claude", request_id,
                {"tool_name": tool_name, "tool_input": _plain(input_data),
                 "session_id": self._session_id, "context": _plain(context)},
                timeout=self.approval_timeout,
            )
        except (TimeoutError, Exception):
            return PermissionResultDeny(message="Approval was not received before expiry")
        if decision.get("allow") is True:
            return PermissionResultAllow(updated_input=input_data)
        return PermissionResultDeny(message="Tool call denied by operator")

    def _build_hooks(self) -> dict[str, list[Any]]:
        if not self._hooks:
            return {}
        from claude_agent_sdk import HookMatcher
        built: dict[str, list[Any]] = {}
        for event, rules in self._hooks.items():
            if event != "PreToolUse" or not isinstance(rules, list):
                raise ValueError("only declarative PreToolUse deny hooks are supported")
            for rule in rules:
                if not isinstance(rule, Mapping):
                    raise ValueError("hook rule must be an object")
                matcher = rule.get("matcher")
                deny_tools = self._string_list(rule.get("deny_tools", []), "deny_tools")
                if not deny_tools:
                    raise ValueError("PreToolUse deny hook requires at least one deny_tools entry")
                reason = rule.get("reason", "Blocked by portable CLI policy")
                if matcher is not None and not isinstance(matcher, str):
                    raise ValueError("hook matcher must be a string or null")
                if not isinstance(reason, str) or not reason:
                    raise ValueError("hook reason must be a non-empty string")
                async def callback(input_data, tool_use_id, context, denied=tuple(deny_tools), why=reason):
                    tool = input_data.get("tool_name")
                    if denied and tool not in denied:
                        return {}
                    return {"hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "deny",
                        "permissionDecisionReason": why,
                    }}
                built.setdefault(event, []).append(HookMatcher(matcher=matcher, hooks=[callback]))
        return built

    def _options_kwargs(self, *, resume: str | None = None, request_id: str | None = None) -> dict[str, Any]:
        options: dict[str, Any] = {}
        for key, value in (
            ("cwd", self.cwd), ("permission_mode", self.permission_mode),
            ("model", self.model), ("fallback_model", self.fallback_model),
            ("max_turns", self.max_turns), ("max_budget_usd", self.max_budget_usd),
            ("system_prompt", self.system_prompt or CLAUDE_CODE_PROMPT),
        ):
            if value is not None:
                options[key] = value
        if self._cli_executable is not None:
            # Run exactly the executable that detection identified.
            options["cli_path"] = self._cli_executable
        if self.allowed_tools:
            options["allowed_tools"] = self.allowed_tools
        if self.disallowed_tools:
            options["disallowed_tools"] = self.disallowed_tools
        if self.mcp_servers:
            # Resolve host-bound credentials only at connection time. Never persist
            # credential values in portable config, worker startup JSON, or events.
            options["mcp_servers"] = self._resolved_mcp_servers()
        # SDK >=0.2 loads ambient user/project settings when this is omitted.
        # An explicit empty list keeps a USB runtime isolated from host settings.
        options["setting_sources"] = self.setting_sources
        # Prevent machine/account MCP servers from being implicitly attached.
        options["strict_mcp_config"] = True
        if self.add_dirs:
            options["add_dirs"] = self.add_dirs
        # Always install the callback. Without a broker it returns PermissionResultDeny,
        # preventing the SDK from falling back to an unmediated interactive permission path.
        options["can_use_tool"] = (
            self._permission_callback if request_id is None
            else partial(self._permission_callback, request_id=request_id))
        if "wait_for_background_agents" in getattr(self._options_type, "__dataclass_fields__", {}):
            # Otherwise the CLI is stopped while subagents it started still work.
            options["wait_for_background_agents"] = True
        if self._hooks:
            options["hooks"] = self._build_hooks()
        if resume is not None:
            options["resume"] = resume
        return options

    def _cli_command(self) -> str:
        """Configured path first, then the SDK's own order: bundled CLI, then PATH."""
        if self.cli_path is not None:
            return self.cli_path
        spec = importlib.util.find_spec("claude_agent_sdk")
        if spec is not None and spec.origin:
            name = "claude.exe" if os.name == "nt" else "claude"
            bundled = Path(spec.origin).parent / "_bundled" / name
            if bundled.is_file():
                return str(bundled)
        # The SDK refuses npm's claude.cmd on Windows, so never identify it here.
        return "claude.exe" if os.name == "nt" else "claude"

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
        cli_version, fingerprint = "not-probed", ""
        if available:
            executable, cli_version, fingerprint = await asyncio.to_thread(
                identify_cli, self._cli_command(), {
                    "adapter": self.adapter_version, "sdk": self._version,
                    "model": self.model, "fallback_model": self.fallback_model,
                    "permission_mode": self.permission_mode, "max_turns": self.max_turns,
                    "max_budget_usd": self.max_budget_usd, "system_prompt": self.system_prompt,
                    "setting_sources": self.setting_sources,
                },
            )
            if executable is not None:
                self._cli_executable = executable
        caps = tuple(Capability(
            capability_id=cid, title=title, status=CapabilityStatus.UNKNOWN,
            interface="claude-agent-sdk",
            description=send_description("Claude Code") if cid == "session.send" else "",
            input_schema=SEND_INPUT_SCHEMA if cid == "session.send" else {},
            limitations=SEND_LIMITATIONS if cid == "session.send" else (
                "SDK import/connectivity does not prove operation-level parity; behavioral verification required",),
            evidence=("official-claude-agent-sdk-public-api",),
        ) for cid, title in (
            ("session.send", "Send prompt"), ("session.stream", "Stream messages"),
            ("session.cancel", "Interrupt active turn"), ("session.resume", "Resume session"),
            ("session.list", "List sessions"), ("session.info", "Read session metadata"),
            ("session.messages", "Read session transcript"), ("session.fork", "Fork session"),
            ("session.delete", "Delete session"), ("session.rename", "Rename session"),
            ("session.tag", "Tag session"), ("session.subagents", "List subagents"),
            ("session.subagent_messages", "Read subagent transcript"),
            ("permission.request", "Permission decisions"), ("hooks", "PreToolUse policy hooks"),
            ("tools.invoke", "Native tool execution"), ("mcp.connect", "MCP server connections"),
            ("mcp.status", "MCP server status"), ("mcp.toggle", "Enable or disable MCP server"),
            ("mcp.reconnect", "Reconnect MCP server"),
            ("session.set_permission_mode", "Change permission mode"),
            ("session.set_model", "Change model"), ("session.context_usage", "Read context usage"),
            ("session.rewind_files", "Rewind file changes"), ("session.stop_task", "Stop background task"),
            ("files.diff", "File changes and diffs"), ("terminal.io", "Terminal I/O"),
        ))
        return ProviderCapabilities(
            self.provider_id, self._version, self.adapter_version, "claude-agent-sdk", caps,
            diagnostics=(("sdk=present" if available else "sdk=missing"),
                         f"cli_version={cli_version}",
                         "capability_status=unknown_until_behavioral_verification"),
            environment_fingerprint=fingerprint,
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

    def _new_client(self):
        return self._client_type(options=self._options_type(**self._options_kwargs()))

    async def _disconnect(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            await client.disconnect()

    async def _connect(self):
        if not self._started:
            raise AdapterError("Claude Agent SDK adapter is not started")
        if self._client is None:
            self._client = self._new_client()
            await self._client.connect()
        return self._client

    async def invoke(self, request: AdapterRequest) -> AdapterResult:
        if request.operation in {
            "session.set_permission_mode", "session.set_model", "session.context_usage",
            "session.rewind_files", "session.stop_task", "mcp.status", "mcp.toggle",
            "mcp.reconnect",
        }:
            client = await self._connect()
            if request.operation == "session.set_permission_mode":
                mode = request.payload.get("mode")
                allowed = {"default", "acceptEdits", "plan", "dontAsk", "auto"}
                if mode not in allowed:
                    raise ValueError("unsupported or unsafe permission mode")
                await client.set_permission_mode(mode)
                self.permission_mode = mode
                return AdapterResult(request.request_id, "completed", {"permission_mode": mode})
            if request.operation == "session.set_model":
                model = request.payload.get("model")
                if model is not None and (not isinstance(model, str) or not model.strip()):
                    raise ValueError("model must be a non-empty string or null")
                await client.set_model(model)
                self.model = model
                return AdapterResult(request.request_id, "completed", {"model": model})
            if request.operation == "session.context_usage":
                value = await client.get_context_usage()
                return AdapterResult(request.request_id, "completed", {"context_usage": _plain(value)})
            if request.operation == "session.rewind_files":
                message_id = request.payload.get("user_message_id")
                if not isinstance(message_id, str) or not message_id:
                    raise ValueError("user_message_id is required")
                value = await client.rewind_files(message_id)
                return AdapterResult(request.request_id, "completed", {"rewound": True, "result": _plain(value)})
            if request.operation == "session.stop_task":
                task_id = request.payload.get("task_id")
                if not isinstance(task_id, str) or not task_id:
                    raise ValueError("task_id is required")
                await client.stop_task(task_id)
                return AdapterResult(request.request_id, "completed", {"stopped": True, "task_id": task_id})
            if request.operation == "mcp.status":
                value = await client.get_mcp_status()
                return AdapterResult(request.request_id, "completed", {"mcp_status": _plain(value)})
            if request.operation == "mcp.toggle":
                name, enabled = request.payload.get("server_name"), request.payload.get("enabled")
                if not isinstance(name, str) or not name or not isinstance(enabled, bool):
                    raise ValueError("server_name and boolean enabled are required")
                await client.toggle_mcp_server(name, enabled)
                return AdapterResult(request.request_id, "completed", {"server_name": name, "enabled": enabled})
            if request.operation == "mcp.reconnect":
                name = request.payload.get("server_name")
                if not isinstance(name, str) or not name:
                    raise ValueError("server_name is required")
                await client.reconnect_mcp_server(name)
                return AdapterResult(request.request_id, "completed", {"server_name": name, "reconnected": True})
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
            self._client = self._client_type(
                options=self._options_type(**self._options_kwargs(resume=session_id))
            )
            await self._client.connect()
            self._session_id = session_id
            return AdapterResult(request.request_id, "completed", {"resumed": True}, session_id)
        if request.operation != "session.send":
            raise AdapterError(f"Unsupported Claude SDK operation: {request.operation}")
        requested_session = request.session_id or request.payload.get("session_id")
        prompt = request.payload.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("prompt must be a non-empty string")
        if requested_session is not None and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}", str(requested_session)):
            raise ValueError("invalid session_id")
        run = _Run(session_id=requested_session)
        self._runs[request.request_id] = run
        try:
            # Two turns of one conversation cannot overlap; separate tasks can.
            async with self._session_lock(requested_session):
                return await self._send(request.request_id, prompt, run)
        finally:
            self._runs.pop(request.request_id, None)

    def _session_lock(self, session_id: str | None) -> asyncio.Lock:
        if session_id is None:
            return asyncio.Lock()
        return self._session_locks.setdefault(session_id, asyncio.Lock())

    async def _send(self, request_id: str, prompt: str, run: "_Run") -> AdapterResult:
        """One turn in a CLI process of its own, continuing `run.session_id` if set."""
        if not self._started:
            raise AdapterError("Claude Agent SDK adapter is not started")
        client = self._client_type(options=self._options_type(
            **self._options_kwargs(resume=run.session_id, request_id=request_id)))
        assistant_text: list[str] = []
        final: Any = None
        try:
            await client.connect()
            run.client = client
            if not run.cancelled:
                await client.query(prompt)
                async for message in client.receive_response():
                    sid = getattr(message, "session_id", None)
                    if sid:
                        run.session_id = str(sid)
                    if hasattr(message, "is_error") and hasattr(message, "num_turns"):
                        # With background agents there can be several; the last one counts.
                        final = message
                    elif isinstance(content := getattr(message, "content", None), list) and hasattr(message, "model"):
                        nested = getattr(message, "parent_tool_use_id", None) is not None
                        for block in content:
                            run.note(block, nested)
                            if not nested and isinstance(getattr(block, "text", None), str):
                                assistant_text.append(block.text)
        finally:
            run.client = None
            await client.disconnect()
        text = getattr(final, "result", None)
        if not isinstance(text, str):
            text = "\n".join(assistant_text)
        if run.cancelled:
            error = "cancelled"
        elif final is None:
            error = "no_result"
        elif final.is_error:
            error = str(getattr(final, "subtype", None) or "error")
            if error == "success":  # An API failure is reported as success + is_error.
                error = "api_error"
        else:
            error = None
        return send_result(
            request_id, text, run.session_id, error=error,
            details={"num_turns": getattr(final, "num_turns", None),
                     "total_cost_usd": getattr(final, "total_cost_usd", None)},
            usage=_plain(getattr(final, "usage", None)) or {},
        )

    async def progress(self, request_id: str) -> dict[str, Any]:
        """What a running `session.send` has done so far."""
        run = self._runs.get(request_id)
        return {} if run is None else {"session_id": run.session_id, "activity": list(run.activity)}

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
        run = self._runs.get(request_id)
        if run is not None:
            run.cancelled = True
            client = run.client
            if client is not None:
                await client.interrupt()
                # A turn that does not end by itself is ended with its process.
                run.stopper = asyncio.create_task(self._end_stuck_run(request_id, run, client))
            return True
        if self._client is None or self._active_request != request_id:
            return False
        await self._client.interrupt()
        return True

    async def _end_stuck_run(self, request_id: str, run: "_Run", client: Any) -> None:
        await asyncio.sleep(INTERRUPT_GRACE_SECONDS)
        if self._runs.get(request_id) is run and run.client is client:
            await client.disconnect()

    async def health(self) -> AdapterHealth:
        return AdapterHealth("ready" if self._started else "stopped", self._started, self._version)

    async def close(self) -> None:
        self._started = False
        clients = [run.client for run in self._runs.values() if run.client is not None]
        await asyncio.gather(*(item.disconnect() for item in clients), return_exceptions=True)
        client, self._client = self._client, None
        if client is not None:
            await client.disconnect()
        self._active_request = None
