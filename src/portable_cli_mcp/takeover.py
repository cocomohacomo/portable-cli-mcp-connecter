"""Stop the runtime instance that already holds this portable workspace.

Two servers cannot share one workspace. The start/stop window uses this to
replace a server that was left running, for example in a forgotten terminal.
"""

from __future__ import annotations

import asyncio
import os
import signal
import time
from collections.abc import Callable
from pathlib import Path

from .instance_lock import InstanceAlreadyRunning, InstanceLock
from .status_registry import StatusRegistry

# How long an instance may take to react before it counts as one that does not
# know stop requests (an older version), and to finish once it has reacted.
REACTION_SECONDS = 4.0
SHUTDOWN_SECONDS = 60.0
# After a forced end, guardians need a moment to reap ngrok, which holds the public URL.
REAP_SECONDS = 4.0


class TakeoverError(RuntimeError):
    pass


def _request_path(data_dir: Path) -> Path:
    return data_dir / "stop-request"


def is_running(data_dir: Path) -> bool:
    try:
        with InstanceLock(data_dir / "runtime.lock"):
            return False
    except InstanceAlreadyRunning:
        return True


async def wait_for_stop_request(data_dir: Path, instance_id: str) -> None:
    """Return once another process asks exactly this instance to stop."""
    path = _request_path(data_dir)
    while True:
        try:
            if path.read_text(encoding="utf-8") == instance_id:
                path.unlink(missing_ok=True)
                return
        except (OSError, UnicodeDecodeError):
            pass
        await asyncio.sleep(0.5)


def stop_running_instance(data_dir: Path, *, sleep: Callable[[float], None] = time.sleep) -> bool:
    """Stop the other instance. True if it shut down by itself, False if it was ended."""
    registry = StatusRegistry(data_dir / "runtime-status.json")

    def wait(seconds: float, until: Callable[[], bool]) -> bool:
        deadline = time.monotonic() + seconds
        while not until():
            if time.monotonic() >= deadline:
                return False
            sleep(0.2)
        return True

    def gone() -> bool:
        return not is_running(data_dir)

    if gone():
        return True
    status = registry.read()
    if status is None:
        raise TakeoverError("the running instance could not be identified")
    path = _request_path(data_dir)
    path.write_text(status["instance_id"], encoding="utf-8")
    try:
        def reacted() -> bool:
            return gone() or (registry.read() or {}).get("state") == "stopping"

        if wait(REACTION_SECONDS, reacted) and wait(SHUTDOWN_SECONDS, gone):
            return True
        # The PID is only trusted while its owner still renews this very lease.
        latest = registry.read()
        if gone():
            return True
        if latest is None or latest["instance_id"] != status["instance_id"] or not latest["fresh"]:
            raise TakeoverError("the running instance could not be identified")
        try:
            os.kill(latest["pid"], signal.SIGTERM)
        except ProcessLookupError:
            pass
        except PermissionError as exc:
            raise TakeoverError("no permission to stop the running instance") from exc
        if not wait(SHUTDOWN_SECONDS, gone):
            raise TakeoverError("the running instance did not stop")
        sleep(REAP_SECONDS)
        return False
    finally:
        path.unlink(missing_ok=True)
