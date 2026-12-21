"""Small operational CLI for initializing and checking a portable runtime."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import __version__
from .config import ConfigError, discover_portable_root, initialize_layout, load_config
from .store import StateStore


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="portable-cli-mcp")
    parser.add_argument("--root", help="Portable runtime root (defaults to PORTABLE_CLI_MCP_HOME or cwd)")
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="Create the portable directory layout and default config")
    commands.add_parser("doctor", help="Validate configuration and persistent state")
    commands.add_parser("status", help="Show local runtime readiness")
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
        store = StateStore(root / config.data_dir / "runtime.sqlite3",
                           busy_timeout_ms=config.store_busy_timeout_ms)
        integrity = store.integrity_check()
        report = {
            "version": __version__,
            "root": str(root),
            "state_store": "ok" if integrity == ["ok"] else "error",
            "database_integrity": integrity,
            "adapters_configured": sorted(config.adapters),
            "ready": integrity == ["ok"],
        }
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["ready"] else 2
    except (ConfigError, OSError, RuntimeError) as exc:
        print(f"portable-cli-mcp: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
