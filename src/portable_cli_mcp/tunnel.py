"""Lifecycle of the ngrok agent that publishes the loopback MCP endpoint.

The agent runs under the Guardian like every other child, so it never outlives
this process. The ngrok authtoken stays in ngrok's own configuration file on
the host; it is never read, copied to the USB drive or printed here.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import tempfile
import urllib.request
from pathlib import Path
from typing import Any, Callable, Mapping

from .config import ConfigError
from .providers.detection import resolve_command
from .supervisor import ChildSpec, Supervisor


class TunnelError(RuntimeError):
    """The tunnel could not be opened or has stopped."""


# https://ngrok.com/docs/errors
_ERROR_HINTS = {
    "ERR_NGROK_105": "the ngrok authtoken is invalid; run `ngrok config add-authtoken` again",
    "ERR_NGROK_107": "the ngrok authtoken was reset or revoked; run `ngrok config add-authtoken` again",
    "ERR_NGROK_108": "this ngrok account already has an agent running; stop the other one",
    "ERR_NGROK_334": "this public URL is already online; stop the other ngrok agent",
    "ERR_NGROK_4018": "ngrok is not signed in on this PC; run `ngrok config add-authtoken`",
}


def default_ngrok_config() -> Path:
    """Where `ngrok config add-authtoken` saves the token on this host."""
    # https://ngrok.com/docs/agent/config/v3#default-locations
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA")
        return (Path(base) if base else Path.home() / "AppData" / "Local") / "ngrok" / "ngrok.yml"
    base = os.environ.get("XDG_CONFIG_HOME")
    return (Path(base) if base else Path.home() / ".config") / "ngrok" / "ngrok.yml"


def fetch_public_resource(public_url: str) -> str | None:
    """Return the resource that the public URL identifies itself as, if reachable."""
    request = urllib.request.Request(
        f"{public_url}/.well-known/oauth-protected-resource/mcp",
        headers={"User-Agent": "portable-cli-mcp", "ngrok-skip-browser-warning": "1"},
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            value = json.loads(response.read(65536))
    except (OSError, ValueError):
        return None
    return value.get("resource") if isinstance(value, dict) else None


class NgrokTunnel:
    def __init__(
        self, root: Path, options: Mapping[str, Any], public_url: str, port: int, *,
        fetch: Callable[[str], str | None] = fetch_public_resource,
    ) -> None:
        self.root, self.public_url, self.port = root, public_url, port
        self._fetch = fetch
        command = resolve_command(options.get("command", "ngrok"), root)
        executable = shutil.which(command)
        if executable is None:
            raise ConfigError(f"ngrok was not found: {command}")
        self._argv = (executable, *options.get("args", ()))
        self._auth_config = default_ngrok_config()
        if not self._auth_config.is_file():
            raise ConfigError(
                f"ngrok is not signed in on this PC ({self._auth_config} is missing); "
                "run `ngrok config add-authtoken` in a terminal"
            )
        self._supervisor: Supervisor | None = None
        self._scratch: tempfile.TemporaryDirectory | None = None

    async def start(self, timeout: float = 30.0) -> None:
        """Open the tunnel and prove that the public URL reaches this server."""
        # Host-local and removed on stop: ngrok may write its token to its log.
        self._scratch = tempfile.TemporaryDirectory(prefix="portable-cli-mcp-ngrok-", ignore_cleanup_errors=True)
        config = Path(self._scratch.name) / "agent.yml"
        # JSON is valid YAML. The inspector is off because it would keep request
        # bodies and access tokens readable on a local web page.
        config.write_text(json.dumps({"version": 3, "agent": {
            "web_addr": False, "inspect_db_size": -1, "update_check": False,
            "log": str(self._log), "log_format": "json", "log_level": "info",
        }}), encoding="utf-8")
        self._supervisor = Supervisor([ChildSpec(
            name="tunnel-ngrok",
            argv=(*self._argv, "http", f"http://127.0.0.1:{self.port}", "--url", self.public_url,
                  "--config", str(self._auth_config), "--config", str(config)),
            cwd=self.root, max_restarts=3,
        )], shutdown_grace_seconds=1.0)
        try:
            await self._supervisor.start()
            async with asyncio.timeout(timeout):
                while await asyncio.to_thread(self._fetch, self.public_url) != f"{self.public_url}/mcp":
                    if self._error_code() or not self.alive:
                        raise TunnelError(self._explain("ngrok could not open the tunnel"))
                    await asyncio.sleep(1.0)
        except TimeoutError:
            message = self._explain(f"{self.public_url} did not reach this server within {timeout:.0f} seconds")
            await self.stop()
            raise TunnelError(message) from None
        except BaseException:
            await self.stop()
            raise

    @property
    def _log(self) -> Path:
        assert self._scratch is not None
        return Path(self._scratch.name) / "ngrok.log"

    @property
    def alive(self) -> bool:
        """False once the agent has used up its restarts."""
        return self._supervisor is not None and self._supervisor.statuses[0].state != "unavailable"

    async def wait_failed(self) -> None:
        """Return only when the tunnel is lost for good."""
        while self.alive:
            await asyncio.sleep(0.5)

    def _error_code(self) -> str | None:
        try:
            codes = re.findall(r"ERR_NGROK_\d+", self._log.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            return None
        return codes[-1] if codes else None

    def _explain(self, summary: str) -> str:
        # Only the code is quoted: the surrounding log text can contain the token.
        code = self._error_code()
        if code is None:
            return summary
        return f"{summary}: {_ERROR_HINTS.get(code, 'see https://ngrok.com/docs/errors/' + code.lower())} ({code})"

    def failure(self) -> TunnelError:
        return TunnelError(self._explain("the ngrok tunnel stopped"))

    async def stop(self) -> None:
        supervisor, self._supervisor = self._supervisor, None
        if supervisor is not None:
            await supervisor.stop()
        scratch, self._scratch = self._scratch, None
        if scratch is not None:
            scratch.cleanup()
