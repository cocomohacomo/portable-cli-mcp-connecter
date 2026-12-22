"""Minimal, fail-closed ACP stdio transport for the official `agy acp` server.

ACP is JSON-RPC over stdin/stdout. This module owns framing, request correlation,
timeouts and process cleanup; provider semantics stay in AntigravityACPAdapter.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any, Mapping, Awaitable, Callable

from ..adapter import AdapterError, AdapterEvent, AdapterHealth, AdapterRequest, AdapterResult
from ..capabilities import Capability, CapabilityStatus, ProviderCapabilities


class ACPProtocolError(AdapterError):
    def __init__(self, message: str, *, code: int | str | None = None) -> None:
        super().__init__(message)
        self.code = code


class ACPStdioClient:
    def __init__(self, command: str = "agy", *, args: tuple[str, ...] = ("acp",),
                 request_timeout: float = 30.0,
                 request_handler: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]] | None = None,
                 filesystem: bool = False) -> None:
        self.command = command
        self.args = args
        self.request_timeout = request_timeout
        self.request_handler = request_handler
        self.filesystem = filesystem
        self._server_request_tasks: set[asyncio.Task] = set()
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
            stderr=asyncio.subprocess.DEVNULL,
        )
        self._reader_task = asyncio.create_task(self._read_loop(), name="agy-acp-reader")
        try:
            response = await self.request("initialize", {
                "protocolVersion": 1,
                "clientInfo": {"name": "portable-cli-mcp-connecter", "version": "0.1.0"},
                "clientCapabilities": {"fs": {
                    "readTextFile": self.filesystem, "writeTextFile": self.filesystem,
                }},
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

    async def request(self, method: str, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        self._next_id += 1
        request_id = self._next_id
        future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            await self._write({"jsonrpc": "2.0", "id": request_id, "method": method, "params": dict(params or {})})
            result = await asyncio.wait_for(future, self.request_timeout)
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
                        task.add_done_callback(self._server_request_tasks.discard)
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

    async def _answer_server_request(self, message: dict[str, Any]) -> None:
        request_id = message.get("id")
        try:
            if self.request_handler is None:
                result = {"outcome": "cancelled"}
            else:
                result = await self.request_handler(str(message.get("method", "")),
                                                    dict(message.get("params") or {}))
            await self._write({"jsonrpc": "2.0", "id": request_id, "result": result})
        except ACPProtocolError as exc:
            try:
                await self._write({
                    "jsonrpc": "2.0", "id": request_id,
                    "error": {"code": exc.code if isinstance(exc.code, int) else -32001,
                              "message": "ACP client request denied"},
                })
            except BaseException:
                pass
        except BaseException:
            try:
                await self._write({"jsonrpc": "2.0", "id": request_id,
                                   "result": {"outcome": "cancelled"}})
            except BaseException:
                pass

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
    adapter_version = "0.1.0"

    def __init__(self, *, command: str = "agy", args: tuple[str, ...] = ("acp",),
                 workspace: str = ".", request_timeout: float = 30.0,
                 approval_broker: Any | None = None, approval_timeout: float = 120.0) -> None:
        self.command, self.args = command, args
        self.workspace = str(Path(workspace).expanduser().resolve())
        self.request_timeout = request_timeout
        self.approval_broker, self.approval_timeout = approval_broker, approval_timeout
        self.client: ACPStdioClient | None = None
        self._sessions: set[str] = set()
        self._session_roots: dict[str, Path] = {}
        self._active_sessions: dict[str, str] = {}
        self._event_seq = 0
        self._session_queues: dict[str, asyncio.Queue] = {}
        self._dispatcher_task: asyncio.Task | None = None
        self._started = False
        self._version = "unknown"
        self._agent_capabilities: dict[str, Any] = {}

    async def detect_capabilities(self) -> ProviderCapabilities:
        caps = tuple(Capability(
            capability_id=cid, title=title, status=CapabilityStatus.UNKNOWN,
            interface="acp-stdio",
            limitations=("ACP handshake and operation-specific behavioral verification required",),
            evidence=("official-agy-acp-interface",),
        ) for cid, title in (
            ("session.new", "Create session"), ("session.prompt", "Send prompt"),
            ("session.list", "List sessions"), ("session.load", "Load session"),
            ("session.resume", "Resume session"), ("session.close", "Close session"),
            ("session.fork", "Fork session"), ("session.delete", "Delete session"),
            ("session.set_title", "Rename session"), ("session.cancel", "Cancel turn"),
            ("session.set_mode", "Set execution mode"), ("session.set_model", "Set model"),
            ("permission.request", "Native permission requests"),
            ("files.read", "Read workspace files"), ("files.write", "Write workspace files"),
            ("files.diff", "File diffs"), ("terminal.create", "Create terminal sessions"),
            ("terminal.output", "Read terminal output"), ("terminal.wait", "Wait for terminal exit"),
            ("terminal.kill", "Terminate terminal sessions"),
            ("elicitation", "Interactive questions"), ("hooks", "Lifecycle hooks"),
        ))
        return ProviderCapabilities(self.provider_id, self._version, self.adapter_version,
                                    "acp-stdio", caps, diagnostics=("live ACP handshake required",))

    async def start(self) -> None:
        self.client = ACPStdioClient(self.command, args=self.args, request_timeout=self.request_timeout,
                                     request_handler=self._handle_server_request, filesystem=True)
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

    def _workspace_root(self, raw_path: Any) -> Path:
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise ValueError("ACP workspace path must be a non-empty absolute path")
        candidate = Path(raw_path).expanduser()
        if not candidate.is_absolute():
            raise ACPProtocolError("ACP paths must be absolute")
        root = Path(self.workspace).expanduser().resolve()
        resolved = candidate.resolve()
        try:
            resolved.relative_to(root)
        except ValueError as exc:
            raise ACPProtocolError("ACP workspace escapes the configured root") from exc
        if not resolved.is_dir():
            raise ACPProtocolError("ACP workspace directory does not exist")
        return resolved

    def _workspace_path(self, raw_path: Any, session_id: str) -> Path:
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise ValueError("ACP file path must be a non-empty absolute path")
        if session_id not in self._sessions:
            raise ACPProtocolError("ACP filesystem request references an unknown session")
        candidate = Path(raw_path).expanduser()
        if not candidate.is_absolute():
            raise ACPProtocolError("ACP paths must be absolute")
        root = self._session_roots.get(session_id, Path(self.workspace).expanduser().resolve())
        resolved = candidate.resolve()
        try:
            resolved.relative_to(root)
        except ValueError as exc:
            raise ACPProtocolError("ACP file path escapes the session workspace") from exc
        return resolved

    async def _handle_filesystem_request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        session_id = params.get("sessionId")
        if not isinstance(session_id, str) or not session_id:
            raise ACPProtocolError("ACP filesystem request requires a sessionId")
        path = self._workspace_path(params.get("path"), session_id)
        if method == "fs/read_text_file":
            if not path.is_file():
                raise ACPProtocolError("Requested workspace file does not exist")
            def read_bounded() -> str:
                with path.open("rb") as stream:
                    raw = stream.read(2 * 1024 * 1024 + 1)
                if len(raw) > 2 * 1024 * 1024:
                    raise ACPProtocolError("Requested workspace file exceeds the 2 MiB limit")
                return raw.decode("utf-8")
            content = await asyncio.to_thread(read_bounded)
            line = params.get("line")
            limit = params.get("limit")
            if line is not None or limit is not None:
                if line is not None and (isinstance(line, bool) or not isinstance(line, int) or line < 1):
                    raise ValueError("line must be a positive integer")
                if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 1):
                    raise ValueError("limit must be a positive integer")
                lines = content.splitlines(keepends=True)
                start = (line - 1) if line is not None else 0
                content = "".join(lines[start:start + limit if limit is not None else None])
            return {"content": content}
        if method == "fs/write_text_file":
            content = params.get("content")
            if not isinstance(content, str):
                raise ValueError("content must be a string")
            encoded = content.encode("utf-8")
            if len(encoded) > 2 * 1024 * 1024:
                raise ACPProtocolError("Workspace write exceeds the 2 MiB limit")
            if self.approval_broker is None:
                raise ACPProtocolError("Workspace writes require an explicit approval bridge", code=-32001)
            try:
                decision = await self.approval_broker.request(
                    "antigravity", str(params.get("sessionId") or "workspace"),
                    {"method": method, "path": str(path),
                     "content_sha256": hashlib.sha256(encoded).hexdigest(),
                     "content_bytes": len(encoded)},
                    timeout=self.approval_timeout,
                )
            except (TimeoutError, asyncio.TimeoutError) as exc:
                raise ACPProtocolError("Workspace write approval expired", code=-32001) from exc
            if decision.get("allow") is not True:
                raise ACPProtocolError("Workspace write was denied", code=-32001)
            path.parent.mkdir(parents=True, exist_ok=True)
            path = self._workspace_path(str(path))
            fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(encoded)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, path)
            except BaseException:
                try:
                    os.unlink(temporary)
                except FileNotFoundError:
                    pass
                raise
            return {}
        raise ACPProtocolError("Unsupported ACP filesystem request")

    async def _handle_server_request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method in {"fs/read_text_file", "fs/write_text_file"}:
            try:
                return await self._handle_filesystem_request(method, params)
            except (ValueError, OSError, UnicodeError, ACPProtocolError) as exc:
                raise ACPProtocolError("workspace filesystem request denied", code=-32001) from exc
        if self.approval_broker is None:
            return {"outcome": "cancelled"}
        decision = await self.approval_broker.request(
            "antigravity", str(params.get("sessionId") or "unknown"),
            {"method": method, "params": params}, timeout=self.approval_timeout,
        )
        options = params.get("options") or []
        desired = "allow_once" if decision.get("allow") else "reject_once"
        selected = next((item for item in options if item.get("kind") == desired), None)
        if selected is None:
            return {"outcome": "cancelled"}
        return {"outcome": "selected", "optionId": selected.get("optionId")}

    async def _dispatch_notifications(self) -> None:
        assert self.client is not None
        while self._started:
            message = await self.client.next_notification()
            try:
                params = message.get("params") or {}
                session_id = params.get("sessionId")
                if not isinstance(session_id, str):
                    continue
                queue = self._session_queues.setdefault(session_id, asyncio.Queue(maxsize=1024))
                try:
                    queue.put_nowait(message)
                except asyncio.QueueFull:
                    raise ACPProtocolError("session notification queue overflow")
            finally:
                self.client._notifications.task_done()

    async def _require(self) -> ACPStdioClient:
        if not self._started or self.client is None:
            raise AdapterError("Antigravity ACP adapter is not started")
        return self.client

    async def invoke(self, request: AdapterRequest) -> AdapterResult:
        client = await self._require()
        if request.operation == "session.new":
            workspace_uri = request.payload.get("cwd", self.workspace)
            if not isinstance(workspace_uri, str):
                raise ValueError("cwd must be a string")
            from pathlib import Path
            cwd = str(self._workspace_root(workspace_uri))
            result = await client.request("session/new", {"cwd": cwd, "mcpServers": []})
            session_id = result.get("sessionId")
            if not isinstance(session_id, str):
                raise ACPProtocolError("session/new returned no sessionId")
            self._sessions.add(session_id)
            self._session_roots[session_id] = Path(cwd)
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
            self._session_roots[str(session_id)] = Path(self.workspace).expanduser().resolve()
            return AdapterResult(request.request_id, "completed", result, str(session_id))
        if request.operation == "session.fork":
            if not self._supports_session("fork"):
                raise AdapterError("Antigravity ACP agent did not advertise session fork support")
            session_id = request.session_id or request.payload.get("session_id")
            if not isinstance(session_id, str) or not session_id:
                raise ValueError("session_id is required")
            from pathlib import Path
            session_root = self._session_roots.get(session_id, Path(self.workspace).expanduser().resolve())
            fork_params = {
                "sessionId": session_id,
                "cwd": str(session_root),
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
                self._session_roots[str(new_id)] = self._session_roots.get(
                    session_id, Path(self.workspace).expanduser().resolve()
                )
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
                "cwd": str(self._session_roots.get(session_id, Path(self.workspace).expanduser().resolve())),
                "mcpServers": [],
            })
            self._sessions.add(session_id)
            self._session_roots.setdefault(session_id, Path(self.workspace).expanduser().resolve())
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
            self._session_roots.pop(session_id, None)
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
            self._session_roots.pop(session_id, None)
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
            await client.request("session/prompt", {
                "sessionId": session_id, "prompt": [{"type": "text", "text": prompt}],
            })
        task = asyncio.create_task(run_prompt())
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
            await task
            # The ACP reader sees notifications before the prompt response, but
            # the dispatcher runs independently. Join it before declaring completion.
            await asyncio.wait_for(client._notifications.join(), 2.0)
            while not queue.empty():
                message = queue.get_nowait()
                try:
                    yield await emit(str(message.get("method")), message.get("params") or {})
                finally:
                    queue.task_done()
            yield await emit("session.completed", {"session_id": session_id})
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            self._active_sessions.pop(request.request_id, None)

    async def cancel(self, request_id: str) -> bool:
        session_id = self._active_sessions.get(request_id)
        if session_id is None or self.client is None:
            return False
        await self.client.notify("session/cancel", {"sessionId": session_id})
        return False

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
        self._session_queues.clear()
        self._active_sessions.clear()
        self._sessions.clear()
        self._session_roots.clear()
