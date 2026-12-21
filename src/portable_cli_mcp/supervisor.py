"""Async subprocess supervisor with bounded restart and graceful shutdown."""

from __future__ import annotations

import asyncio
import os
import random
import signal
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping


@dataclass(frozen=True)
class ChildSpec:
    name: str
    argv: tuple[str, ...]
    cwd: Path | None = None
    env: Mapping[str, str] = field(default_factory=dict)
    max_restarts: int = 3
    backoff_base_seconds: float = 0.5
    backoff_max_seconds: float = 15.0

    def validate(self) -> None:
        if not self.name or not self.argv or any(not part for part in self.argv):
            raise ValueError("child name and argv must be non-empty")
        if self.max_restarts < 0 or self.max_restarts > 100:
            raise ValueError("max_restarts must be between 0 and 100")
        if self.backoff_base_seconds <= 0 or self.backoff_max_seconds < self.backoff_base_seconds:
            raise ValueError("invalid restart backoff")
        if any(not isinstance(k, str) or not isinstance(v, str) for k, v in self.env.items()):
            raise ValueError("child environment must contain string pairs")


@dataclass
class ChildStatus:
    name: str
    state: str = "stopped"
    pid: int | None = None
    restart_count: int = 0
    last_exit_code: int | None = None
    last_error: str | None = None


class Supervisor:
    """Supervise configured local processes; never invoke a shell."""

    def __init__(self, specs: list[ChildSpec], shutdown_grace_seconds: float = 8.0) -> None:
        names = [spec.name for spec in specs]
        if len(names) != len(set(names)):
            raise ValueError("child names must be unique")
        for spec in specs:
            spec.validate()
        self._specs = {spec.name: spec for spec in specs}
        self._grace = shutdown_grace_seconds
        self._processes: dict[str, asyncio.subprocess.Process] = {}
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
        # Wait until each process has either started or failed its first spawn.
        while any(s.state == "starting" for s in self._statuses.values()):
            await asyncio.sleep(0.01)

    async def _watch(self, spec: ChildSpec) -> None:
        status = self._statuses[spec.name]
        while not self._stopping.is_set():
            try:
                kwargs = {}
                if os.name == "nt":
                    kwargs["creationflags"] = getattr(__import__("subprocess"), "CREATE_NEW_PROCESS_GROUP", 0)
                else:
                    kwargs["start_new_session"] = True
                env = os.environ.copy()
                env.update(spec.env)
                process = await asyncio.create_subprocess_exec(
                    *spec.argv, cwd=str(spec.cwd) if spec.cwd else None, env=env,
                    stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL, **kwargs
                )
                self._processes[spec.name] = process
                status.pid = process.pid
                status.state = "running"
                exit_code = await process.wait()
                status.last_exit_code = exit_code
                status.pid = None
                self._processes.pop(spec.name, None)
                if self._stopping.is_set():
                    status.state = "stopped"
                    return
                status.last_error = f"child exited with code {exit_code}"
            except asyncio.CancelledError:
                status.state = "stopped"
                raise
            except Exception as exc:  # surfaced as health state, never logged with argv
                status.last_error = type(exc).__name__
                status.pid = None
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
        for name, process in list(self._processes.items()):
            if process.returncode is None:
                try:
                    if os.name == "nt":
                        process.send_signal(signal.CTRL_BREAK_EVENT)
                    else:
                        os.killpg(process.pid, signal.SIGTERM)
                except (ProcessLookupError, PermissionError, OSError):
                    try:
                        process.terminate()
                    except ProcessLookupError:
                        pass
        if self._processes:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*(p.wait() for p in list(self._processes.values()))),
                    timeout=self._grace,
                )
            except TimeoutError:
                for process in list(self._processes.values()):
                    if process.returncode is None:
                        try:
                            if os.name != "nt":
                                os.killpg(process.pid, signal.SIGKILL)
                            else:
                                process.kill()
                        except (ProcessLookupError, PermissionError, OSError):
                            try:
                                process.kill()
                            except ProcessLookupError:
                                pass
        if self._tasks:
            await asyncio.gather(*self._tasks.values(), return_exceptions=True)
        self._tasks.clear()
        self._processes.clear()
        for status in self._statuses.values():
            status.pid = None
            status.state = "stopped"
