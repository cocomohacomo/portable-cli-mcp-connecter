"""Small operational CLI for initializing and checking a portable runtime."""

from __future__ import annotations

import argparse
import dataclasses
import getpass
import asyncio
import json
import os
import socket
import sqlite3
import sys
import threading
from collections.abc import Callable, Sequence
from pathlib import Path

from . import __version__
from .config import ConfigError, discover_portable_root, initialize_layout, load_config
from .runtime import Runtime
from .verification import DEFAULT_PROBES, PROBES


DEFAULT_PORT = 8765


def free_port(preferred: int = DEFAULT_PORT) -> int:
    """Clients only see the tunnel's URL, so behind it any free port will do."""
    for port in (preferred, 0):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            try:
                probe.bind(("127.0.0.1", port))
            except OSError:
                continue
            return probe.getsockname()[1]
    raise OSError("no free local port")


def _prompt_secret(prompt: str) -> str:
    """Read a secret only from an interactive terminal, with echo disabled."""
    if not sys.stdin.isatty():
        raise RuntimeError("credential commands require an interactive terminal; redirected input is refused")
    return getpass.getpass(prompt)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="portable-cli-mcp")
    parser.add_argument("--root", help="Portable runtime root (defaults to PORTABLE_CLI_MCP_HOME or cwd)")
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="Create the portable directory layout and default config")
    commands.add_parser("doctor", help="Validate configuration and persistent state")
    commands.add_parser("status", help="Show local runtime readiness")
    commands.add_parser("probe", help="Detect installed Claude/Antigravity interfaces and persist capability inventory")
    verify = commands.add_parser(
        "verify",
        help="Send one real test prompt to a configured CLI and publish the capability only if it works",
    )
    verify.add_argument("provider", choices=("claude", "antigravity"))
    verify.add_argument("--capability", choices=sorted(PROBES), help="Check only this one")
    verify.add_argument("--timeout", type=float, default=180.0, help="Seconds to wait for the reply (1..3600)")
    commands.add_parser("supervise", help="Run configured adapter processes under the supervisor")
    serve = commands.add_parser("serve", help="Run the authenticated MCP Streamable HTTP endpoint on loopback")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int,
                       help=f"Local port (default {DEFAULT_PORT}; with --tunnel, any free one if that is taken)")
    serve.add_argument("--public-url", help="HTTPS origin of the tunnel (https://host); enables OAuth for Claude on the web")
    serve.add_argument("--tunnel", action="store_true",
                       help="Open the ngrok tunnel from config/runtime.json once the server is ready")
    serve.add_argument("--verify-missing", action="store_true",
                       help="First run `verify` for configured CLIs that have not passed it with these settings")
    serve.add_argument("--stop-with-stdin", action="store_true",
                       help="Shut down when standard input closes (used by the start/stop window)")
    issue = commands.add_parser("token-issue", help="Issue a scoped bearer token (shown once)")
    issue.add_argument("--scope", action="append", required=True, help="Capability scope; repeat as needed")
    issue.add_argument("--ttl", type=int, help="Lifetime in seconds (60..31536000)")
    revoke = commands.add_parser("token-revoke", help="Revoke a token by token ID")
    revoke.add_argument("token_id")
    oauth_code = commands.add_parser("oauth-code", help="Issue a one-time code that approves one Claude web connection")
    oauth_code.add_argument("--scope", action="append", required=True, help="Capability scope to grant; repeat as needed")
    commands.add_parser("oauth-list", help="List active OAuth connections")
    oauth_revoke = commands.add_parser("oauth-revoke", help="Disconnect one OAuth connection, or all of them")
    oauth_target = oauth_revoke.add_mutually_exclusive_group(required=True)
    oauth_target.add_argument("grant_id", nargs="?")
    oauth_target.add_argument("--all", action="store_true")
    credential_set = commands.add_parser("credential-set", help="Store an MCP credential in the host OS secure store (prompted, never passed as an argument)")
    credential_set.add_argument("credential_id")
    credential_rotate = commands.add_parser("credential-rotate", help="Rotate an existing MCP credential in the host OS secure store")
    credential_rotate.add_argument("credential_id")
    credential_status = commands.add_parser("credential-status", help="Show whether a host-stored MCP credential reference exists")
    credential_status.add_argument("credential_id")
    credential_delete = commands.add_parser("credential-delete", help="Delete a host-stored MCP credential")
    credential_delete.add_argument("credential_id")
    credential_delete.add_argument("--yes", action="store_true", help="Skip the interactive deletion confirmation")
    commands.add_parser("approval-list", help="List pending human approval requests")
    decide = commands.add_parser("approval-decide", help="Approve or deny a pending request")
    decide.add_argument("approval_id")
    decide.add_argument("--allow", action="store_true", help="Approve (default is deny)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "init" and args.root:
            Path(args.root).expanduser().mkdir(parents=True, exist_ok=True)
        root = discover_portable_root(args.root)
        if args.command == "init":
            initialize_layout(root)
            print(f"Initialized portable runtime at {root}")
            return 0
        config = load_config(root)
        if args.command == "verify":
            if args.provider not in config.workers:
                raise ConfigError(f"provider {args.provider!r} is not listed under workers in config/runtime.json")
            if not 1 <= args.timeout <= 3600:
                raise ValueError("--timeout must be between 1 and 3600 seconds")
            # Another provider's broken setup must not block this verification.
            config = dataclasses.replace(
                config, adapters={}, workers={args.provider: config.workers[args.provider]}
            )
            capabilities = (args.capability,) if args.capability else DEFAULT_PROBES[args.provider]
            outcomes = asyncio.run(_verify(Runtime(root, config), args.provider, capabilities, args.timeout))
            verified = all(outcome.verified for outcome in outcomes)
            print(json.dumps({
                "provider_id": args.provider, "verified": verified,
                "checks": [{"capability_id": outcome.capability_id, "verified": outcome.verified,
                            "detail": outcome.detail} for outcome in outcomes],
            }, ensure_ascii=False, indent=2))
            return 0 if verified else 1
        runtime = Runtime(root, config)
        if args.command == "probe":
            from .providers.detection import detect_antigravity, detect_claude, resolve_command

            def configured(provider: str, option: str, default: str) -> str:
                options = config.workers.get(provider, {}).get("options", {})
                return resolve_command(options.get(option, default), root)

            manifests = (
                detect_claude(command=configured("claude", "cli_path", "claude")),
                detect_antigravity(command=configured("antigravity", "command", "agy")),
            )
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
        if args.command.startswith("credential-"):
            from .security import HostCredentialBroker
            credentials = HostCredentialBroker()
            credential_id = args.credential_id
            if args.command == "credential-set":
                if credentials.exists("mcp", credential_id):
                    raise ValueError("credential already exists; use credential-rotate")
                secret = _prompt_secret("New MCP credential: ")
                confirmation = _prompt_secret("Confirm MCP credential: ")
                if secret != confirmation:
                    raise ValueError("credential confirmation did not match")
                credentials.set("mcp", credential_id, secret)
                print(json.dumps({"stored": True, "provider": "mcp", "credential_id": credential_id}))
                return 0
            if args.command == "credential-rotate":
                previous = credentials.get("mcp", credential_id)
                if previous is None:
                    raise ValueError("credential does not exist; use credential-set")
                secret = _prompt_secret("New MCP credential: ")
                confirmation = _prompt_secret("Confirm new MCP credential: ")
                if secret != confirmation:
                    raise ValueError("credential confirmation did not match")
                rotated = credentials.rotate(
                    "mcp", credential_id, secret, expected_previous=previous
                )
                print(json.dumps({"rotated": rotated, "provider": "mcp", "credential_id": credential_id}))
                return 0
            if args.command == "credential-status":
                print(json.dumps({"provider": "mcp", "credential_id": credential_id,
                                  "exists": credentials.exists("mcp", credential_id)}))
                return 0
            if args.command == "credential-delete":
                if not args.yes:
                    answer = input(f"Delete host-stored MCP credential {credential_id!r}? [y/N] ")
                    if answer.strip().lower() not in {"y", "yes"}:
                        print(json.dumps({"deleted": False, "cancelled": True}))
                        return 1
                print(json.dumps({"deleted": credentials.delete("mcp", credential_id)}))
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
        if args.command.startswith("oauth-"):
            from .oauth import OWNER_CODE_TTL, OAuthStore
            oauth_store = OAuthStore(runtime.data_dir / "security.sqlite3")
            if args.command == "oauth-code":
                print(json.dumps({"code": oauth_store.issue_owner_code(args.scope),
                                  "expires_in_seconds": OWNER_CODE_TTL,
                                  "warning": "Enter this code only on a connection page you opened yourself."}))
            elif args.command == "oauth-list":
                print(json.dumps(oauth_store.grants(), ensure_ascii=False, indent=2))
            else:
                print(json.dumps({"revoked": oauth_store.revoke(None if args.all else args.grant_id)}))
            return 0
        if args.command == "approval-list":
            print(json.dumps(runtime.approval_broker.pending(), ensure_ascii=False, indent=2))
            return 0
        if args.command == "approval-decide":
            changed = runtime.approval_broker.decide(args.approval_id, allow=args.allow)
            print(json.dumps({"decision_recorded": changed, "allow": args.allow}))
            return 0 if changed else 2
        if args.command == "serve":
            port = args.port
            if port is None:
                port = free_port() if args.tunnel else DEFAULT_PORT
            asyncio.run(_serve(runtime, args.host, port, args.public_url, use_tunnel=args.tunnel,
                               stop_with_stdin=args.stop_with_stdin,
                               verify_missing=args.verify_missing))
            return 0
        report = runtime.status() if args.command == "status" else runtime.health()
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


async def _verify(runtime: Runtime, provider: str, capabilities: Sequence[str], timeout: float):
    await runtime.start()
    try:
        outcomes = []
        for capability in capabilities:
            outcomes.append(await runtime.adapter_host.verify_capability(
                provider, capability, timeout_seconds=timeout))
            if not outcomes[-1].verified:
                break  # The later checks build on this one.
        return outcomes
    finally:
        await runtime.stop()


def _on_stdin_closed(callback: Callable[[], object]) -> None:
    """Call back once the process that holds the other end of stdin closes it or dies."""
    # Child processes must not inherit a pipe that is being read: on Windows they
    # would hang on it while starting. They get the null device instead.
    pipe = os.dup(0)
    null = os.open(os.devnull, os.O_RDONLY)
    os.dup2(null, 0)
    os.close(null)

    def watch() -> None:
        try:
            while os.read(pipe, 4096):
                pass
        except OSError:
            pass
        try:
            callback()
        except RuntimeError:
            pass  # The event loop has already closed.

    threading.Thread(target=watch, name="stdin-watch", daemon=True).start()


async def _serve(
    runtime: Runtime, host: str, port: int, public_url: str | None = None, *, use_tunnel: bool = False,
    stop_with_stdin: bool = False, verify_missing: bool = False,
) -> None:
    import signal
    from .gateway import MCPGatewayService
    from .http_transport import MCPStreamableHTTPServer
    from .oauth import OAuthProvider, OAuthStore
    from .takeover import wait_for_stop_request
    from .tunnel import NgrokTunnel

    # Validate the public URL and the tunnel setup before any process is started.
    if use_tunnel:
        if not runtime.config.tunnel:
            raise ConfigError("--tunnel needs a tunnel section in config/runtime.json")
        public_url = public_url or runtime.config.tunnel.get("public_url")
        if public_url is None:
            raise ConfigError("--tunnel needs tunnel.public_url in config/runtime.json, or --public-url")
    oauth = None if public_url is None else OAuthProvider(
        OAuthStore(runtime.data_dir / "security.sqlite3"), public_url)
    tunnel = NgrokTunnel(runtime.root, runtime.config.tunnel, oauth.issuer, port) if use_tunnel else None
    loop = asyncio.get_running_loop()
    stopped = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stopped.set)
        except (NotImplementedError, RuntimeError):
            pass
    if stop_with_stdin:
        _on_stdin_closed(lambda: loop.call_soon_threadsafe(stopped.set))
    await runtime.start()
    gateway = MCPGatewayService(runtime.capabilities, runtime.bridge,
                                lambda token, scope: runtime.token_broker.authorize(token, scope)
                                or (oauth is not None and oauth.authorize(token, scope)),
                                approvals=runtime.approval_broker,
                                remote_approvals=runtime.config.remote_approvals)
    server = MCPStreamableHTTPServer(gateway, host=host, port=port, oauth=oauth,
                                     session_db=runtime.data_dir / "security.sqlite3",
                                     token_validator=lambda token: runtime.token_broker.authenticate(token)
                                     and runtime.token_broker.authorize(token, "mcp:connect"))

    async def stop_on_request() -> None:
        await wait_for_stop_request(runtime.data_dir, runtime.status_registry.instance_id)
        stopped.set()

    waiters: set[asyncio.Task] = {asyncio.create_task(stopped.wait()), asyncio.create_task(stop_on_request())}
    try:
        if verify_missing:
            checking = asyncio.create_task(_verify_missing(runtime))
            waiters.add(checking)
            await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
            if not checking.done():
                return
            waiters.discard(checking)
            checking.result()
        await server.start()
        if tunnel is not None:
            # Opened last and closed first, so the public URL never points at nothing.
            opening = asyncio.create_task(tunnel.start())
            waiters.add(opening)
            await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
            if not opening.done():
                return
            waiters.discard(opening)
            opening.result()
            waiters.add(asyncio.create_task(tunnel.wait_failed()))
        print(json.dumps({"state": "serving", "address": f"{host}:{port}",
                          "public_mcp_url": None if oauth is None else oauth.resource,
                          "tunnel": None if tunnel is None else "ngrok",
                          "tools": [f"{item.provider_id}:{capability.capability_id}"
                                    for item in runtime.capabilities.list_providers()
                                    for capability in item.capabilities if capability.executable],
                          "transport": "MCP Streamable HTTP JSON/SSE",
                          "sse": "authenticated session event stream with Last-Event-ID replay"}, ensure_ascii=False), flush=True)
        await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
        if not stopped.is_set():
            assert tunnel is not None
            raise tunnel.failure()
    finally:
        for waiter in waiters:
            waiter.cancel()
        await asyncio.gather(*waiters, return_exceptions=True)
        if tunnel is not None:
            await tunnel.stop()
        await server.close()
        await gateway.close()
        backup = await runtime.stop()
        print(json.dumps({"state": "stopped", "backup": str(backup)}, ensure_ascii=False), flush=True)


async def _verify_missing(runtime: Runtime) -> None:
    """Publish what works now; a CLI that fails stays hidden and does not stop the others."""
    for provider_id in runtime.config.workers:
        for capability_id in DEFAULT_PROBES[provider_id]:
            try:
                capability = runtime.capabilities.get_provider(provider_id).get(capability_id)
                if capability is not None and capability.executable:
                    continue
                print(json.dumps({"state": "verifying", "provider": provider_id,
                                  "capability": capability_id}), flush=True)
                outcome = await runtime.adapter_host.verify_capability(provider_id, capability_id)
                verified, detail = outcome.verified, outcome.detail
            except Exception as exc:
                verified, detail = False, f"{type(exc).__name__}: {exc}"
            print(json.dumps({"state": "verified" if verified else "unverified", "provider": provider_id,
                              "capability": capability_id, "detail": detail}, ensure_ascii=False), flush=True)
            if not verified:
                break  # The later checks build on this one.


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
