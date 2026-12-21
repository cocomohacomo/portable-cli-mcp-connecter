"""Safe, non-interactive discovery of installed provider interfaces.

Detection is not proof that a feature works. All discovered operations remain
UNKNOWN until a provider-specific protocol handshake and behavioral test pass.
"""
from __future__ import annotations

import importlib.util
import shutil
import subprocess
from dataclasses import dataclass
from typing import Callable

from ..capabilities import Capability, CapabilityStatus, ProviderCapabilities


@dataclass(frozen=True, slots=True)
class ProbeCommand:
    argv: tuple[str, ...]
    returncode: int
    output: str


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
    *, which: Callable[[str], str | None] = shutil.which,
    run: Callable = _default_run,
    sdk_available: bool | None = None,
) -> ProviderCapabilities:
    executable, version = _version("claude", which=which, run=run)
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
    *, which: Callable[[str], str | None] = shutil.which,
    run: Callable = _default_run,
) -> ProviderCapabilities:
    executable, version = _version("agy", which=which, run=run)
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
