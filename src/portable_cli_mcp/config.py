"""Portable-root discovery and strict, secret-free runtime configuration."""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


class ConfigError(ValueError):
    """Raised when runtime configuration is invalid."""


@dataclass(frozen=True)
class RuntimeConfig:
    schema_version: int = 1
    shutdown_grace_seconds: float = 8.0
    store_busy_timeout_ms: int = 5000
    data_dir: str = "data"
    log_dir: str = "logs"
    backup_dir: str = "backups"
    # Adapter commands are argv arrays. Shell strings are deliberately unsupported.
    adapters: dict[str, list[str]] = field(default_factory=dict)
    # Native providers run only through the fixed, isolated worker entrypoint.
    workers: dict[str, dict[str, Any]] = field(default_factory=dict)

    @classmethod
    def from_mapping(cls, value: dict[str, Any]) -> "RuntimeConfig":
        if not isinstance(value, dict):
            raise ConfigError("Configuration root must be an object")
        allowed = {item.name for item in cls.__dataclass_fields__.values()}
        unknown = set(value) - allowed
        if unknown:
            raise ConfigError(f"Unknown configuration keys: {', '.join(sorted(unknown))}")
        try:
            config = cls(**value)
        except TypeError as exc:
            raise ConfigError(str(exc)) from exc
        config.validate()
        return config

    def validate(self) -> None:
        if self.schema_version != 1:
            raise ConfigError(f"Unsupported config schema_version: {self.schema_version}")
        if not 0.1 <= self.shutdown_grace_seconds <= 120:
            raise ConfigError("shutdown_grace_seconds must be between 0.1 and 120")
        if not 100 <= self.store_busy_timeout_ms <= 120000:
            raise ConfigError("store_busy_timeout_ms must be between 100 and 120000")
        for name in ("data_dir", "log_dir", "backup_dir"):
            raw = getattr(self, name)
            if not isinstance(raw, str) or not raw or Path(raw).is_absolute():
                raise ConfigError(f"{name} must be a non-empty relative path")
            if ".." in Path(raw).parts:
                raise ConfigError(f"{name} must not escape the portable root")
        if not isinstance(self.adapters, dict):
            raise ConfigError("adapters must be an object")
        if not isinstance(self.workers, dict):
            raise ConfigError("workers must be an object")
        for provider, spec in self.workers.items():
            if provider not in {"claude", "antigravity"}:
                raise ConfigError(f"unsupported worker provider: {provider}")
            if not isinstance(spec, dict) or set(spec) - {"options"}:
                raise ConfigError(f"worker {provider!r} must contain only an options object")
            options = spec.get("options", {})
            if not isinstance(options, dict):
                raise ConfigError(f"worker {provider!r} options must be an object")
            allowed_options = {
                "claude": {"cwd", "permission_mode", "model", "max_turns", "hooks",
                           "allowed_tools", "disallowed_tools", "mcp_servers",
                           "setting_sources", "strict_mcp_config", "approval_timeout"},
                "antigravity": {"command", "args", "workspace", "request_timeout", "approval_timeout"},
            }[provider]
            unknown_options = set(options) - allowed_options
            if unknown_options:
                raise ConfigError(
                    f"unsupported {provider} worker options: {', '.join(sorted(unknown_options))}"
                )
            def reject_secret_fields(value: Any) -> None:
                if isinstance(value, dict):
                    for key, item in value.items():
                        normalized = str(key).lower().replace("-", "_")
                        if any(part in normalized for part in (
                            "token", "secret", "password", "api_key", "apikey",
                            "authorization", "credential", "private_key",
                        )):
                            raise ConfigError("worker options must not contain credential fields")
                        reject_secret_fields(item)
                elif isinstance(value, list):
                    for item in value:
                        reject_secret_fields(item)
            reject_secret_fields(options)
            if provider == "claude":
                for key in ("allowed_tools", "disallowed_tools", "setting_sources"):
                    if key in options and (not isinstance(options[key], list) or
                                           not all(isinstance(item, str) and item for item in options[key])):
                        raise ConfigError(f"Claude {key} must be an array of non-empty strings")
                if "hooks" in options and options["hooks"] not in ({}, None):
                    raise ConfigError("Claude SDK hooks are Python callbacks and cannot be serialized in portable JSON config")
                if "mcp_servers" in options:
                    servers = options["mcp_servers"]
                    if not isinstance(servers, dict) or any(not isinstance(k, str) or not isinstance(v, dict)
                                                            for k, v in servers.items()):
                        raise ConfigError("Claude mcp_servers must be an object of server definitions")
                    if any("env" in spec for spec in servers.values()):
                        raise ConfigError("Claude MCP server env must be supplied by the host, not stored in USB config")
                if "strict_mcp_config" in options and not isinstance(options["strict_mcp_config"], bool):
                    raise ConfigError("Claude strict_mcp_config must be a boolean")
                if "permission_mode" in options and options["permission_mode"] not in {
                    "default", "plan", "dontAsk", "auto",
                }:
                    raise ConfigError("Claude permission_mode is unsupported or unsafe")
                if "setting_sources" in options and any(
                    source not in {"user", "project", "local"} for source in options["setting_sources"]
                ):
                    raise ConfigError("Claude setting_sources may contain only user, project, or local")
                if "approval_timeout" in options and (
                    isinstance(options["approval_timeout"], bool) or
                    not isinstance(options["approval_timeout"], (int, float)) or
                    not 1 <= options["approval_timeout"] <= 3600
                ):
                    raise ConfigError("Claude approval_timeout must be between 1 and 3600 seconds")
        for name, argv in self.adapters.items():
            if not isinstance(name, str) or not name.strip():
                raise ConfigError("adapter names must be non-empty strings")
            if not isinstance(argv, list) or not argv or not all(
                isinstance(part, str) and part for part in argv
            ):
                raise ConfigError(f"adapter {name!r} must use a non-empty argv array")
            if any("\x00" in part for part in argv):
                raise ConfigError(f"adapter {name!r} contains a NUL byte")


def resolve_under_root(root: Path, relative: str) -> Path:
    """Resolve a configured path and reject symlink/path traversal outside the USB root."""
    base = root.resolve()
    target = (base / relative).resolve()
    try:
        target.relative_to(base)
    except ValueError as exc:
        raise ConfigError(f"Configured path escapes portable root: {relative}") from exc
    return target


def discover_portable_root(explicit: str | Path | None = None) -> Path:
    """Resolve the runtime root without relying on the current working directory."""
    candidate = explicit or os.environ.get("PORTABLE_CLI_MCP_HOME")
    root = Path(candidate).expanduser() if candidate else Path.cwd()
    root = root.resolve()
    if not root.exists() or not root.is_dir():
        raise ConfigError(f"Portable root does not exist or is not a directory: {root}")
    return root


def atomic_write_json(path: Path, value: dict[str, Any]) -> None:
    """Durably replace a JSON file; never expose a partially written config."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        # Best effort directory sync. Not all platforms/filesystems support it.
        try:
            dir_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def load_config(root: Path) -> RuntimeConfig:
    path = resolve_under_root(root, "config/runtime.json")
    if not path.exists():
        return RuntimeConfig()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"Cannot read {path}: {exc}") from exc
    return RuntimeConfig.from_mapping(raw)


def initialize_layout(root: Path) -> None:
    for directory in ("config", "data", "sessions", "events", "artifacts", "logs", "backups"):
        resolve_under_root(root, directory).mkdir(parents=True, exist_ok=True)
    config_path = root / "config" / "runtime.json"
    if not config_path.exists():
        atomic_write_json(config_path, RuntimeConfig().__dict__)
