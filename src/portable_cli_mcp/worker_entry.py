"""Fixed-entrypoint isolated provider worker.

Startup secrets and provider options arrive over stdin, never argv or environment.
The worker emits one bounded JSON readiness frame on stdout and keeps stdin open
as its parent-liveness channel.
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

from .worker_rpc import AdapterWorkerRPCServer


def _readline() -> str:
    return sys.stdin.readline()


async def _wait_parent_eof() -> None:
    await asyncio.to_thread(_readline)


def _adapter(config: dict[str, Any]):
    provider = config.get("provider_id")
    options = config.get("options", {})
    if not isinstance(options, dict):
        raise ValueError("worker options must be an object")
    if provider == "claude":
        from .providers.claude_sdk import ClaudeAgentSDKAdapter
        allowed = {
            "cwd", "permission_mode", "model", "max_turns", "hooks",
            "approval_timeout", "allowed_tools", "disallowed_tools", "mcp_servers",
            "setting_sources", "system_prompt", "add_dirs", "max_budget_usd",
            "fallback_model", "cli_path",
        }
        if set(options) - allowed:
            raise ValueError("unsupported Claude worker option")
        from .security import ApprovalBroker
        approval_path = config.get("approval_db_path")
        broker = ApprovalBroker(Path(approval_path)) if isinstance(approval_path, str) else None
        from .security import HostCredentialBroker
        credential_broker = HostCredentialBroker() if options.get("mcp_servers") else None
        return ClaudeAgentSDKAdapter(**options, approval_broker=broker, credential_broker=credential_broker)
    if provider == "antigravity":
        from .providers.antigravity_acp import AntigravityACPAdapter
        allowed = {"command", "args", "workspace", "request_timeout", "approval_timeout"}
        if set(options) - allowed:
            raise ValueError("unsupported Antigravity worker option")
        from .security import ApprovalBroker
        approval_path = config.get("approval_db_path")
        broker = ApprovalBroker(Path(approval_path)) if isinstance(approval_path, str) else None
        return AntigravityACPAdapter(**options, approval_broker=broker)
    raise ValueError("unsupported provider_id")


async def _run() -> int:
    raw = await asyncio.to_thread(_readline)
    if not raw or len(raw.encode("utf-8")) > 256_000:
        return 64
    try:
        config = json.loads(raw)
        if not isinstance(config, dict):
            raise ValueError("startup config must be an object")
        secret = config["ipc_secret"]
        if not isinstance(secret, str) or len(secret) < 32:
            raise ValueError("invalid IPC secret")
        server = AdapterWorkerRPCServer(_adapter(config), secret)
        port = await server.start()
        print(json.dumps({"ready": True, "port": port,
                          "identity": server._identity.to_dict()},
                         separators=(",", ":")), flush=True)
    except Exception as exc:
        print(json.dumps({"ready": False, "error": type(exc).__name__},
                         separators=(",", ":")), flush=True)
        return 65
    try:
        await _wait_parent_eof()
        return 0
    finally:
        await server.close()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_run()))
