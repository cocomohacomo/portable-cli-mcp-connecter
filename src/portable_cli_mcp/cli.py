"""Small operational CLI for initializing and checking a portable runtime."""

from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
import sys
from pathlib import Path

from . import __version__
from .config import ConfigError, discover_portable_root, initialize_layout, load_config
from .runtime import Runtime


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="portable-cli-mcp")
    parser.add_argument("--root", help="Portable runtime root (defaults to PORTABLE_CLI_MCP_HOME or cwd)")
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="Create the portable directory layout and default config")
    commands.add_parser("doctor", help="Validate configuration and persistent state")
    commands.add_parser("status", help="Show local runtime readiness")
    commands.add_parser("probe", help="Detect installed Claude/Antigravity interfaces and persist capability inventory")
    commands.add_parser("supervise", help="Run configured adapter processes under the supervisor")
    serve = commands.add_parser("serve", help="Run the authenticated MCP Streamable HTTP endpoint on loopback")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8765)
    issue = commands.add_parser("token-issue", help="Issue a scoped bearer token (shown once)")
    issue.add_argument("--scope", action="append", required=True, help="Capability scope; repeat as needed")
    issue.add_argument("--ttl", type=int, help="Lifetime in seconds (60..31536000)")
    revoke = commands.add_parser("token-revoke", help="Revoke a token by token ID")
    revoke.add_argument("token_id")
    commands.add_parser("approval-list", help="List pending human approval requests")
    decide = commands.add_parser("approval-decide", help="Approve or deny a pending request")
    decide.add_argument("approval_id")
    decide.add_argument("--allow", action="store_true", help="Approve (default is deny)")
    decide.add_argument("--decision-json", help="Optional JSON object with structured elicitation content")
    credential_set = commands.add_parser("credential-set", help="Store a secret in the host OS secure credential store")
    credential_set.add_argument("provider")
    credential_set.add_argument("credential_id")
    credential_check = commands.add_parser("credential-check", help="Check whether a host credential exists without revealing it")
    credential_check.add_argument("provider")
    credential_check.add_argument("credential_id")
    credential_delete = commands.add_parser("credential-delete", help="Delete a host credential")
    credential_delete.add_argument("provider")
    credential_delete.add_argument("credential_id")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        root = discover_portable_root(args.root)
        if args.command == "init":
            initialize_layout(root)
            print(f"Initialized portable runtime at {root}")
            return 0
        config = load_config(root)
        runtime = Runtime(root, config)
        if args.command == "probe":
            from .providers.detection import detect_antigravity, detect_claude

            manifests = (detect_claude(), detect_antigravity())
            reports = []
            for manifest in manifests:
                persisted = runtime.store.save_capability_manifest(manifest.to_dict())
                runtime.capabilities.register(manifest, replace=True)
                reports.append({
                    "provider": manifest.provider_id,
                    "version": manifest.provider_version,
                    "interface": manifest.primary_interface,
                    "capabilities": len(manifest.capabilities),
                    "verified_available": sum(item.executable for item in manifest.capabilities),
                    "history_changed": persisted["changed"],
                    "diagnostics": list(manifest.diagnostics),
                })
            print(json.dumps({"providers": reports}, ensure_ascii=False, indent=2))
            return 0
        if args.command == "supervise":
            asyncio.run(_supervise(runtime))
            return 0
        if args.command == "token-issue":
            token, token_id = runtime.token_broker.issue(args.scope, ttl_seconds=args.ttl)
            print(json.dumps({"token": token, "token_id": token_id,
                              "warning": "Store this token securely; it will not be shown again."},
                             ensure_ascii=False))
            return 0
        if args.command == "token-revoke":
            print(json.dumps({"revoked": runtime.token_broker.revoke(args.token_id)}))
            return 0
        if args.command == "approval-list":
            print(json.dumps(runtime.approval_broker.pending(), ensure_ascii=False, indent=2))
            return 0
        if args.command in {"credential-set", "credential-check", "credential-delete"}:
            from getpass import getpass
            from .security import HostCredentialBroker
            broker = HostCredentialBroker()
            if args.command == "credential-set":
                secret = getpass("Credential (input hidden): ")
                confirmation = getpass("Confirm credential: ")
                if not secret or secret != confirmation:
                    raise ValueError("credential is empty or confirmation did not match")
                broker.set(args.provider, args.credential_id, secret)
                print(json.dumps({"stored": True, "provider": args.provider,
                                  "credential_id": args.credential_id}))
                return 0
            if args.command == "credential-check":
                exists = broker.exists(args.provider, args.credential_id)
                print(json.dumps({"exists": exists, "provider": args.provider,
                                  "credential_id": args.credential_id}))
                return 0 if exists else 2
            deleted = broker.delete(args.provider, args.credential_id)
            print(json.dumps({"deleted": deleted, "provider": args.provider,
                              "credential_id": args.credential_id}))
            return 0 if deleted else 2
        if args.command == "approval-decide":
            decision = None
            if args.decision_json:
                decision = json.loads(args.decision_json)
                if not isinstance(decision, dict):
                    raise ValueError("--decision-json must be a JSON object")
            changed = runtime.approval_broker.decide(
                args.approval_id, allow=args.allow, decision=decision
            )
            print(json.dumps({"decision_recorded": changed, "allow": args.allow}))
            return 0 if changed else 2
        if args.command == "serve":
            asyncio.run(_serve(runtime, args.host, args.port))
            return 0
        report = runtime.health()
        report.update({
            "version": __version__,
            "root": str(root),
            "adapters_configured": sorted(config.adapters),
        })
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["ready"] else 2
    except (ConfigError, OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
        print(f"portable-cli-mcp: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


async def _serve(runtime: Runtime, host: str, port: int) -> None:
    import signal
    from .gateway import MCPGatewayService
    from .http_transport import MCPStreamableHTTPServer

    loop = asyncio.get_running_loop()
    stopped = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stopped.set)
        except (NotImplementedError, RuntimeError):
            pass
    await runtime.start()
    gateway = MCPGatewayService(runtime.capabilities, runtime.bridge,
                                runtime.token_broker.authorize)
    server = MCPStreamableHTTPServer(gateway, host=host, port=port,
                                     token_validator=lambda token: runtime.token_broker.authenticate(token)
                                     and runtime.token_broker.authorize(token, "mcp:connect"))
    try:
        await server.start()
        print(json.dumps({"state": "serving", "address": f"{host}:{port}",
                          "transport": "MCP Streamable HTTP JSON/SSE",
                          "sse": "authenticated session event stream with Last-Event-ID replay"}, ensure_ascii=False), flush=True)
        await stopped.wait()
    finally:
        await server.close()
        backup = await runtime.stop()
        print(json.dumps({"state": "stopped", "backup": str(backup)}, ensure_ascii=False), flush=True)


async def _supervise(runtime: Runtime) -> None:
    import signal

    loop = asyncio.get_running_loop()
    stopped = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stopped.set)
        except (NotImplementedError, RuntimeError):
            pass
    await runtime.start()
    print(json.dumps(runtime.health(), ensure_ascii=False), flush=True)
    try:
        await stopped.wait()
    finally:
        backup = await runtime.stop()
        print(json.dumps({"state": "stopped", "backup": str(backup)}, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    raise SystemExit(main())
