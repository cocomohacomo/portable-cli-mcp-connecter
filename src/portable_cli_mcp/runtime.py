"""Runtime lifecycle orchestration for the portable process boundary."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from .config import RuntimeConfig, load_config
from .store import StateStore
from .supervisor import ChildSpec, Supervisor


class Runtime:
    def __init__(self, root: Path, config: RuntimeConfig | None = None) -> None:
        self.root = root.resolve()
        self.config = config or load_config(self.root)
        self.store = StateStore(
            self.root / self.config.data_dir / "runtime.sqlite3",
            busy_timeout_ms=self.config.store_busy_timeout_ms,
        )
        specs = [
            ChildSpec(name=name, argv=tuple(argv), cwd=self.root)
            for name, argv in self.config.adapters.items()
        ]
        self.supervisor = Supervisor(
            specs, shutdown_grace_seconds=self.config.shutdown_grace_seconds
        )
        self.recovered_runs = 0

    async def start(self) -> None:
        integrity = self.store.integrity_check()
        if integrity != ["ok"]:
            raise RuntimeError(f"State store integrity check failed: {integrity}")
        # A previous process may have been killed without recording its outcome.
        # Never restart a non-idempotent provider operation automatically.
        self.recovered_runs = self.store.mark_interrupted_unknown()
        await self.supervisor.start()

    async def stop(self) -> Path:
        await self.supervisor.stop()
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        backup = self.root / self.config.backup_dir / f"runtime-{stamp}.sqlite3"
        return self.store.backup(backup)

    def health(self) -> dict[str, object]:
        integrity = self.store.integrity_check()
        children = [
            {
                "name": item.name,
                "state": item.state,
                "pid": item.pid,
                "restart_count": item.restart_count,
                "last_exit_code": item.last_exit_code,
                "last_error": item.last_error,
            }
            for item in self.supervisor.statuses
        ]
        # Configured adapters are ready only while their supervised processes are alive.
        adapters_ready = all(item["state"] == "running" for item in children)
        ready = integrity == ["ok"] and adapters_ready
        return {
            "state": "healthy" if ready else "degraded",
            "ready": ready,
            "database_integrity": integrity,
            "recovered_runs": self.recovered_runs,
            "adapters": children,
        }
