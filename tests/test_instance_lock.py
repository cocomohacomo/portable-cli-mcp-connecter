import tempfile
import unittest
from pathlib import Path

from portable_cli_mcp.instance_lock import InstanceAlreadyRunning, InstanceLock


class InstanceLockTests(unittest.TestCase):
    def test_exclusive_lock_and_reacquire_after_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "data" / "runtime.lock"
            first = InstanceLock(path)
            second = InstanceLock(path)
            first.acquire()
            try:
                with self.assertRaises(InstanceAlreadyRunning):
                    second.acquire()
            finally:
                first.release()
            second.acquire()
            second.release()


if __name__ == "__main__":
    unittest.main()
