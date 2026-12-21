"""Small operational CLI for initializing and checking a portable runtime."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from . import __version__
from .config import ConfigError, discover_portable_root, initialize_layout, load_config
from .store import StateStore
from .runtime import Runtime


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="portable-cli-mcp")
    parser.add_argument("--root", help="Portable runtime root (defaults to PORTABLE_CLI_MCP_HOME or cwd)")
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="Create the portable directory layout and default config")
    commands.add_parser("doctor", help="Validate configuration and persistent state")
    commands.add_parser("status", help="Show local runtime readiness")
    commands.add_parser("supervise", help="Run configured adapter processes under the supervisor")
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
        if args.command == "supervise":
            asyncio.run(_supervise(runtime))
            return 0
        report = runtime.health()
        report.update({
            "version": __version__,
            "root": str(root),
            "adapters_configured": sorted(config.adapters),
        })
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["ready"] else 2
    except (ConfigError, OSError, RuntimeError) as exc:
        print(f"portable-cli-mcp: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())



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
