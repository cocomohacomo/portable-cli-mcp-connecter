import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from portable_cli_mcp import gui
from portable_cli_mcp.config import initialize_layout

SOURCE = str(Path(__file__).resolve().parents[1] / "src")


class ServerProcessTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        initialize_layout(self.root)
        patched = mock.patch.dict(os.environ, {"PYTHONPATH": SOURCE})
        patched.start()
        self.addCleanup(patched.stop)

    def wait(self, condition, seconds=40):
        deadline = time.monotonic() + seconds
        while not condition():
            self.assertLess(time.monotonic(), deadline, "timed out")
            time.sleep(0.05)

    def run_until_exit(self, server):
        self.wait(lambda: not server.running)
        self.wait(lambda: any("stopped" in line or "Error" in line for line in list(server.lines.queue)))
        return [server.lines.get_nowait() for _ in range(server.lines.qsize())]

    def test_starts_stops_cleanly_and_can_start_again(self):
        server = gui.ServerProcess(self.root, tunnel=False)
        for _ in range(2):
            server.start()
            self.addCleanup(server._process.kill)
            self.assertEqual(gui.describe(server.lines.get(timeout=40))[0], "serving")
            self.assertTrue(server.running)
            server.request_stop()
            lines = self.run_until_exit(server)
            self.assertEqual(gui.describe(lines[-1])[0], "stopped")
            self.assertEqual(server._process.returncode, 0)

    def test_failure_is_shown(self):
        server = gui.ServerProcess(self.root)
        server.start()
        self.addCleanup(server._process.kill)
        self.wait(lambda: not server.running)
        self.assertIn("tunnel section", server.lines.get(timeout=5))

    def test_server_stops_when_the_window_process_dies(self):
        script = ("import sys,time;from pathlib import Path;from portable_cli_mcp.gui import ServerProcess\n"
                  "s=ServerProcess(Path(sys.argv[1]),tunnel=False);s.start();s.lines.get(timeout=40)\n"
                  "print('up',flush=True);time.sleep(60)")
        window = subprocess.Popen([sys.executable, "-c", script, str(self.root)], stdout=subprocess.PIPE)
        self.addCleanup(window.stdout.close)
        self.addCleanup(window.wait)
        self.addCleanup(window.kill)
        self.assertEqual(window.stdout.readline().strip(), b"up")
        window.kill()
        # A backup is the last thing a clean shutdown writes.
        self.wait(lambda: any((self.root / "backups").iterdir()))

    def test_port_and_interpreter(self):
        import socket
        with socket.socket() as taken:
            taken.bind(("127.0.0.1", 0))
            taken.listen()
            port = taken.getsockname()[1]
            self.assertNotEqual(gui.free_port(port), port)
        with mock.patch.object(sys, "executable", str(Path("x") / "pythonw.exe")):
            self.assertEqual(Path(gui.console_python()).name, "python.exe")


class WindowTests(unittest.TestCase):
    def test_buttons_follow_the_server(self):
        try:
            import tkinter
            window = tkinter.Tk()
        except Exception as exc:  # tkinter or a display is missing
            self.skipTest(str(exc))
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, {"PYTHONPATH": SOURCE}):
            root = Path(directory)
            initialize_layout(root)
            app = gui.App(window, gui.ServerProcess(root, tunnel=False))

            def until(text):
                deadline = time.monotonic() + 40
                while app.status.cget("text") != text:
                    self.assertLess(time.monotonic(), deadline, text)
                    window.update()
                    time.sleep(0.02)

            states = lambda: (str(app.start_button.cget("state")), str(app.stop_button.cget("state")))
            self.assertEqual(states(), ("normal", "disabled"))
            app.start_button.invoke()
            until("動作中")
            self.assertEqual(states(), ("disabled", "normal"))
            app.stop_button.invoke()
            until("停止中")
            self.assertEqual(states(), ("normal", "disabled"))
            app.start_button.invoke()
            until("動作中")
            app.close()
            window.mainloop()  # returns once the server has stopped and the window is gone
            self.assertFalse(app.server.running)


if __name__ == "__main__":
    unittest.main()
