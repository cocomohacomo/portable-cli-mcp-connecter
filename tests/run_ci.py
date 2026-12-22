"""CI test runner with a one-shot traceback dump for stalled test processes."""
from __future__ import annotations

import faulthandler
import sys
import unittest


def main() -> int:
    # If a platform-specific asyncio/process test stalls, retain a useful
    # thread traceback in the Actions log instead of waiting for job timeout.
    faulthandler.dump_traceback_later(180, repeat=False, exit=True)
    suite = unittest.defaultTestLoader.discover("tests")
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    faulthandler.cancel_dump_traceback_later()
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
