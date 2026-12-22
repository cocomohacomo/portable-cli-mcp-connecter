"""Runtime lifecycle orchestration for isolated provider workers."""
from __future__ import annotations

import secrets
import sys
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
from .worker_protocol import WorkerIdentity
from .worker_rpc import AdapterWorkerRPCProxy
from .status_registry import StatusRegistry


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
        self._worker_secrets: dict[str, str] = {}
        self._worker_names: dict[str, str] = {}
        for provider_id, worker_config in self.config.workers.items():
            secret = secrets.token_urlsafe(48)
            self._worker_secrets[provider_id] = secret
            name = f"worker-{provider_id}"
            self._worker_names[provider_id] = name
            specs.append(ChildSpec(
                name=name,
                argv=(sys.executable, "-m", "portable_cli_mcp.worker_entry"),
                cwd=self.root,
                max_restarts=3,
                startup_timeout_seconds=45.0,
                startup_payload={
                    "provider_id": provider_id,
                    "options": dict(worker_config.get("options", {})),
                    "ipc_secret": secret,
                    "approval_db_path": str(self.data_dir / "security.sqlite3"),
                },
            ))
        self.supervisor = Supervisor(
            specs, shutdown_grace_seconds=self.config.shutdown_grace_seconds
        )
        self.recovered_runs = 0
        self.instance_lock = InstanceLock(self.data_dir / "runtime.lock")
        self.status_registry = StatusRegistry(self.data_dir / "runtime-status.json")
        self._started = False
        self._worker_monitor_task = None
        self._heartbeat_task = None
        self._status_publish_error: str | None = None
        self._registered_workers: set[str] = set()
        self._worker_generations: dict[str, WorkerIdentity] = {}
        self._worker_generation_attempted: dict[str, WorkerIdentity] = {}

    async def start(self) -> None:
        self.instance_lock.acquire()
        try:
            integrity = self.store.integrity_check()
            if integrity != ["ok"]:
                raise RuntimeError(f"State store integrity check failed: {integrity}")
            self.recovered_runs = self.store.mark_interrupted_unknown()
            try:
                self.status_registry.publish("starting", {"state": "starting", "ready": False})
            except Exception as status_error:
                self._status_publish_error = type(status_error).__name__
            await self.supervisor.start()
            statuses = {item.name: item for item in self.supervisor.statuses}
            for provider_id, name in self._worker_names.items():
                status = statuses.get(name)
                if status is not None and status.state == "running" and isinstance(status.worker, dict):
                    await self._connect_worker(provider_id, status.worker)
            self._started = True
            import asyncio
            self._publish_status()
            self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())
            if self._worker_names:
                self._worker_monitor_task = asyncio.create_task(self._monitor_workers())
        except BaseException as exc:
            try:
                self.status_registry.publish("degraded", {
                    "state": "degraded", "ready": False,
                    "startup_error": type(exc).__name__,
                })
            except Exception:
                pass
            try:
                await self.adapter_host.close()
            finally:
                try:
                    await self.supervisor.stop()
                finally:
                    self.instance_lock.release()
            raise

    def _publish_status(self) -> None:
        try:
            health = self.health()
            state = "healthy" if health.get("ready") else "degraded"
            self.status_registry.publish(state, health)
            self._status_publish_error = None
        except Exception as exc:
            self._status_publish_error = type(exc).__name__

    async def _heartbeat_loop(self) -> None:
        import asyncio
        while self._started:
            self._publish_status()
            await asyncio.sleep(1.0)

    def status(self) -> dict[str, object]:
        """Return the latest cross-process runtime snapshot and lease freshness."""
        snapshot = self.status_registry.read()
        if snapshot is None:
            return {
                "state": "not_running",
                "ready": False,
                "source": "status_registry",
                "runtime_status": None,
            }
        runtime_status = {
            "instance_id": snapshot["instance_id"],
            "pid": snapshot["pid"],
            "sequence": snapshot["sequence"],
            "heartbeat_age_seconds": snapshot["heartbeat_age_seconds"],
            "stale_after_seconds": snapshot["stale_after_seconds"],
            "fresh": snapshot["fresh"],
            "state": snapshot["state"],
        }
        if not snapshot["fresh"]:
            return {
                "state": "stale",
                "ready": False,
                "source": "status_registry",
                "runtime_status": runtime_status,
            }
        report = dict(snapshot["health"])
        report["source"] = "live_registry"
        report["runtime_status"] = runtime_status
        return report

    async def _connect_worker(self, provider_id: str, worker: dict[str, object]) -> None:
        identity = WorkerIdentity.from_dict(worker["identity"])
        if self._worker_generation_attempted.get(provider_id) == identity:
            return
        self._worker_generation_attempted[provider_id] = identity
        proxy = AdapterWorkerRPCProxy(
            provider_id,
            "127.0.0.1",
            int(worker["port"]),
            self._worker_secrets[provider_id],
            expected_identity=identity,
        )
        await self.adapter_host.start_adapter(proxy)
        self._registered_workers.add(provider_id)
        self._worker_generations[provider_id] = identity

    async def _monitor_workers(self) -> None:
        import asyncio
        try:
            while self._started:
                await asyncio.sleep(0.2)
                statuses = {item.name: item for item in self.supervisor.statuses}
                for provider_id, name in self._worker_names.items():
                    status = statuses.get(name)
                    worker = status.worker if status is not None and status.state == "running" else None
                    if isinstance(worker, dict):
                        identity = WorkerIdentity.from_dict(worker["identity"])
                        if self._worker_generations.get(provider_id) == identity:
                            continue
                        if provider_id in self._registered_workers:
                            self._registered_workers.discard(provider_id)
                            try:
                                await self.adapter_host.remove_adapter(provider_id)
                            except Exception:
                                pass
                            self.store.mark_provider_interrupted_unknown(provider_id)
                            self._worker_generations.pop(provider_id, None)
                        try:
                            await self._connect_worker(provider_id, worker)
                        except Exception:
                            # Do not replay any uncertain request. Retry only after a
                            # new worker generation is observed.
                            continue
                        continue

                    if provider_id in self._registered_workers:
                        self._registered_workers.discard(provider_id)
                        self._worker_generations.pop(provider_id, None)
                        try:
                            await self.adapter_host.remove_adapter(provider_id)
                        except Exception:
                            pass
                        self.store.mark_provider_interrupted_unknown(provider_id)
        except asyncio.CancelledError:
            raise

    async def stop(self) -> Path:
        shutdown_errors = []
        try:
            try:
                self.status_registry.publish("stopping", {
                    "state": "stopping", "ready": False,
                })
            except Exception:
                pass
            if self._heartbeat_task is not None:
                self._heartbeat_task.cancel()
                await __import__("asyncio").gather(self._heartbeat_task, return_exceptions=True)
                self._heartbeat_task = None
            if self._worker_monitor_task is not None:
                self._worker_monitor_task.cancel()
                await __import__("asyncio").gather(self._worker_monitor_task, return_exceptions=True)
                self._worker_monitor_task = None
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
            try:
                final_state = "degraded" if shutdown_errors else "stopped"
                self.status_registry.publish(final_state, {
                    "state": final_state, "ready": False,
                    "shutdown_errors": [type(error).__name__ for error in shutdown_errors],
                })
            except Exception:
                pass
            self._registered_workers.clear()
            self._worker_generations.clear()
            self._worker_generation_attempted.clear()
            self.instance_lock.release()

    def health(self) -> dict[str, object]:
        integrity = self.store.integrity_check()
        children = []
        for item in self.supervisor.statuses:
            is_worker = item.name.startswith("worker-")
            provider_id = item.name.removeprefix("worker-") if is_worker else None
            children.append({
                "name": item.name,
                "state": item.state,
                "pid": item.pid,
                "restart_count": item.restart_count,
                "last_exit_code": item.last_exit_code,
                "last_error": item.last_error,
                "worker_connected": (
                    item.worker is not None
                    and (not is_worker or provider_id in self._registered_workers)
                ),
            })
        adapters_ready = all(
            item["state"] == "running"
            and (not item["name"].startswith("worker-") or item["worker_connected"])
            for item in children
        )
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
