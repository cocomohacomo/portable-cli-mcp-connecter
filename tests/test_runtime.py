import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from portable_cli_mcp.runtime import Runtime
from portable_cli_mcp.config import RuntimeConfig
from portable_cli_mcp.worker_protocol import WorkerIdentity
from portable_cli_mcp.adapter import AdapterHealth, AdapterResult
from portable_cli_mcp.capabilities import Capability, CapabilityStatus, ProviderCapabilities
from portable_cli_mcp.instance_lock import InstanceAlreadyRunning


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_second_runtime_cannot_take_over_active_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = Runtime(root)
            second = Runtime(root)
            await first.start()
            try:
                live = second.status()
                self.assertTrue(live["ready"])
                self.assertEqual(live["source"], "live_registry")
                with self.assertRaises(InstanceAlreadyRunning):
                    await second.start()
            finally:
                await first.stop()


    async def test_worker_restart_budget_and_generation_pinned_reattachment(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime = Runtime(
                Path(tmp),
                RuntimeConfig(workers={"claude": {"options": {}}}),
            )
            self.assertEqual(runtime.supervisor._specs["worker-claude"].max_restarts, 3)

            class FakeWorkerAdapter:
                provider_id = "claude"

                async def detect_capabilities(self):
                    return ProviderCapabilities(
                        "claude", "test", "test", "fake",
                        (Capability("session.send", "Send", status=CapabilityStatus.AVAILABLE),),
                    )

                async def start(self):
                    return None

                async def invoke(self, request):
                    return AdapterResult(request.request_id, "completed", {})

                async def stream(self, request):
                    if False:
                        yield None

                async def cancel(self, request_id):
                    return True

                async def health(self):
                    return AdapterHealth("healthy", True)

                async def close(self):
                    return None

            identity = WorkerIdentity("claude", 1234, "generation-one")
            fake = FakeWorkerAdapter()
            with patch("portable_cli_mcp.runtime.AdapterWorkerRPCProxy", return_value=fake) as proxy:
                await runtime._connect_worker("claude", {
                    "identity": identity.to_dict(), "port": 43210,
                })
                await runtime._connect_worker("claude", {
                    "identity": identity.to_dict(), "port": 43210,
                })
                proxy.assert_called_once()
            self.assertIn("claude", runtime._registered_workers)
            self.assertEqual(runtime._worker_generations["claude"], identity)
            await runtime.adapter_host.close()

    async def test_runtime_heartbeat_updates_and_stopped_state_is_published(self):
        import asyncio

        with tempfile.TemporaryDirectory() as tmp:
            runtime = Runtime(Path(tmp))
            await runtime.start()
            first = runtime.status()
            self.assertTrue(first["ready"])
            self.assertEqual(first["source"], "live_registry")
            first_sequence = first["runtime_status"]["sequence"]
            await asyncio.sleep(1.1)
            second = runtime.status()
            self.assertGreater(second["runtime_status"]["sequence"], first_sequence)
            await runtime.stop()
            stopped = runtime.status()
            self.assertFalse(stopped["ready"])
            self.assertEqual(stopped["runtime_status"]["state"], "stopped")

    async def test_start_recovers_uncertain_runs_and_stop_backs_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runtime = Runtime(root)
            run, _ = runtime.store.create_run("request-before-crash", "claude", {"prompt": "x"})
            runtime.store.transition(run["run_id"], "persisted")

            await runtime.start()
            self.assertEqual(runtime.recovered_runs, 1)
            self.assertEqual(runtime.store.get_run(run["run_id"])["state"], "unknown")
            self.assertTrue(runtime.health()["ready"])

            backup = await runtime.stop()
            self.assertTrue(backup.is_file())


if __name__ == "__main__":
    unittest.main()
