"""Async subprocess supervisor with bounded restart and guardian-backed shutdown."""

from __future__ import annotations

import asyncio
import json
import os
import random
import signal
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping


@dataclass(frozen=True)
class ChildSpec:
    name: str
    argv: tuple[str, ...]
    cwd: Path | None = None
    env: Mapping[str, str] = field(default_factory=dict)
    max_restarts: int = 3
    backoff_base_seconds: float = 0.5
    backoff_max_seconds: float = 15.0
    startup_payload: Mapping[str, Any] | None = None
    startup_timeout_seconds: float = 30.0

    def validate(self) -> None:
        if not self.name or not self.argv or any(not part for part in self.argv):
            raise ValueError("child name and argv must be non-empty")
        if self.max_restarts < 0 or self.max_restarts > 100:
            raise ValueError("max_restarts must be between 0 and 100")
        if self.backoff_base_seconds <= 0 or self.backoff_max_seconds < self.backoff_base_seconds:
            raise ValueError("invalid restart backoff")
        if any(not isinstance(k, str) or not isinstance(v, str) for k, v in self.env.items()):
            raise ValueError("child environment must contain string pairs")
        if not 1 <= self.startup_timeout_seconds <= 300:
            raise ValueError("startup_timeout_seconds must be between 1 and 300")
        if self.startup_payload is not None and not isinstance(self.startup_payload, Mapping):
            raise ValueError("startup_payload must be a mapping")


@dataclass
class ChildStatus:
    name: str
    state: str = "stopped"
    pid: int | None = None
    restart_count: int = 0
    last_exit_code: int | None = None
    last_error: str | None = None
    worker: dict[str, Any] | None = None


class Supervisor:
    """Supervise configured local processes; never invoke a shell.

    Each adapter is owned by a guardian process. If this supervisor crashes,
    the guardian observes stdin EOF and terminates the adapter process group.
    """

    def __init__(self, specs: list[ChildSpec], shutdown_grace_seconds: float = 8.0) -> None:
        names = [spec.name for spec in specs]
        if len(names) != len(set(names)):
            raise ValueError("child names must be unique")
        for spec in specs:
            spec.validate()
        self._specs = {spec.name: spec for spec in specs}
        self._grace = shutdown_grace_seconds
        self._processes: dict[str, asyncio.subprocess.Process] = {}
        self._child_pids: dict[str, int] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._stopping = asyncio.Event()
        self._statuses = {name: ChildStatus(name=name) for name in names}

    @property
    def statuses(self) -> list[ChildStatus]:
        return [ChildStatus(**vars(status)) for status in self._statuses.values()]

    async def start(self) -> None:
        if self._tasks:
            raise RuntimeError("Supervisor is already running")
        self._stopping.clear()
        for name, spec in self._specs.items():
            self._statuses[name].state = "starting"
            self._tasks[name] = asyncio.create_task(self._watch(spec), name=f"supervisor:{name}")
        while any(s.state == "starting" for s in self._statuses.values()):
            await asyncio.sleep(0.01)

    async def _watch(self, spec: ChildSpec) -> None:
        status = self._statuses[spec.name]
        while not self._stopping.is_set():
            guardian: asyncio.subprocess.Process | None = None
            try:
                kwargs = {}
                if os.name == "nt":
                    kwargs["creationflags"] = getattr(__import__("subprocess"), "CREATE_NEW_PROCESS_GROUP", 0)
                else:
                    kwargs["start_new_session"] = True
                guardian = await asyncio.create_subprocess_exec(
                    sys.executable, "-m", "portable_cli_mcp.guardian",
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL, cwd=str(spec.cwd) if spec.cwd else None,
                    env=os.environ.copy(), **kwargs
                )
                self._processes[spec.name] = guardian
                assert guardian.stdin is not None and guardian.stdout is not None
                request = {
                    "argv": list(spec.argv),
                    "cwd": str(spec.cwd) if spec.cwd else None,
                    "env": dict(spec.env),
                    "shutdown_grace_seconds": self._grace,
                }
                if spec.startup_payload is not None:
                    request["startup_payload"] = dict(spec.startup_payload)
                    request["startup_timeout"] = spec.startup_timeout_seconds
                guardian.stdin.write((json.dumps(request) + "\n").encode("utf-8"))
                await guardian.stdin.drain()
                line = await asyncio.wait_for(guardian.stdout.readline(), timeout=spec.startup_timeout_seconds + 5.0)
                if not line:
                    raise RuntimeError("guardian exited before adapter became ready")
                handshake = json.loads(line.decode("utf-8"))
                if handshake.get("ready") is not True or not isinstance(handshake.get("pid"), int):
                    raise RuntimeError(f"guardian startup failed: {handshake.get('error', 'invalid handshake')}")
                self._child_pids[spec.name] = handshake["pid"]
                status.pid = handshake["pid"]
                status.worker = handshake.get("worker")
                status.state = "running"
                exit_code = await guardian.wait()
                status.last_exit_code = exit_code
                status.pid = None
                status.worker = None
                self._child_pids.pop(spec.name, None)
                self._processes.pop(spec.name, None)
                if self._stopping.is_set():
                    status.state = "stopped"
                    return
                status.last_error = f"adapter guardian exited with code {exit_code}"
            except asyncio.CancelledError:
                status.state = "stopped"
                raise
            except Exception as exc:
                status.last_error = type(exc).__name__
                status.pid = None
                status.worker = None
                self._child_pids.pop(spec.name, None)
                if guardian is not None and guardian.returncode is None:
                    # EOF asks the guardian to reap its adapter before we force-kill it.
                    if guardian.stdin is not None:
                        guardian.stdin.close()
                    try:
                        await asyncio.wait_for(guardian.wait(), timeout=self._grace + 2.0)
                    except TimeoutError:
                        child_pid = self._child_pids.get(spec.name)
                        if child_pid is not None and os.name != "nt":
                            try:
                                os.killpg(child_pid, signal.SIGKILL)
                            except (ProcessLookupError, PermissionError, OSError):
                                pass
                        guardian.kill()
                        await guardian.wait()
                self._processes.pop(spec.name, None)
                if self._stopping.is_set():
                    status.state = "stopped"
                    return
            if status.restart_count >= spec.max_restarts:
                status.state = "unavailable"
                return
            delay = min(spec.backoff_base_seconds * (2 ** status.restart_count),
                        spec.backoff_max_seconds)
            delay *= random.uniform(0.8, 1.2)
            status.restart_count += 1
            status.state = "restarting"
            try:
                await asyncio.wait_for(self._stopping.wait(), timeout=delay)
            except TimeoutError:
                continue
        status.state = "stopped"

    async def stop(self) -> None:
        self._stopping.set()
        for name, guardian in list(self._processes.items()):
            if guardian.returncode is None and guardian.stdin is not None:
                try:
                    guardian.stdin.write(b"STOP\n")
                    await guardian.stdin.drain()
                    guardian.stdin.close()
                except (BrokenPipeError, ConnectionError):
                    pass
        if self._processes:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*(p.wait() for p in list(self._processes.values()))),
                    timeout=self._grace + 2.0,
                )
            except TimeoutError:
                # Kill adapter process groups first, then guardian processes.
                for name, pid in list(self._child_pids.items()):
                    try:
                        if os.name != "nt":
                            os.killpg(pid, signal.SIGKILL)
                        else:
                            os.kill(pid, signal.SIGTERM)
                    except (ProcessLookupError, PermissionError, OSError):
                        pass
                for guardian in list(self._processes.values()):
                    if guardian.returncode is None:
                        guardian.kill()
                await asyncio.gather(*(p.wait() for p in list(self._processes.values())),
                                     return_exceptions=True)
        if self._tasks:
            await asyncio.gather(*self._tasks.values(), return_exceptions=True)
        self._tasks.clear()
        self._processes.clear()
        self._child_pids.clear()
        for status in self._statuses.values():
            status.pid = None
            status.worker = None
            status.state = "stopped"
