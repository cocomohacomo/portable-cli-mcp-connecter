"""Safe, non-interactive discovery of installed provider interfaces.

Detection is not proof that a feature works. All discovered operations remain
UNKNOWN until a provider-specific protocol handshake and behavioral test pass.
"""
from __future__ import annotations

import getpass
import hashlib
import importlib.util
import json
import os
import platform
import shutil
import subprocess
from pathlib import Path
from typing import Any, Callable

from ..capabilities import Capability, CapabilityStatus, ProviderCapabilities


def _default_run(argv: list[str], **kwargs):
    return subprocess.run(
        argv, capture_output=True, text=True, encoding="utf-8",
        errors="replace", shell=False, check=False, **kwargs,
    )


def _version(command: str, *, which: Callable[[str], str | None], run: Callable = _default_run) -> tuple[str | None, str]:
    executable = which(command)
    if not executable:
        return None, "not-installed"
    try:
        result = run([executable, "--version"], timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return executable, "version-probe-failed"
    output = (result.stdout or result.stderr or "").strip().replace("\r", " ").replace("\n", " ")
    output = output[:200]
    if result.returncode != 0 or not output:
        return executable, "version-unknown"
    return executable, output


def resolve_command(command: str, base: str | Path | None = None) -> str:
    """Anchor a relative path such as ``bin/claude`` to the portable root.

    A bare name is left alone so that it is still looked up on PATH.
    """
    if "/" not in command and "\\" not in command:
        return command
    path = Path(command).expanduser()
    return str(path if path.is_absolute() else Path(base or Path.cwd()).resolve() / path)


def identify_cli(
    command: str | None, settings: dict[str, Any], *, run: Callable = _default_run
) -> tuple[str | None, str, str]:
    """Return (executable, version, environment fingerprint) for one CLI.

    The fingerprint covers what a behavioral verification depends on: the CLI
    build, the adapter settings, and the host account that holds the sign-in.
    The path is excluded because a USB drive letter may change. The fingerprint
    is empty when the CLI cannot be identified.
    """
    executable = shutil.which(command) if command else None
    if executable is None:
        return None, "not-installed", ""
    try:
        result = run([executable, "--version"], timeout=20)
        size = os.path.getsize(executable)
    except (OSError, subprocess.TimeoutExpired):
        return executable, "version-probe-failed", ""
    version = " ".join((result.stdout or result.stderr or "").split())[:200]
    if result.returncode != 0 or not version:
        return executable, "version-unknown", ""
    try:
        user = getpass.getuser()
    except (ImportError, KeyError, OSError):
        user = ""
    identity = [version, size, platform.system(), platform.machine(), platform.node(), user, settings]
    raw = json.dumps(identity, sort_keys=True, ensure_ascii=False, default=str)
    return executable, version, hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _capabilities(interface: str) -> tuple[Capability, ...]:
    # IDs are intentionally granular. No generic prompt-only proxy is implied.
    entries = (
        ("session.send", "Create/send prompt"),
        ("session.stream", "Stream native events"),
        ("session.list", "List sessions"),
        ("session.resume", "Resume session"),
        ("session.fork", "Fork session"),
        ("session.cancel", "Cancel turn"),
        ("permission.request", "Native permission requests"),
        ("tools.invoke", "Native tool execution"),
        ("files.diff", "File diffs and edits"),
        ("terminal.io", "Terminal input/output"),
        ("elicitation", "Interactive questions and forms"),
        ("hooks", "Lifecycle hooks"),
        ("skills", "Skills and commands"),
        ("plugins", "Plugin management"),
        ("mcp.connect", "Provider-side MCP connections"),
    )
    return tuple(
        Capability(
            capability_id=capability_id,
            title=title,
            status=CapabilityStatus.UNKNOWN,
            interface=interface,
            limitations=("Requires provider-specific handshake and behavioral verification",),
            evidence=("official-interface-probe-only",),
        )
        for capability_id, title in entries
    )


def detect_claude(
    *, command: str = "claude", which: Callable[[str], str | None] = shutil.which,
    run: Callable = _default_run,
    sdk_available: bool | None = None,
) -> ProviderCapabilities:
    executable, version = _version(command, which=which, run=run)
    if sdk_available is None:
        try:
            sdk_available = importlib.util.find_spec("claude_agent_sdk") is not None
        except (ImportError, ValueError):
            sdk_available = False
    interface = "agent-sdk" if sdk_available else "claude-cli-probe"
    diagnostics = [
        "binary=present" if executable else "binary=missing",
        "agent_sdk=present" if sdk_available else "agent_sdk=missing",
        "feature_status=unknown_until_live_verification",
    ]
    return ProviderCapabilities(
        provider_id="claude",
        provider_version=version,
        adapter_version="0.1.0",
        primary_interface=interface,
        capabilities=_capabilities(interface),
        diagnostics=tuple(diagnostics),
    )


def detect_antigravity(
    *, command: str = "agy", which: Callable[[str], str | None] = shutil.which,
    run: Callable = _default_run,
) -> ProviderCapabilities:
    executable, version = _version(command, which=which, run=run)
    acp_available = False
    diagnostics = [
        "binary=present" if executable else "binary=missing",
    ]
    if executable:
        try:
            result = run([executable, "acp", "--help"], timeout=5)
            acp_available = result.returncode == 0
            diagnostics.append("acp_help=available" if acp_available else "acp_help=unverified")
        except (OSError, subprocess.TimeoutExpired):
            diagnostics.append("acp_help=probe_failed")
    else:
        diagnostics.append("acp_help=not_probed")
    interface = "acp-stdio" if acp_available else "agy-cli-probe"
    diagnostics.append("feature_status=unknown_until_acp_handshake")
    return ProviderCapabilities(
        provider_id="antigravity",
        provider_version=version,
        adapter_version="0.1.0",
        primary_interface=interface,
        capabilities=_capabilities(interface),
        diagnostics=tuple(diagnostics),
    )
