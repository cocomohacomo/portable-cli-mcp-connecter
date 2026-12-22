import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from test_verification import FAKE_AGY

from portable_cli_mcp import cli, gui, takeover, tunnel
from portable_cli_mcp.config import initialize_layout
from portable_cli_mcp.instance_lock import InstanceLock
from portable_cli_mcp.oauth import OAuthStore
from portable_cli_mcp.status_registry import StatusRegistry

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

    def test_a_cli_that_fails_its_check_is_reported_and_does_not_stop_the_server(self):
        (self.root / "work").mkdir()
        script = self.root / "fake_agy.py"
        script.write_text(FAKE_AGY, encoding="utf-8")
        (self.root / "config/runtime.json").write_text(json.dumps({"workers": {"antigravity": {"options": {
            "command": sys.executable, "args": ["-u", str(script), "signed-out"], "workspace": "work"}}}}), encoding="utf-8")
        server = gui.ServerProcess(self.root, tunnel=False)
        server.start()
        self.addCleanup(server._process.kill)
        lines = [server.lines.get(timeout=40) for _ in range(3)]
        server.request_stop()
        self.run_until_exit(server)
        self.assertEqual([json.loads(line)["state"] for line in lines], ["verifying", "unverified", "serving"])
        self.assertIn("ログイン", gui.describe(lines[1])[1])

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
        # Its temporary file has another name and is still open.
        self.wait(lambda: any((self.root / "backups").glob("runtime-*.sqlite3")))
        self.wait(lambda: not takeover.is_running(self.root / "data"))

    def test_port_and_interpreter(self):
        import socket
        with socket.socket() as taken:
            taken.bind(("127.0.0.1", 0))
            taken.listen()
            port = taken.getsockname()[1]
            self.assertNotEqual(cli.free_port(port), port)
        with mock.patch.object(sys, "executable", str(Path("x") / "pythonw.exe")):
            self.assertEqual(Path(gui.console_python()).name, "python.exe")

    def test_a_left_over_server_is_asked_to_stop(self):
        old = gui.ServerProcess(self.root, tunnel=False)
        old.start()
        self.addCleanup(old._process.kill)
        old.lines.get(timeout=40)
        data = self.root / "data"
        self.assertTrue(takeover.is_running(data))
        self.assertTrue(takeover.stop_running_instance(data))
        self.assertEqual(gui.describe(self.run_until_exit(old)[-1])[0], "stopped")
        self.assertEqual(len(os.listdir(self.root / "backups")), 1)
        self.assertFalse((data / "stop-request").exists())

    def test_a_server_that_ignores_requests_is_ended(self):
        # `supervise` does not read stop requests, like versions before them.
        old = subprocess.Popen([sys.executable, "-m", "portable_cli_mcp.cli", "--root", str(self.root), "supervise"],
                               stdout=subprocess.PIPE)
        self.addCleanup(old.stdout.close)
        self.addCleanup(old.wait)
        self.addCleanup(old.kill)
        old.stdout.readline()
        data = self.root / "data"
        with mock.patch.object(takeover, "REACTION_SECONDS", 0.5), mock.patch.object(takeover, "REAP_SECONDS", 0):
            self.assertFalse(takeover.stop_running_instance(data))
        old.wait(10)
        self.assertFalse(takeover.is_running(data))

    def test_an_unidentified_holder_is_left_alone(self):
        data = self.root / "data"
        with InstanceLock(data / "runtime.lock"):
            with self.assertRaises(takeover.TakeoverError):
                takeover.stop_running_instance(data)
            registry = StatusRegistry(data / "runtime-status.json")
            registry.publish("healthy", {}, now=time.time() - 60)
            with mock.patch.object(takeover, "REACTION_SECONDS", 0), mock.patch("os.kill") as kill:
                with self.assertRaises(takeover.TakeoverError):
                    takeover.stop_running_instance(data)
            kill.assert_not_called()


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
            self.check_connection_code(app, root)
            self.assertEqual(str(app.url_button.cget("state")), "disabled")
            (root / "config/runtime.json").write_text(json.dumps({"tunnel": {"provider": "ngrok",
                "public_url": "https://example.ngrok-free.dev"}}), encoding="utf-8")
            app.show("動作中")
            app.url_button.invoke()
            self.assertEqual(app.url.get(), "https://example.ngrok-free.dev/mcp")
            self.assertEqual(window.clipboard_get(), app.url.get())
            (root / "config/runtime.json").write_text("{}", encoding="utf-8")
            self.check_token(app, root)
            app.stop_button.invoke()
            until("停止中")
            self.assertEqual(states(), ("normal", "disabled"))
            self.assertEqual(str(app.code_button.cget("state")), "disabled")
            self.assertEqual(app.code.get(), "")
            other = gui.ServerProcess(root, tunnel=False)
            other.start()
            self.addCleanup(other._process.kill)
            other.lines.get(timeout=40)
            with mock.patch.object(app, "confirm_replace", return_value=False):
                app.start_button.invoke()
            self.assertTrue(other.running)
            self.assertEqual(app.status.cget("text"), "停止中")
            with mock.patch.object(app, "confirm_replace", return_value=True):
                app.start_button.invoke()
            self.assertEqual(states(), ("disabled", "disabled"))
            until("動作中")
            self.assertFalse(other.running)
            app.close()
            window.mainloop()  # returns once the server has stopped and the window is gone
            self.assertFalse(app.server.running)

    def check_token(self, app, root):
        config = root / "ngrok.yml"
        secret = "2abcDEF_0123456789-secret"
        with mock.patch.object(tunnel, "default_ngrok_config", return_value=config):
            app.token_button.invoke()
            self.assertIn("登録されていません", app.log.get("1.0", "end"))
            for text in (f'version: "3"\nagent:\n    authtoken: {secret}\n',
                         f'# authtoken: old\nauthtoken: "{secret}" # mine\r\nversion: 2\r\n'):
                config.write_text(text, encoding="utf-8")
                self.assertNotIn(secret, app.token.get())
                app.token_button.invoke()
                self.assertEqual(app.token.get(), secret)
                app.token_button.invoke()
            app.token_copy_button.invoke()
            self.assertEqual(app.window.clipboard_get(), secret)
            with mock.patch.object(gui, "TOKEN_VISIBLE_SECONDS", 0):
                app.token_button.invoke()
            app.window.update()
            self.assertNotIn(secret, app.token.get())
            config.write_bytes(b"authtoken: " + secret.encode() + b"\xff")
            app.token_button.invoke()
            self.assertNotIn(secret, app.token.get() + app.log.get("1.0", "end"))

    def check_connection_code(self, app, root):
        with mock.patch.object(app.window, "after") as after:
            app.code_button.invoke()  # No CLI is configured yet.
            self.assertEqual(app.code.get(), "")
            (root / "config/runtime.json").write_text(json.dumps({"workers": {
                "claude": {}, "antigravity": {}}}), encoding="utf-8")
            app.code_button.invoke()
            code = app.code.get()
            self.assertEqual(app.window.clipboard_get(), code)
            self.assertNotIn(code, app.log.get("1.0", "end"))
            _, watch, argument = after.call_args.args
            watch(argument)
            self.assertEqual(app.code.get(), code)
            store = OAuthStore(root / "data/security.sqlite3")
            client = store.register_client("Claude", ["https://claude.ai/cb"])
            self.assertTrue(store.approve(code, client_id=client, redirect_uri="https://claude.ai/cb",
                                          code_challenge="c", resource="r"))
            self.assertEqual(set(store.grants()[0]["scopes"]), {
                "mcp:connect", "claude:session.send", "antigravity:session.send"})
            watch(argument)
            self.assertEqual(app.code.get(), "")
            self.assertIn("接続が許可されました", app.log.get("1.0", "end"))
            (root / "config/runtime.json").write_text("{}", encoding="utf-8")
            app.code_button.invoke()


if __name__ == "__main__":
    unittest.main()
