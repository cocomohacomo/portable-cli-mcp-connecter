import asyncio
import sys
import unittest

from portable_cli_mcp.supervisor import ChildSpec, Supervisor


class SupervisorTests(unittest.IsolatedAsyncioTestCase):
    async def test_starts_and_stops_child_without_shell(self):
        supervisor = Supervisor([
            ChildSpec(name="test-child", argv=(sys.executable, "-c", "import time; time.sleep(30)"))
        ], shutdown_grace_seconds=1)
        await supervisor.start()
        self.assertEqual(supervisor.statuses[0].state, "running")
        self.assertIsNotNone(supervisor.statuses[0].pid)
        await supervisor.stop()
        self.assertEqual(supervisor.statuses[0].state, "stopped")

    async def test_restart_budget_is_bounded(self):
        supervisor = Supervisor([
            ChildSpec(name="short-lived", argv=(sys.executable, "-c", "raise SystemExit(7)"),
                      max_restarts=1, backoff_base_seconds=0.01, backoff_max_seconds=0.01)
        ])
        await supervisor.start()
        for _ in range(100):
            if supervisor.statuses[0].state == "unavailable":
                break
            await asyncio.sleep(0.02)
        self.assertEqual(supervisor.statuses[0].state, "unavailable")
        self.assertEqual(supervisor.statuses[0].restart_count, 1)
        await supervisor.stop()


if __name__ == "__main__":
    unittest.main()
