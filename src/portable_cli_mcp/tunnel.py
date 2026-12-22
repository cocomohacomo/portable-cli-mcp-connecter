"""Lifecycle of the ngrok agent that publishes the loopback MCP endpoint.

The agent runs under the Guardian like every other child, so it never outlives
this process. The ngrok authtoken stays in ngrok's own configuration file on
the host. Only the start/stop window reads it, when its owner asks to see it;
it is never copied to the USB drive, logged or used here.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import ssl
import tempfile
import urllib.error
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


def read_ngrok_authtoken() -> str | None:
    """The token saved on this host, for showing it to its owner and nothing else."""
    try:
        text = default_ngrok_config().read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return None
    found = re.search(r"""^[ \t]*authtoken[ \t]*:[ \t]*(["']?)([A-Za-z0-9_-]+)\1[ \t]*(?:#.*)?$""", text, re.MULTILINE)
    return found.group(2) if found else None


def _tls_context() -> ssl.SSLContext:
    """Verify certificates the way the operating system does, when possible.

    Windows downloads root certificates on demand for browsers but not for
    Python, so a valid public certificate can look untrusted to plain ssl.
    truststore is installed together with the Claude Agent SDK.
    """
    try:
        import truststore
    except ImportError:
        return ssl.create_default_context()
    return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)


def fetch_public_resource(public_url: str) -> str:
    """Return the resource that the public URL identifies itself as.

    Raises TunnelError with the reason while the URL does not reach an MCP server.
    """
    request = urllib.request.Request(
        f"{public_url}/.well-known/oauth-protected-resource/mcp",
        headers={"User-Agent": "portable-cli-mcp", "ngrok-skip-browser-warning": "1"},
    )
    try:
        with urllib.request.urlopen(request, timeout=10, context=_tls_context()) as response:
            value = json.loads(response.read(65536))
    except urllib.error.HTTPError as exc:
        code = exc.headers.get("ngrok-error-code") if exc.headers else None
        source = f"ngrok ({code})" if code else "this server or something in between"
        raise TunnelError(f"HTTP {exc.code} from {source}") from exc
    except urllib.error.URLError as exc:
        raise TunnelError(f"{type(exc.reason).__name__}: {exc.reason}") from exc
    except (OSError, ValueError) as exc:
        raise TunnelError(f"{type(exc).__name__}: {exc}") from exc
    if not isinstance(value, dict) or not isinstance(value.get("resource"), str):
        raise TunnelError("the reply was not the expected metadata")
    return value["resource"]


class NgrokTunnel:
    def __init__(
        self, root: Path, options: Mapping[str, Any], public_url: str, port: int, *,
        fetch: Callable[[str], str] = fetch_public_resource,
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

    async def start(self, timeout: float = 60.0) -> None:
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
        reason = "not checked yet"
        self._supervisor = Supervisor([ChildSpec(
            name="tunnel-ngrok",
            argv=(*self._argv, "http", f"http://127.0.0.1:{self.port}", "--url", self.public_url,
                  "--config", str(self._auth_config), "--config", str(config)),
            cwd=self.root, max_restarts=3,
        )], shutdown_grace_seconds=1.0)
        try:
            await self._supervisor.start()
            async with asyncio.timeout(timeout):
                while True:
                    try:
                        resource = await asyncio.to_thread(self._fetch, self.public_url)
                        if resource == f"{self.public_url}/mcp":
                            return
                        reason = f"it is answered by another server ({resource[:200]})"
                    except TunnelError as exc:
                        reason = str(exc)
                    if self._error_code() or not self.alive:
                        raise TunnelError(self._explain("ngrok could not open the tunnel"))
                    await asyncio.sleep(1.0)
        except TimeoutError:
            message = self._explain(f"{self.public_url} did not reach this server within {timeout:.0f} seconds")
            message += f"\n  last check: {reason}\n  ngrok log: {self._log_summary()}"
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

    def _log_summary(self) -> str:
        """The latest ngrok messages, without anything that could be a token."""
        try:
            lines = self._log.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return "no log was written"
        messages: list[str] = []
        for line in lines:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if not isinstance(entry, dict):
                continue
            error = entry.get("err")
            text = str(entry.get("msg", "")) + (f" ({error})" if error not in (None, "", "<nil>") else "")
            text = re.sub(r"[A-Za-z0-9_-]{30,}", "[REDACTED]", " ".join(text.split()))[:300]
            if text and text not in messages:
                messages.append(text)
        return " | ".join(messages[-8:]) or "empty"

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
