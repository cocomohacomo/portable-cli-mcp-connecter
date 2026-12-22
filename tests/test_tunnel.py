import asyncio
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from portable_cli_mcp import cli, tunnel
from portable_cli_mcp.config import ConfigError, RuntimeConfig
from portable_cli_mcp.runtime import Runtime
from portable_cli_mcp.tunnel import NgrokTunnel, TunnelError

URL = "https://pcmc.example.com"

# Records how it was started, then behaves like an agent that stays up ("up"),
# is refused by ngrok ("refused"), or quits right away ("quit").
FAKE_NGROK = r'''
import json, os, sys, time
mode, state, *argv = sys.argv[1:]
configs = [argv[i + 1] for i, item in enumerate(argv) if item == "--config"]
settings = json.load(open(configs[-1], encoding="utf-8"))["agent"]
with open(state, "w", encoding="utf-8") as stream:
    json.dump({"pid": os.getpid(), "argv": argv, "settings": settings}, stream)
if mode == "refused":
    with open(settings["log"], "w", encoding="utf-8") as stream:
        stream.write('{"err":"Your authtoken: SECRET-TOKEN\\r\\n\\r\\nERR_NGROK_105"}\n')
if mode == "stuck":
    with open(settings["log"], "w", encoding="utf-8") as stream:
        json.dump({"msg": "failed to reconnect", "err": "dial tcp: timeout " + "aB3_" * 12}, stream)
if mode in ("up", "stuck"):
    time.sleep(600)
sys.exit(1)
'''


def process_exists(pid):
    if os.name == "nt":
        import subprocess
        return str(pid) in subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True).stdout
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


class TunnelTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.script, self.state = self.root / "fake_ngrok.py", self.root / "state.json"
        self.script.write_text(FAKE_NGROK, encoding="utf-8")
        self.auth = self.root / "host" / "ngrok.yml"
        self.auth.parent.mkdir()
        self.auth.write_text("version: 3\n", encoding="utf-8")
        patcher = mock.patch.object(tunnel, "default_ngrok_config", return_value=self.auth)
        patcher.start()
        self.addCleanup(patcher.stop)

    def options(self, mode):
        return {"provider": "ngrok", "command": sys.executable, "public_url": URL,
                "args": ["-u", str(self.script), mode, str(self.state)]}

    def reachable(self, _url):
        if not self.state.exists():
            raise TunnelError("not up yet")
        return f"{URL}/mcp"

    def unreachable(self, _url):
        raise TunnelError("HTTP 502 from ngrok")

    def started(self):
        return json.loads(self.state.read_text(encoding="utf-8"))

    async def test_opens_then_stops_without_leaving_a_process_or_files(self):
        agent = NgrokTunnel(self.root, self.options("up"), URL, 8765, fetch=self.reachable)
        await agent.start()
        started = self.started()
        self.assertTrue(agent.alive)
        self.assertEqual(started["argv"][:4], ["http", "http://127.0.0.1:8765", "--url", URL])
        self.assertIn(str(self.auth), started["argv"])
        self.assertIs(started["settings"]["web_addr"], False)
        self.assertEqual(started["settings"]["inspect_db_size"], -1)
        scratch = Path(started["settings"]["log"]).parent
        self.assertFalse(scratch.is_relative_to(self.root))
        await agent.stop()
        self.assertFalse(process_exists(started["pid"]))
        self.assertFalse(scratch.exists())

    async def test_refusal_is_explained_without_the_token(self):
        agent = NgrokTunnel(self.root, self.options("refused"), URL, 8765, fetch=self.unreachable)
        with self.assertRaisesRegex(TunnelError, "add-authtoken.*ERR_NGROK_105") as caught:
            await agent.start()
        self.assertNotIn("SECRET", str(caught.exception))

    async def test_another_server_behind_the_url_is_not_accepted(self):
        agent = NgrokTunnel(self.root, self.options("up"), URL, 8765, fetch=lambda _url: "https://other/mcp")
        with self.assertRaisesRegex(TunnelError, "did not reach this server"):
            await agent.start(timeout=1.5)
        self.assertFalse(process_exists(self.started()["pid"]))

    async def test_timeout_says_what_was_seen_without_the_token(self):
        agent = NgrokTunnel(self.root, self.options("stuck"), URL, 8765, fetch=self.unreachable)
        with self.assertRaises(TunnelError) as caught:
            await agent.start(timeout=3)
        message = str(caught.exception)
        self.assertIn("HTTP 502 from ngrok", message)
        self.assertIn("failed to reconnect (dial tcp: timeout [REDACTED])", message)

    async def test_losing_the_agent_is_reported(self):
        agent = NgrokTunnel(self.root, self.options("quit"), URL, 8765, fetch=self.reachable)
        await agent.start()
        try:
            await asyncio.wait_for(agent.wait_failed(), 30)
            self.assertFalse(agent.alive)
        finally:
            await agent.stop()

    def test_missing_program_or_sign_in_fails_before_anything_starts(self):
        with self.assertRaisesRegex(ConfigError, "not found"):
            NgrokTunnel(self.root, {"command": "bin/ngrok"}, URL, 8765)
        self.auth.unlink()
        with self.assertRaisesRegex(ConfigError, "not signed in"):
            NgrokTunnel(self.root, self.options("up"), URL, 8765)

    async def serve(self, mode, fetch):
        runtime = Runtime(self.root, RuntimeConfig(tunnel=self.options(mode)))
        with mock.patch.object(NgrokTunnel.__init__, "__kwdefaults__", {"fetch": fetch}):
            await cli._serve(runtime, "127.0.0.1", 0, use_tunnel=True)

    async def test_serve_announces_the_url_only_while_the_tunnel_is_up(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            with self.assertRaisesRegex(TunnelError, "tunnel stopped"):
                await asyncio.wait_for(self.serve("quit", self.reachable), 40)
        lines = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual([line["state"] for line in lines], ["serving", "stopped"])
        self.assertEqual(lines[0]["public_mcp_url"], f"{URL}/mcp")

    async def test_serve_shuts_down_cleanly_when_the_tunnel_cannot_open(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), self.assertRaises(TunnelError):
            await asyncio.wait_for(self.serve("refused", self.unreachable), 40)
        self.assertEqual([json.loads(line)["state"] for line in output.getvalue().splitlines()], ["stopped"])

    def test_config(self):
        RuntimeConfig(tunnel=self.options("up")).validate()
        for bad in ({"provider": "other"}, {"provider": "ngrok", "token": "x"},
                    {"provider": "ngrok", "args": ["--authtoken=x"]}, {"provider": "ngrok", "public_url": ""}):
            with self.subTest(bad), self.assertRaises(ConfigError):
                RuntimeConfig(tunnel=bad).validate()


if __name__ == "__main__":
    unittest.main()
