"""Double-click to open the start/stop window. Uses the code in this folder."""

import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
SOURCE = str(HERE / "src")
# The server and its workers are separate processes, so they need the path as well.
# This also means that `git pull` is enough to update: no second `pip install`.
sys.path.insert(0, SOURCE)
os.environ["PYTHONPATH"] = os.pathsep.join(filter(None, (SOURCE, os.environ.get("PYTHONPATH"))))

from portable_cli_mcp.gui import main  # noqa: E402

if __name__ == "__main__":
    main(HERE / "portable-runtime")
