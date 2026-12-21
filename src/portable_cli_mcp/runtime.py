"""Runtime lifecycle orchestration for the portable process boundary."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from .config import RuntimeConfig, load_config, resolve_under_root
from .store import StateStore
from .instance_lock import InstanceLock
from .supervisor import ChildSpec, Supervisor
from .capabilities import CapabilityRegistry
from .adapter import AdapterHost
from .bridge import SessionEventBridge
from .security import TokenBroker, ApprovalBroker


class Runtime:
    def __init__(self, root: Path, config: RuntimeConfig | None = None) -> None:
        self.root = root.resolve()
        self.config = config or load_config(self.root)
        self.config.validate()
        self.data_dir = resolve_under_root(self.root, self.config.data_dir)
        self.backup_dir = resolve_under_root(self.root, self.config.backup_dir)
        self.store = StateStore(
            self.data_dir / "runtime.sqlite3",
            busy_timeout_ms=self.config.store_busy_timeout_ms,
        )
        self.capabilities = CapabilityRegistry()
        self.capabilities.restore_from_store(self.store, stale=True)
        self.adapter_host = AdapterHost(store=self.store, capabilities=self.capabilities)
        self.bridge = SessionEventBridge(self.store, self.adapter_host)
        self.token_broker = TokenBroker(self.data_dir / "security.sqlite3")
        self.approval_broker = ApprovalBroker(self.data_dir / "security.sqlite3")
        specs = [
            ChildSpec(name=name, argv=tuple(argv), cwd=self.root)
            for name, argv in self.config.adapters.items()
        ]
        self.supervisor = Supervisor(
            specs, shutdown_grace_seconds=self.config.shutdown_grace_seconds
        )
        self.recovered_runs = 0
        self.instance_lock = InstanceLock(self.data_dir / "runtime.lock")
        self._started = False

    async def start(self) -> None:
        self.instance_lock.acquire()
        try:
            integrity = self.store.integrity_check()
            if integrity != ["ok"]:
                raise RuntimeError(f"State store integrity check failed: {integrity}")
            # A previous process may have been killed without recording its outcome.
            # Never restart a non-idempotent provider operation automatically.
            self.recovered_runs = self.store.mark_interrupted_unknown()
            await self.supervisor.start()
            self._started = True
        except BaseException:
            try:
                await self.adapter_host.close()
            finally:
                try:
                    await self.supervisor.stop()
                finally:
                    self.instance_lock.release()
            raise

    async def stop(self) -> Path:
        try:
            shutdown_errors = []
            try:
                await self.adapter_host.close()
            except BaseException as exc:
                shutdown_errors.append(exc)
            try:
                await self.supervisor.stop()
            except BaseException as exc:
                shutdown_errors.append(exc)
            if shutdown_errors:
                raise RuntimeError(
                    f"{len(shutdown_errors)} runtime component(s) failed to stop"
                ) from shutdown_errors[0]
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            backup = self.backup_dir / f"runtime-{stamp}.sqlite3"
            backup = self.store.backup(backup)
            busy, _, _ = self.store.checkpoint()
            if busy:
                raise RuntimeError("SQLite WAL checkpoint is busy; keep the USB connected and retry shutdown")
            return backup
        finally:
            self._started = False
            self.instance_lock.release()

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
        capability_summary = {
            "providers": len(self.capabilities.list_providers()),
            "stale_or_unverified": sum(
                1 for provider in self.capabilities.list_providers()
                for capability in provider.capabilities
                if not capability.executable
            ),
        }
        return {
            "state": "healthy" if ready else "degraded",
            "ready": ready,
            "database_integrity": integrity,
            "recovered_runs": self.recovered_runs,
            "adapters": children,
            "capabilities": capability_summary,
        }
