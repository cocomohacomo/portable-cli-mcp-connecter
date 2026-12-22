"""Minimal, fail-closed ACP stdio transport for the official `agy acp` server.

ACP is JSON-RPC over stdin/stdout. This module owns framing, request correlation,
timeouts and process cleanup; provider semantics stay in AntigravityACPAdapter.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import shutil
import os
import re
import secrets
import hashlib
import tempfile
import signal
import subprocess
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Awaitable, Callable

from ..adapter import AdapterError, AdapterEvent, AdapterHealth, AdapterRequest, AdapterResult
from ..capabilities import Capability, CapabilityStatus, ProviderCapabilities
from .detection import identify_cli, resolve_command
from .send import SEND_INPUT_SCHEMA, SEND_LIMITATIONS, activity_line, send_description, send_result

# request_timeout bounds control messages; an agent turn may take far longer.
_MAX_TURN_SECONDS = 3600.0
_AUTH_REQUIRED = -32000
_SESSION_NOT_FOUND = -32002
# One message can carry a whole file; asyncio's default line limit is 64 KiB.
_MAX_MESSAGE_BYTES = 32 * 1024 * 1024
_CANCEL_GRACE_SECONDS = 10.0
_CLOSE_SECONDS = 5.0


@dataclass
class _Run:
    """What one `session.send` has done so far."""
    session_id: str | None = None
    cancelled: bool = False
    texts: list[str] = field(default_factory=lambda: [""])
    activity: deque[str] = field(default_factory=lambda: deque(maxlen=20))
    tool_calls: dict[str, dict[str, Any]] = field(default_factory=dict)
    ended: asyncio.Event = field(default_factory=asyncio.Event)

    def note(self, update: Mapping[str, Any]) -> None:
        kind = update.get("sessionUpdate")
        if kind == "agent_message_chunk":
            content = update.get("content")
            if isinstance(content, Mapping) and isinstance(content.get("text"), str):
                self.texts[-1] += content["text"]
        elif kind in ("tool_call", "tool_call_update") and isinstance(update.get("toolCallId"), str):
            known = self.tool_calls.setdefault(update["toolCallId"], {})
            before = _tool_call_line(known)
            known.update({key: value for key, value in update.items() if value is not None})
            if kind == "tool_call" and self.texts[-1].strip():
                self.activity.append(activity_line(self.texts[-1]))
                self.texts.append("")
            line = _tool_call_line(known)
            if line and line != before:
                self.activity.append(activity_line(line))

    def latest(self) -> list[str]:
        return [*self.activity, *([activity_line(self.texts[-1])] if self.texts[-1].strip() else [])]


def _tool_call_line(call: Mapping[str, Any]) -> str:
    title = call.get("title")
    return f"{call.get('kind') or 'tool'}: {title}" if isinstance(title, str) and title else ""


def _permission_details(call: Mapping[str, Any]) -> dict[str, Any]:
    """The tool call in the shape approvals are shown in: its real input, and what the agent says about it."""
    raw = call.get("rawInput")
    tool_input = dict(raw) if isinstance(raw, Mapping) else {} if raw is None else {"input": raw}
    for key in ("title", "locations", "content"):
        value = call.get(key)
        if value and key not in tool_input and value not in tool_input.values():
            tool_input[key] = value
    return {"tool_name": str(call.get("kind") or "tool"), "tool_input": tool_input}


class ACPProtocolError(AdapterError):
    def __init__(self, message: str, *, code: int | str | None = None) -> None:
        super().__init__(message)
        self.code = code


class ACPStdioClient:
    def __init__(self, command: str = "agy", *, args: tuple[str, ...] = ("acp",),
                 request_timeout: float = 30.0,
                 request_handler: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]] | None = None) -> None:
        self.command = command
        self.args = args
        self.request_timeout = request_timeout
        self.request_handler = request_handler
        self._server_request_tasks: set[asyncio.Task] = set()
        self._server_request_tasks_by_id: dict[Any, asyncio.Task] = {}
        self._server_request_methods: dict[Any, str] = {}
        self.process: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task | None = None
        self._pending: dict[int, asyncio.Future] = {}
        self._notifications: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=2048)
        self._next_id = 0
        self._write_lock = asyncio.Lock()
        self._closed = False
        self.server_info: dict[str, Any] = {}
        self.agent_capabilities: dict[str, Any] = {}

    async def start(self) -> dict[str, Any]:
        if self.process is not None:
            raise ACPProtocolError("ACP process already started")
        executable = shutil.which(self.command) or self.command
        self.process = await asyncio.create_subprocess_exec(
            executable, *self.args,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, limit=_MAX_MESSAGE_BYTES,
        )
        self._reader_task = asyncio.create_task(self._read_loop(), name="agy-acp-reader")
        try:
            response = await self.request("initialize", {
                "protocolVersion": 1,
                "clientInfo": {"name": "portable-cli-mcp-connecter", "version": "0.1.0"},
                "clientCapabilities": {"fs": {"readTextFile": True, "writeTextFile": True}, "terminal": True},
            })
            self.server_info = dict(response.get("agentInfo") or {})
            self.agent_capabilities = dict(response.get("agentCapabilities") or {})
            return response
        except BaseException:
            await self.close()
            raise

    async def _write(self, message: Mapping[str, Any]) -> None:
        if self.process is None or self.process.stdin is None or self.process.returncode is not None:
            raise ACPProtocolError("ACP process is not running")
        raw = (json.dumps(dict(message), ensure_ascii=False, separators=(",", ":")) + "\n").encode()
        async with self._write_lock:
            self.process.stdin.write(raw)
            await self.process.stdin.drain()

    async def request(self, method: str, params: Mapping[str, Any] | None = None,
                      *, timeout: float | None = None) -> dict[str, Any]:
        self._next_id += 1
        request_id = self._next_id
        future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            await self._write({"jsonrpc": "2.0", "id": request_id, "method": method, "params": dict(params or {})})
            result = await asyncio.wait_for(
                future, self.request_timeout if timeout is None else timeout
            )
            if not isinstance(result, dict):
                raise ACPProtocolError(f"Invalid ACP result for {method}")
            return result
        finally:
            self._pending.pop(request_id, None)

    async def notify(self, method: str, params: Mapping[str, Any] | None = None) -> None:
        await self._write({"jsonrpc": "2.0", "method": method, "params": dict(params or {})})

    async def _read_loop(self) -> None:
        assert self.process is not None and self.process.stdout is not None
        try:
            while line := await self.process.stdout.readline():
                try:
                    message = json.loads(line)
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                if not isinstance(message, dict):
                    continue
                if "id" in message and ("result" in message or "error" in message):
                    future = self._pending.get(message["id"])
                    if future is not None and not future.done():
                        if "error" in message:
                            future.set_exception(ACPProtocolError(
                                "ACP request failed: " + str(message["error"].get("code", "unknown")),
                                code=message["error"].get("code"),
                            ))
                        else:
                            future.set_result(message.get("result") or {})
                elif "method" in message:
                    if "id" in message:
                        task = asyncio.create_task(self._answer_server_request(message))
                        self._server_request_tasks.add(task)
                        self._server_request_tasks_by_id[message["id"]] = task
                        self._server_request_methods[message["id"]] = str(message.get("method", ""))
                        task.add_done_callback(
                            lambda done, request_id=message["id"]: self._server_request_done(request_id, done)
                        )
                        continue
                    if message.get("method") == "$/cancel_request":
                        request_id = (message.get("params") or {}).get("requestId")
                        await self._cancel_server_request(request_id)
                        continue
                    try:
                        self._notifications.put_nowait(message)
                    except asyncio.QueueFull:
                        raise ACPProtocolError("ACP notification queue overflow")
        except asyncio.CancelledError:
            raise
        except BaseException as exc:
            for future in tuple(self._pending.values()):
                if not future.done():
                    future.set_exception(ACPProtocolError("ACP reader terminated"))
        finally:
            for future in tuple(self._pending.values()):
                if not future.done():
                    future.set_exception(ACPProtocolError("ACP process closed"))

    async def _cancel_server_request(self, request_id: Any) -> bool:
        pending = self._server_request_tasks_by_id.get(request_id)
        if pending is None or pending.done():
            return False
        method = self._server_request_methods.get(request_id, "")
        pending.cancel()
        cancelled = {"action": "cancel"} if method == "elicitation/create" else {"outcome": {"outcome": "cancelled"}}
        try:
            await self._write({"jsonrpc": "2.0", "id": request_id, "result": cancelled})
        except Exception:
            return False
        return True

    def _server_request_done(self, request_id: Any, task: asyncio.Task) -> None:
        self._server_request_tasks.discard(task)
        if self._server_request_tasks_by_id.get(request_id) is task:
            self._server_request_tasks_by_id.pop(request_id, None)
            self._server_request_methods.pop(request_id, None)

    async def _answer_server_request(self, message: dict[str, Any]) -> None:
        request_id = message.get("id")
        method = str(message.get("method", ""))
        try:
            if self.request_handler is None:
                result = {"outcome": {"outcome": "cancelled"}}
            else:
                result = await self.request_handler(method, dict(message.get("params") or {}))
            await self._write({"jsonrpc": "2.0", "id": request_id, "result": result})
        except asyncio.CancelledError:
            raise
        except NotImplementedError:
            try:
                await self._write({"jsonrpc": "2.0", "id": request_id,
                                   "error": {"code": -32601, "message": "Unsupported ACP client method"}})
            except BaseException:
                pass
        except PermissionError:
            try:
                await self._write({"jsonrpc": "2.0", "id": request_id,
                                   "error": {"code": -32001, "message": "Client-side operation was not approved"}})
            except BaseException:
                pass
        except (ValueError, TypeError, FileNotFoundError):
            try:
                await self._write({"jsonrpc": "2.0", "id": request_id,
                                   "error": {"code": -32602, "message": "Invalid client request parameters"}})
            except BaseException:
                pass
        except Exception:
            try:
                await self._write({"jsonrpc": "2.0", "id": request_id,
                                   "error": {"code": -32603, "message": "Client-side operation failed"}})
            except BaseException:
                pass

    @property
    def alive(self) -> bool:
        return (self.process is not None and self.process.returncode is None
                and self._reader_task is not None and not self._reader_task.done())

    async def next_notification(self, timeout: float | None = None) -> dict[str, Any]:
        if timeout is None:
            return await self._notifications.get()
        return await asyncio.wait_for(self._notifications.get(), timeout)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        process = self.process
        if process is not None and process.returncode is None:
            if process.stdin is not None:
                process.stdin.close()
            try:
                await asyncio.wait_for(process.wait(), 3)
            except asyncio.TimeoutError:
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), 3)
                except asyncio.TimeoutError:
                    process.kill()
                    await process.wait()
        for task in tuple(self._server_request_tasks):
            task.cancel()
        if self._server_request_tasks:
            await asyncio.gather(*self._server_request_tasks, return_exceptions=True)
        if self._reader_task is not None:
            self._reader_task.cancel()
            try:
                await self._reader_task
            except asyncio.CancelledError:
                pass


class AntigravityACPAdapter:
    provider_id = "antigravity"
    adapter_version = "0.3.0"

    def __init__(self, *, command: str = "agy", args: tuple[str, ...] = ("acp",),
                 workspace: str = ".", request_timeout: float = 30.0,
                 approval_broker: Any | None = None, approval_timeout: float = 600.0) -> None:
        self.command, self.args = resolve_command(command), args
        # Absolute from here on: request paths are resolved inside the workspace,
        # so a relative setting such as "work" must not be applied twice.
        self._workspace_root = Path(workspace).expanduser().resolve()
        self.workspace = str(self._workspace_root)
        self.request_timeout = request_timeout
        self.approval_broker, self.approval_timeout = approval_broker, approval_timeout
        self.client: ACPStdioClient | None = None
        self._sessions: set[str] = set()
        self._active_sessions: dict[str, str] = {}
        self._event_seq = 0
        self._session_queues: dict[str, asyncio.Queue] = {}
        self._dispatcher_task: asyncio.Task | None = None
        self._started = False
        self._version = "unknown"
        self._agent_capabilities: dict[str, Any] = {}
        self._terminals: dict[str, dict[str, Any]] = {}
        self._active_prompt_tasks: dict[str, asyncio.Task] = {}
        self._runs: dict[str, _Run] = {}
        self._session_locks: dict[str, asyncio.Lock] = {}
        self._restart_lock = asyncio.Lock()

    async def detect_capabilities(self) -> ProviderCapabilities:
        _, cli_version, fingerprint = await asyncio.to_thread(
            identify_cli, self.command, {"adapter": self.adapter_version, "args": list(self.args)},
        )
        caps = tuple(Capability(
            capability_id=cid, title=title, status=CapabilityStatus.UNKNOWN,
            interface="acp-stdio",
            description=send_description("Antigravity") if cid == "session.send" else "",
            input_schema=SEND_INPUT_SCHEMA if cid == "session.send" else {},
            limitations=SEND_LIMITATIONS if cid == "session.send" else ("ACP handshake and operation-specific behavioral verification required",),
            evidence=("official-agy-acp-interface",),
        ) for cid, title in (
            ("session.send", "Send prompt"),
            ("session.new", "Create session"), ("session.prompt", "Send prompt"),
            ("session.list", "List sessions"), ("session.load", "Load session"),
            ("session.resume", "Resume session"), ("session.close", "Close session"),
            ("session.fork", "Fork session"), ("session.delete", "Delete session"),
            ("session.set_title", "Rename session"), ("session.cancel", "Cancel turn"),
            ("session.set_mode", "Set execution mode"), ("session.set_model", "Set model"),
            ("permission.request", "Native permission requests"), ("files.read", "Workspace file reads"),
            ("files.write", "Approved workspace file writes"), ("terminal.create", "Approved terminal execution"),
            ("terminal.output", "Terminal output"), ("terminal.cancel", "Terminate terminal process"),
            ("elicitation", "Form-based interactive questions"), ("hooks", "Lifecycle hooks"),
        ))
        return ProviderCapabilities(self.provider_id, self._version, self.adapter_version,
                                    "acp-stdio", caps,
                                    diagnostics=("live ACP handshake required", f"cli_version={cli_version}"),
                                    environment_fingerprint=fingerprint)

    async def start(self) -> None:
        self.client = ACPStdioClient(self.command, args=self.args, request_timeout=self.request_timeout,
                                     request_handler=self._handle_server_request)
        info = await self.client.start()
        self._started = True
        self._dispatcher_task = asyncio.create_task(self._dispatch_notifications(), name="agy-acp-dispatch")
        self._version = str(info.get("version") or info.get("name") or "connected")
        self._agent_capabilities = dict(self.client.agent_capabilities)
        self._started = True

    def _supports_session(self, capability: str) -> bool:
        session_caps = self._agent_capabilities.get("sessionCapabilities") or {}
        if not isinstance(session_caps, Mapping):
            return False
        return capability in session_caps and session_caps[capability] is not False

    def _workspace_path(self, value: Any, *, must_exist: bool) -> Path:
        if not isinstance(value, str) or not value:
            raise ValueError("path must be a non-empty string")
        candidate = Path(value).expanduser()
        if not candidate.is_absolute():
            candidate = self._workspace_root / candidate
        try:
            resolved = candidate.resolve(strict=must_exist)
        except OSError as exc:
            raise ValueError("ACP path could not be resolved") from exc
        try:
            resolved.relative_to(self._workspace_root)
        except ValueError as exc:
            raise ValueError("ACP file path escapes the configured workspace") from exc
        if candidate.is_symlink():
            raise ValueError("symbolic-link targets are not accepted for ACP file operations")
        return resolved

    async def _approved(self, request_id: str, details: dict[str, Any]) -> bool:
        if self.approval_broker is None:
            return False
        try:
            decision = await self.approval_broker.request(
                "antigravity", request_id, details, timeout=self.approval_timeout,
            )
        except Exception:
            return False
        return decision.get("allow") is True

    async def _read_text_file(self, params: dict[str, Any]) -> dict[str, Any]:
        path = self._workspace_path(params.get("path"), must_exist=True)
        if not path.is_file():
            raise ValueError("ACP read target must be a regular file")
        def read_bounded() -> str:
            with path.open("rb") as stream:
                raw = stream.read(4 * 1024 * 1024 + 1)
            if len(raw) > 4 * 1024 * 1024:
                raise ValueError("ACP read target exceeds the 4 MiB limit")
            return raw.decode("utf-8")
        # Bound the actual read, not only a racy pre-read stat() result.
        content = await asyncio.to_thread(read_bounded)
        line = params.get("line")
        limit = params.get("limit")
        if line is not None:
            if isinstance(line, bool) or not isinstance(line, int) or line < 1:
                raise ValueError("line must be a positive integer")
            lines = content.splitlines(keepends=True)
            start = line - 1
            if start >= len(lines):
                content = ""
            else:
                count = limit if isinstance(limit, int) and not isinstance(limit, bool) and limit > 0 else 1
                content = "".join(lines[start:start + count])
        elif limit is not None:
            if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
                raise ValueError("limit must be a positive integer")
            content = "".join(content.splitlines(keepends=True)[:limit])
        return {"content": content}

    async def _write_text_file(self, params: dict[str, Any]) -> dict[str, Any]:
        path = self._workspace_path(params.get("path"), must_exist=False)
        content = params.get("content")
        if not isinstance(content, str) or len(content.encode("utf-8")) > 2 * 1024 * 1024:
            raise ValueError("ACP write content must be text no larger than 2 MiB")
        if not path.parent.is_dir():
            raise ValueError("ACP write parent directory must already exist")
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        approval_id = self._run_of(params.get("sessionId"))[0] or "acp-write-" + secrets.token_urlsafe(12)
        if not await self._approved(approval_id, {
            "action": "filesystem.write", "path": str(path),
            "bytes": len(content.encode("utf-8")), "sha256": digest,
        }):
            raise PermissionError("ACP filesystem write was not approved")
        fd, temporary = tempfile.mkstemp(prefix=".pcmc-", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        finally:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass
        return {}

    @staticmethod
    def _approval_safe_argument(value: str) -> str:
        if re.search(r"(?i)(token|secret|password|api[_-]?key|authorization|credential)\s*:", value):
            return "[REDACTED]"
        value = re.sub(
            r"(?i)(--?[A-Za-z0-9_-]*(?:token|secret|password|api[_-]?key|authorization|credential)[A-Za-z0-9_-]*=)[^\s]+",
            r"\1[REDACTED]", value,
        )
        value = re.sub(
            r"(?i)(bearer\s+)[A-Za-z0-9._~+/-]+=*",
            r"\1[REDACTED]", value,
        )
        value = re.sub(
            r"(?i)(?:sk-ant-[A-Za-z0-9_-]{10,}|gh[pousr]_[A-Za-z0-9]{10,}|github_pat_[A-Za-z0-9_]{10,}|xox[baprs]-[A-Za-z0-9-]{10,})",
            "[REDACTED]", value,
        )
        return value

    @classmethod
    def _approval_safe_args(cls, args: list[str]) -> list[str]:
        safe: list[str] = []
        redact_next = False
        for argument in args:
            if redact_next:
                safe.append("[REDACTED]")
                redact_next = False
                continue
            if re.search(r"(?i)(token|secret|password|api[_-]?key|authorization|credential)", argument) and argument.startswith("-"):
                if "=" in argument:
                    key = argument.split("=", 1)[0]
                    safe.append(key + "=[REDACTED]")
                else:
                    safe.append(argument)
                    redact_next = True
                continue
            safe.append(cls._approval_safe_argument(argument))
        return safe

    async def _terminal_request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        terminal_id = params.get("terminalId")
        if method == "terminal/create":
            command, args = params.get("command"), params.get("args") or []
            if not isinstance(command, str) or not command or len(command) > 4096 or not isinstance(args, list) or len(args) > 64 or any(not isinstance(x, str) or len(x) > 8192 for x in args):
                raise ValueError("terminal command and bounded string args are required")
            if len(self._terminals) >= 8:
                raise ValueError("maximum concurrent ACP terminals reached")
            cwd = self._workspace_path(params.get("cwd", str(self._workspace_root)), must_exist=True)
            if not cwd.is_dir():
                raise ValueError("terminal cwd must be a workspace directory")
            env_items = params.get("env") or []
            if not isinstance(env_items, list) or len(env_items) > 64:
                raise ValueError("terminal env must be a list of at most 64 variables")
            env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "WINDIR", "HOME", "USERPROFILE", "TMP", "TEMP", "LANG", "LC_ALL", "TERM") if key in os.environ}
            for item in env_items:
                if not isinstance(item, dict) or not isinstance(item.get("name"), str) or not isinstance(item.get("value"), str):
                    raise ValueError("terminal env entries require name and value strings")
                name = item["name"]
                upper = name.upper()
                if (
                    len(name) > 128 or len(item["value"]) > 8192
                    or not name.replace("_", "").isalnum()
                    or any(part in upper for part in ("TOKEN", "SECRET", "PASSWORD", "API_KEY", "CREDENTIAL"))
                ):
                    raise ValueError("terminal env variable name or value is unsafe or oversized")
                if upper in {"PATH", "SYSTEMROOT", "WINDIR", "LD_PRELOAD", "DYLD_INSERT_LIBRARIES"}:
                    raise ValueError("terminal env cannot override protected variables")
                env[name] = item["value"]
            limit = params.get("outputByteLimit", 65536)
            if isinstance(limit, bool) or not isinstance(limit, int) or not 1024 <= limit <= 1_048_576:
                raise ValueError("outputByteLimit must be between 1024 and 1048576")
            approval_id = self._run_of(params.get("sessionId"))[0] or "acp-terminal-" + secrets.token_urlsafe(12)
            args_digest = hashlib.sha256(
                json.dumps(args, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            ).hexdigest()
            if not await self._approved(approval_id, {
                "action": "terminal.create",
                "command": self._approval_safe_argument(command),
                "args": self._approval_safe_args(args),
                "args_sha256": args_digest,
                "cwd": str(cwd), "environment_names": sorted(item["name"] for item in env_items),
            }):
                raise PermissionError("ACP terminal creation was not approved")
            creation: dict[str, Any] = {}
            if os.name == "nt":
                creation["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
            else:
                creation["start_new_session"] = True
            process = await asyncio.create_subprocess_exec(
                command, *args, cwd=str(cwd), env=env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                **creation,
            )
            terminal_id = secrets.token_urlsafe(18)
            terminal = {"process": process, "output": bytearray(), "limit": limit, "truncated": False}
            self._terminals[terminal_id] = terminal
            async def drain():
                assert process.stdout is not None
                while chunk := await process.stdout.read(8192):
                    remaining = limit - len(terminal["output"])
                    if remaining > 0:
                        terminal["output"].extend(chunk[:remaining])
                    if len(chunk) > remaining:
                        terminal["truncated"] = True
            terminal["drain_task"] = asyncio.create_task(drain())
            async def watchdog():
                try:
                    await asyncio.sleep(300)
                    await self._stop_terminal(terminal)
                except asyncio.CancelledError:
                    return
            terminal["watchdog_task"] = asyncio.create_task(watchdog())
            return {"terminalId": terminal_id}
        if not isinstance(terminal_id, str) or terminal_id not in self._terminals:
            raise ValueError("unknown terminalId")
        terminal = self._terminals[terminal_id]
        process = terminal["process"]
        if method == "terminal/output":
            return {"output": bytes(terminal["output"]).decode("utf-8", errors="replace"),
                    "truncated": terminal["truncated"],
                    "exitStatus": ({"exitCode": process.returncode} if process.returncode is not None else None)}
        if method == "terminal/wait_for_exit":
            try:
                await asyncio.wait_for(process.wait(), 300)
            except asyncio.TimeoutError:
                await self._stop_terminal(terminal)
                raise TimeoutError("terminal command exceeded 300 seconds")
            await terminal["drain_task"]
            return {"exitCode": process.returncode}
        if method == "terminal/kill":
            await self._stop_terminal(terminal)
            return {}
        if method == "terminal/release":
            await self._stop_terminal(terminal)
            self._terminals.pop(terminal_id, None)
            return {}
        raise ValueError("unsupported terminal method")

    async def _stop_terminal(self, terminal: dict[str, Any]) -> None:
        watchdog = terminal.get("watchdog_task")
        if watchdog is not None and watchdog is not asyncio.current_task() and not watchdog.done():
            watchdog.cancel()
        process = terminal["process"]
        if process.returncode is None:
            try:
                if os.name == "nt":
                    try:
                        process.send_signal(signal.CTRL_BREAK_EVENT)
                    except (OSError, ValueError):
                        process.terminate()
                else:
                    os.killpg(process.pid, signal.SIGTERM)
                await asyncio.wait_for(process.wait(), 2)
            except (asyncio.TimeoutError, ProcessLookupError, OSError):
                if os.name == "nt":
                    try:
                        killer = await asyncio.create_subprocess_exec(
                            "taskkill", "/PID", str(process.pid), "/T", "/F",
                            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                        )
                        await asyncio.wait_for(killer.wait(), 3)
                    except (OSError, asyncio.TimeoutError):
                        process.kill()
                else:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                if process.returncode is None:
                    await process.wait()
        task = terminal.get("drain_task")
        if task is not None and not task.done():
            await asyncio.gather(task, return_exceptions=True)

    async def _handle_server_request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "fs/read_text_file":
            return await self._read_text_file(params)
        if method == "fs/write_text_file":
            return await self._write_text_file(params)
        if method.startswith("terminal/"):
            if method not in {"terminal/create", "terminal/output", "terminal/wait_for_exit", "terminal/kill", "terminal/release"}:
                raise NotImplementedError(method)
            return await self._terminal_request(method, params)
        if method == "session/request_permission":
            cancelled = {"outcome": {"outcome": "cancelled"}}
            options = params.get("options") or []
            if self.approval_broker is None or not isinstance(options, list) or not options:
                return cancelled
            request_id, run = self._run_of(params.get("sessionId"))
            call = params.get("toolCall")
            call = dict(call) if isinstance(call, Mapping) else {}
            if run is not None and self.client is not None:
                # The request may name only the ID of a call that was described
                # just before it, in an update that is still being dispatched.
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self.client._notifications.join(), 2.0)
                call = {**run.tool_calls.get(str(call.get("toolCallId")), {}),
                        **{key: value for key, value in call.items() if value is not None}}
            allowed = await self._approved(
                request_id or "acp-permission-" + secrets.token_urlsafe(12),
                {**_permission_details(call), "session_id": params.get("sessionId")})
            if run is not None and run.cancelled:
                return cancelled
            # Only one-shot choices: a standing permission is the operator's own CLI setting.
            desired = "allow_once" if allowed else "reject_once"
            selected = next((item for item in options
                             if isinstance(item, dict) and item.get("kind") == desired), None)
            if selected is None:
                return cancelled
            return {"outcome": {"outcome": "selected", "optionId": selected.get("optionId")}}
        if method == "elicitation/create":
            if params.get("mode") != "form" or self.approval_broker is None:
                return {"action": "decline"}
            request_id = self._run_of(params.get("sessionId"))[0] or "acp-elicitation-" + secrets.token_urlsafe(12)
            try:
                decision = await self.approval_broker.request(
                    "antigravity", request_id,
                    {"action": "elicitation", "message": params.get("message"),
                     "requested_schema": params.get("requestedSchema")},
                    timeout=self.approval_timeout,
                )
            except Exception:
                return {"action": "decline"}
            content = decision.get("content")
            if decision.get("allow") is not True or not self._valid_form_content(
                params.get("requestedSchema"), content
            ):
                return {"action": "decline"}
            return {"action": "accept", "content": content}
        raise NotImplementedError(method)

    @staticmethod
    def _valid_form_content(schema: Any, content: Any) -> bool:
        if not isinstance(schema, dict) or not isinstance(content, dict):
            return False
        properties = schema.get("properties", {})
        required = schema.get("required", [])
        if not isinstance(properties, dict) or not isinstance(required, list):
            return False
        if any(key not in content for key in required):
            return False
        if schema.get("additionalProperties") is False and any(key not in properties for key in content):
            return False
        for key, value in content.items():
            spec = properties.get(key)
            if not isinstance(spec, dict):
                continue
            kind = spec.get("type")
            if kind == "string" and not isinstance(value, str):
                return False
            if kind == "boolean" and not isinstance(value, bool):
                return False
            if kind == "integer" and (isinstance(value, bool) or not isinstance(value, int)):
                return False
            if kind == "number" and (isinstance(value, bool) or not isinstance(value, (int, float))):
                return False
            if kind == "array" and not isinstance(value, list):
                return False
            if kind == "object" and not isinstance(value, dict):
                return False
            if "enum" in spec and value not in spec["enum"]:
                return False
        return True

    async def _dispatch_notifications(self) -> None:
        assert self.client is not None
        while self._started:
            message = await self.client.next_notification()
            try:
                params = message.get("params") or {}
                session_id = params.get("sessionId")
                if session_id not in self._active_sessions.values():
                    continue  # History replayed by session/load, or news between turns.
                _, run = self._run_of(session_id)
                update = params.get("update")
                if run is not None and isinstance(update, Mapping):
                    run.note(update)
                queue = self._session_queues.setdefault(session_id, asyncio.Queue(maxsize=1024))
                try:
                    queue.put_nowait(message)
                except asyncio.QueueFull:
                    raise ACPProtocolError("session notification queue overflow")
            finally:
                self.client._notifications.task_done()

    def _run_of(self, session_id: Any) -> tuple[str | None, _Run | None]:
        for request_id, active in self._active_sessions.items():
            if active == session_id:
                return request_id, self._runs.get(request_id)
        return None, None

    async def progress(self, request_id: str) -> dict[str, Any]:
        """What a running `session.send` has done so far."""
        run = self._runs.get(request_id)
        return {} if run is None else {"session_id": run.session_id, "activity": run.latest()}

    async def _require(self) -> ACPStdioClient:
        if not self._started or self.client is None:
            raise AdapterError("Antigravity ACP adapter is not started")
        return self.client

    async def _restart_if_ended(self) -> None:
        """One CLI process serves all sessions; if it ended, saved ones resume in a new one."""
        async with self._restart_lock:
            client = await self._require()
            if client.alive:
                return
            await self.close()
            self._sessions.clear()
            await self.start()

    async def _open_session(self, request_id: str, session_id: str | None) -> str:
        if session_id is None:
            return (await self.invoke(AdapterRequest(request_id, "session.new"))).provider_session_id
        if session_id not in self._sessions:
            operation = "session.resume" if self._supports_session("resume") else "session.load"
            await self.invoke(AdapterRequest(request_id, operation, {"session_id": session_id}))
        return session_id

    async def _close_session(self, session_id: str) -> bool:
        """Free a session; it stays saved, so every continuation takes the same way back in."""
        if self.client is None or not self._supports_session("close"):
            return False
        try:
            await self.client.request("session/close", {"sessionId": session_id}, timeout=_CLOSE_SECONDS)
        except Exception:
            return False
        self._sessions.discard(session_id)
        return True

    async def _send(self, request: AdapterRequest) -> AdapterResult:
        """Run one prompt, in a new session or continuing one, and return the agent's text."""
        prompt = request.payload.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("prompt must be a non-empty string")
        session_id = request.session_id or request.payload.get("session_id")
        if session_id is not None and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}", str(session_id)):
            raise ValueError("invalid session_id")
        run = _Run(session_id=session_id)
        self._runs[request.request_id] = run
        try:
            # Two turns of one conversation cannot overlap; separate tasks can.
            async with (asyncio.Lock() if session_id is None
                        else self._session_locks.setdefault(session_id, asyncio.Lock())):
                await self._restart_if_ended()
                return await self._run_turn(request.request_id, prompt, run)
        finally:
            self._runs.pop(request.request_id, None)
            run.ended.set()

    async def _run_turn(self, request_id: str, prompt: str, run: _Run) -> AdapterResult:
        stop_reason: Any = None
        opened = False
        try:
            run.session_id = await self._open_session(request_id, run.session_id)
            opened = True
            if run.cancelled:
                stop_reason = "cancelled"
            else:
                async for event in self.stream(AdapterRequest(
                    request_id, "session.prompt", {"prompt": prompt}, run.session_id,
                )):
                    if event.event_type == "session.completed":
                        stop_reason = event.payload.get("stop_reason")
        except ACPProtocolError as exc:
            known = {_AUTH_REQUIRED: "auth_required", _SESSION_NOT_FOUND: "session_not_found"}
            if exc.code not in known:
                raise
            return send_result(request_id, "", run.session_id, error=known[exc.code])
        finally:
            if opened:
                await self._close_session(run.session_id)
        # Refusals, limits and cancellation are not a completed answer.
        error = None if stop_reason == "end_turn" else str(stop_reason or "no_stop_reason")
        return send_result(
            request_id, "\n\n".join(text for text in run.texts if text), run.session_id, error=error,
            details={"stop_reason": stop_reason},
        )

    async def invoke(self, request: AdapterRequest) -> AdapterResult:
        client = await self._require()
        if request.operation == "session.send":
            return await self._send(request)
        if request.operation == "session.new":
            workspace_uri = request.payload.get("cwd", self.workspace)
            if not isinstance(workspace_uri, str):
                raise ValueError("cwd must be a string")
            # A session's cwd grants the ACP agent its effective workspace.
            # Apply the same confinement policy as filesystem and terminal
            # operations; resolving a path alone would allow arbitrary host
            # directories to be handed to the provider.
            cwd_path = self._workspace_path(workspace_uri, must_exist=True)
            if not cwd_path.is_dir():
                raise ValueError("ACP session cwd must be a workspace directory")
            cwd = str(cwd_path)
            result = await client.request("session/new", {"cwd": cwd, "mcpServers": []})
            session_id = result.get("sessionId")
            if not isinstance(session_id, str):
                raise ACPProtocolError("session/new returned no sessionId")
            self._sessions.add(session_id)
            return AdapterResult(request.request_id, "completed", result, session_id)
        if request.operation == "session.list":
            if not self._supports_session("list"):
                raise AdapterError("Antigravity ACP agent did not advertise session list support")
            result = await client.request("session/list", {})
            return AdapterResult(request.request_id, "completed", result)
        if request.operation == "session.load":
            if self._agent_capabilities.get("loadSession") is not True:
                raise AdapterError("Antigravity ACP agent did not advertise loadSession support")
            session_id = request.payload.get("session_id")
            if not isinstance(session_id, str) or not session_id:
                raise ValueError("session_id is required")
            result = await client.request("session/load", {
                "sessionId": session_id, "cwd": str(__import__("pathlib").Path(self.workspace).expanduser().resolve()),
                "mcpServers": [],
            })
            self._sessions.add(str(session_id))
            return AdapterResult(request.request_id, "completed", result, str(session_id))
        if request.operation == "session.fork":
            if not self._supports_session("fork"):
                raise AdapterError("Antigravity ACP agent did not advertise session fork support")
            session_id = request.session_id or request.payload.get("session_id")
            if not isinstance(session_id, str) or not session_id:
                raise ValueError("session_id is required")
            from pathlib import Path
            fork_params = {
                "sessionId": session_id,
                "cwd": str(Path(self.workspace).expanduser().resolve()),
                "mcpServers": [],
            }
            cursor_id = request.payload.get("cursor_id")
            if cursor_id is not None:
                if not isinstance(cursor_id, str) or not cursor_id:
                    raise ValueError("cursor_id must be a non-empty string")
                fork_params["cursorId"] = cursor_id
            result = await client.request("session/fork", fork_params)
            new_id = result.get("sessionId")
            if new_id:
                self._sessions.add(str(new_id))
            return AdapterResult(request.request_id, "completed", result, str(new_id) if new_id else None)
        if request.operation == "session.resume":
            if not self._supports_session("resume"):
                raise AdapterError("Antigravity ACP agent did not advertise session resume support")
            session_id = request.session_id or request.payload.get("session_id")
            if not isinstance(session_id, str) or not session_id:
                raise ValueError("session_id is required")
            from pathlib import Path
            result = await client.request("session/resume", {
                "sessionId": session_id,
                "cwd": str(Path(self.workspace).expanduser().resolve()),
                "mcpServers": [],
            })
            self._sessions.add(session_id)
            return AdapterResult(request.request_id, "completed", result, session_id)
        if request.operation == "session.delete":
            if not self._supports_session("delete"):
                raise AdapterError("Antigravity ACP agent did not advertise session delete support")
            session_id = request.session_id or request.payload.get("session_id")
            if not isinstance(session_id, str) or not session_id:
                raise ValueError("session_id is required")
            try:
                result = await client.request("session/delete", {"sessionId": session_id})
            except ACPProtocolError as exc:
                if exc.code != -32002:
                    raise
                result = {}
            self._sessions.discard(session_id)
            return AdapterResult(request.request_id, "completed", {"deleted": True, **result}, session_id)
        if request.operation == "session.set_title":
            if not self._supports_session("title"):
                raise AdapterError("Antigravity ACP agent did not advertise session title support")
            session_id = request.session_id or request.payload.get("session_id")
            title = request.payload.get("title")
            if not isinstance(session_id, str) or not session_id:
                raise ValueError("session_id is required")
            if not isinstance(title, str) or not title.strip():
                raise ValueError("title must be a non-empty string")
            result = await client.request("session/set_title", {
                "sessionId": session_id, "title": title.strip(),
            })
            return AdapterResult(request.request_id, "completed", result, session_id)
        if request.operation == "session.close":
            if not self._supports_session("close"):
                raise AdapterError("Antigravity ACP agent did not advertise session close support")
            session_id = request.session_id or request.payload.get("session_id")
            if not isinstance(session_id, str) or not session_id:
                raise ValueError("session_id is required")
            result = await client.request("session/close", {"sessionId": session_id})
            self._sessions.discard(session_id)
            return AdapterResult(request.request_id, "completed", result, session_id)
        if request.operation in {"session.set_mode", "session.set_model"}:
            session_id = request.session_id or request.payload.get("session_id")
            option = "mode" if request.operation.endswith("mode") else "model"
            method = "session/set_mode" if option == "mode" else "session/set_model"
            value = request.payload.get(option)
            wire_option = "modeId" if option == "mode" else "modelId"
            result = await client.request(method, {"sessionId": session_id, wire_option: value})
            return AdapterResult(request.request_id, "completed", result, session_id)
        raise AdapterError(f"Unsupported Antigravity ACP operation: {request.operation}")

    async def stream(self, request: AdapterRequest):
        client = await self._require()
        if request.operation != "session.prompt":
            raise AdapterError("Only session.prompt is streamable")
        session_id = request.session_id or request.payload.get("session_id")
        prompt = request.payload.get("prompt")
        if not isinstance(session_id, str) or not isinstance(prompt, str):
            raise ValueError("session_id and prompt are required")
        sequence = 0
        self._active_sessions[request.request_id] = session_id
        queue = self._session_queues.setdefault(session_id, asyncio.Queue(maxsize=1024))
        async def emit(event_type: str, payload: Mapping[str, Any]):
            nonlocal sequence
            sequence += 1
            return AdapterEvent(f"agy-{request.request_id}-{sequence}", sequence, event_type, dict(payload))
        async def run_prompt():
            return await client.request("session/prompt", {
                "sessionId": session_id, "prompt": [{"type": "text", "text": prompt}],
            }, timeout=_MAX_TURN_SECONDS)
        task = asyncio.create_task(run_prompt())
        self._active_prompt_tasks[request.request_id] = task
        try:
            while not task.done():
                try:
                    message = await asyncio.wait_for(queue.get(), 0.2)
                except asyncio.TimeoutError:
                    continue
                try:
                    yield await emit(str(message.get("method")), message.get("params") or {})
                finally:
                    queue.task_done()
            response = await task
            # The ACP reader sees notifications before the prompt response, but
            # the dispatcher runs independently. Join it before declaring completion.
            await asyncio.wait_for(client._notifications.join(), 2.0)
            while not queue.empty():
                message = queue.get_nowait()
                try:
                    yield await emit(str(message.get("method")), message.get("params") or {})
                finally:
                    queue.task_done()
            yield await emit("session.completed", {
                "session_id": session_id, "stop_reason": response.get("stopReason"),
            })
        finally:
            self._active_prompt_tasks.pop(request.request_id, None)
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            self._active_sessions.pop(request.request_id, None)
            self._session_queues.pop(session_id, None)

    async def cancel(self, request_id: str) -> bool:
        run = self._runs.get(request_id)
        if run is not None:
            return await self._cancel_run(request_id, run)
        session_id = self._active_sessions.get(request_id)
        if session_id is None or self.client is None:
            return False
        await self.client.notify("session/cancel", {"sessionId": session_id})
        task = self._active_prompt_tasks.get(request_id)
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        return False

    async def _cancel_run(self, request_id: str, run: _Run) -> bool:
        """True only once the turn has ended, by itself or with its session."""
        run.cancelled = True
        if request_id in self._active_sessions and self.client is not None:
            await self.client.notify("session/cancel", {"sessionId": run.session_id})
        try:
            await asyncio.wait_for(run.ended.wait(), _CANCEL_GRACE_SECONDS)
            return True
        except TimeoutError:
            pass
        stopped = run.session_id is not None and await self._close_session(run.session_id)
        task = self._active_prompt_tasks.get(request_id)
        if task is not None and not task.done():
            task.cancel()
        return stopped

    async def health(self) -> AdapterHealth:
        alive = (self.client is not None and self.client.process is not None
                 and self.client.process.returncode is None
                 and self._dispatcher_task is not None and not self._dispatcher_task.done())
        return AdapterHealth("ready" if alive else "stopped", bool(alive), self._version)

    async def close(self) -> None:
        self._started = False
        if self._dispatcher_task is not None:
            self._dispatcher_task.cancel()
            await asyncio.gather(self._dispatcher_task, return_exceptions=True)
            self._dispatcher_task = None
        if self.client is not None:
            await self.client.close()
            self.client = None
        for terminal in tuple(self._terminals.values()):
            await self._stop_terminal(terminal)
        self._terminals.clear()
        self._session_queues.clear()
        self._active_sessions.clear()
        self._active_prompt_tasks.clear()
