"""Minimal, fail-closed ACP stdio transport for the official `agy acp` server.

ACP is JSON-RPC over stdin/stdout. This module owns framing, request correlation,
timeouts and process cleanup; provider semantics stay in AntigravityACPAdapter.
"""
from __future__ import annotations

import asyncio
import json
import shutil
from typing import Any, Mapping

from ..adapter import AdapterError, AdapterEvent, AdapterHealth, AdapterRequest, AdapterResult
from ..capabilities import Capability, CapabilityStatus, ProviderCapabilities


class ACPProtocolError(AdapterError):
    pass


class ACPStdioClient:
    def __init__(self, command: str = "agy", *, args: tuple[str, ...] = ("acp",),
                 request_timeout: float = 30.0) -> None:
        self.command = command
        self.args = args
        self.request_timeout = request_timeout
        self.process: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task | None = None
        self._pending: dict[int, asyncio.Future] = {}
        self._notifications: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=2048)
        self._next_id = 0
        self._write_lock = asyncio.Lock()
        self._closed = False
        self.server_info: dict[str, Any] = {}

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
                "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}},
            })
            self.server_info = dict(response.get("agentInfo") or {})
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
                            future.set_exception(ACPProtocolError("ACP request failed: " + str(message["error"].get("code", "unknown"))))
                        else:
                            future.set_result(message.get("result") or {})
                elif "method" in message:
                    if "id" in message:
                        # No permission is ever auto-approved. Until an approval bridge
                        # exists, deny agent-originated requests and surface an event.
                        await self._write({"jsonrpc": "2.0", "id": message["id"],
                                           "result": {"outcome": "cancelled"}})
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
                 workspace: str = ".", request_timeout: float = 30.0) -> None:
        self.command, self.args, self.workspace = command, args, workspace
        self.request_timeout = request_timeout
        self.client: ACPStdioClient | None = None
        self._sessions: set[str] = set()
        self._active_sessions: dict[str, str] = {}
        self._event_seq = 0
        self._prompt_lock = asyncio.Lock()
        self._started = False
        self._version = "unknown"

    async def detect_capabilities(self) -> ProviderCapabilities:
        caps = tuple(Capability(
            capability_id=cid, title=title, status=CapabilityStatus.UNKNOWN,
            interface="acp-stdio",
            limitations=("ACP handshake and operation-specific behavioral verification required",),
            evidence=("official-agy-acp-interface",),
        ) for cid, title in (
            ("session.new", "Create session"), ("session.prompt", "Send prompt"),
            ("session.list", "List sessions"), ("session.load", "Load session"),
            ("session.fork", "Fork session"), ("session.cancel", "Cancel turn"),
            ("session.set_mode", "Set execution mode"), ("session.set_model", "Set model"),
            ("permission.request", "Native permission requests"), ("files.diff", "File diffs"),
            ("elicitation", "Interactive questions"), ("hooks", "Lifecycle hooks"),
        ))
        return ProviderCapabilities(self.provider_id, self._version, self.adapter_version,
                                    "acp-stdio", caps, diagnostics=("live ACP handshake required",))

    async def start(self) -> None:
        self.client = ACPStdioClient(self.command, args=self.args, request_timeout=self.request_timeout)
        info = await self.client.start()
        self._version = str(info.get("version") or info.get("name") or "connected")
        self._started = True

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
            cwd = str(Path(workspace_uri).expanduser().resolve())
            result = await client.request("session/new", {"cwd": cwd, "mcpServers": []})
            session_id = result.get("sessionId")
            if not isinstance(session_id, str):
                raise ACPProtocolError("session/new returned no sessionId")
            self._sessions.add(session_id)
            return AdapterResult(request.request_id, "completed", result, session_id)
        if request.operation == "session.list":
            result = await client.request("session/list", {})
            return AdapterResult(request.request_id, "completed", result)
        if request.operation == "session.load":
            session_id = request.payload.get("session_id")
            result = await client.request("session/load", {"sessionId": session_id, "mcpServers": []})
            self._sessions.add(str(session_id))
            return AdapterResult(request.request_id, "completed", result, str(session_id))
        if request.operation == "session.fork":
            session_id = request.payload.get("session_id")
            result = await client.request("session/fork", {"sessionId": session_id, "mcpServers": []})
            new_id = result.get("sessionId")
            if new_id:
                self._sessions.add(str(new_id))
            return AdapterResult(request.request_id, "completed", result, str(new_id) if new_id else None)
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
        self._event_seq = 0
        self._active_sessions[request.request_id] = session_id
        async def emit(event_type: str, payload: Mapping[str, Any]):
            self._event_seq += 1
            return AdapterEvent(f"agy-{request.request_id}-{self._event_seq}", self._event_seq, event_type, dict(payload))
        async def run_prompt():
            await client.request("session/prompt", {
                "sessionId": session_id, "prompt": [{"type": "text", "text": prompt}],
            })
        task = asyncio.create_task(run_prompt())
        try:
            while not task.done() or not client._notifications.empty():
                try:
                    message = await client.next_notification(timeout=0.2)
                except asyncio.TimeoutError:
                    continue
                params = message.get("params") or {}
                if params.get("sessionId") == session_id:
                    yield await emit(str(message.get("method")), params)
            await task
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
        return True

    async def health(self) -> AdapterHealth:
        alive = self.client is not None and self.client.process is not None and self.client.process.returncode is None
        return AdapterHealth("ready" if alive else "stopped", bool(alive), self._version)

    async def close(self) -> None:
        self._started = False
        if self.client is not None:
            await self.client.close()
            self.client = None
