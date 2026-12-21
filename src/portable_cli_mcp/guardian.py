"""Guardian process: reap an adapter if its supervising runtime disappears."""

from __future__ import annotations

import asyncio
import json
import os
import queue
import signal
import sys
import threading
from typing import Any


def _read_commands(events: queue.Queue[str | None]) -> None:
    try:
        for line in sys.stdin:
            events.put(line)
    finally:
        events.put(None)


async def _stop_child(process: asyncio.subprocess.Process, grace: float) -> None:
    if process.returncode is not None:
        return
    try:
        if os.name == "nt":
            process.terminate()
        else:
            os.killpg(process.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        pass
    try:
        await asyncio.wait_for(process.wait(), timeout=grace)
    except TimeoutError:
        try:
            if os.name == "nt":
                process.kill()
            else:
                os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                process.kill()
            except ProcessLookupError:
                pass
        await process.wait()


async def _main() -> int:
    events: queue.Queue[str | None] = queue.Queue()
    reader = threading.Thread(target=_read_commands, args=(events,), daemon=True)
    reader.start()

    first = None
    received = False
    while not received:
        try:
            first = events.get_nowait()
            received = True
        except queue.Empty:
            await asyncio.sleep(0.02)
    if first is None:
        return 70

    try:
        spec: dict[str, Any] = json.loads(first)
        argv = spec["argv"]
        if not isinstance(argv, list) or not argv or not all(isinstance(x, str) and x for x in argv):
            raise ValueError("invalid argv")
        kwargs: dict[str, Any] = {}
        if os.name == "nt":
            kwargs["creationflags"] = getattr(__import__("subprocess"), "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            kwargs["start_new_session"] = True
        env = os.environ.copy()
        env.update(spec.get("env", {}))
        child = await asyncio.create_subprocess_exec(
            *argv,
            cwd=spec.get("cwd"),
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            **kwargs,
        )
    except Exception as exc:
        print(json.dumps({"error": type(exc).__name__}), flush=True)
        return 71

    grace = float(spec.get("shutdown_grace_seconds", 8.0))
    print(json.dumps({"ready": True, "pid": child.pid}), flush=True)
    while child.returncode is None:
        try:
            command = events.get_nowait()
        except queue.Empty:
            await asyncio.sleep(0.05)
            continue
        if command is None or command.strip().upper() == "STOP":
            await _stop_child(child, grace)
            return 0
        # Unknown control messages are ignored, never interpreted as commands.
    return int(child.returncode or 0)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_main()))
