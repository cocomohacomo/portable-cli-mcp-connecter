import tempfile
import unittest
from pathlib import Path

from portable_cli_mcp.runtime import Runtime
from portable_cli_mcp.instance_lock import InstanceAlreadyRunning


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_second_runtime_cannot_take_over_active_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = Runtime(root)
            second = Runtime(root)
            await first.start()
            try:
                with self.assertRaises(InstanceAlreadyRunning):
                    await second.start()
            finally:
                await first.stop()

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
