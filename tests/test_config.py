import json
import tempfile
import unittest
from pathlib import Path

from portable_cli_mcp.config import ConfigError, RuntimeConfig, atomic_write_json, initialize_layout, load_config


class ConfigTests(unittest.TestCase):
    def test_validates_extended_claude_sdk_options_without_allowing_secrets(self):
        from portable_cli_mcp.config import RuntimeConfig, ConfigError
        config = RuntimeConfig.from_mapping({
            "workers": {
                "claude": {
                    "options": {
                        "approval_timeout": 90,
                        "allowed_tools": ["Read", "Bash"],
                        "disallowed_tools": ["Write"],
                        "mcp_servers": {"docs": {
                            "type": "http", "url": "https://example.invalid/mcp",
                            "auth_ref": "docs-token",
                        }},
                        "setting_sources": ["user", "project"],
                        "system_prompt": "Follow the project policy",
                        "add_dirs": ["./docs"],
                        "max_budget_usd": 2.5,
                        "fallback_model": "claude-fallback",
                    }
                }
            }
        })
        self.assertIn("claude", config.workers)
        with self.assertRaises(ConfigError):
            RuntimeConfig.from_mapping({
                "workers": {"claude": {"options": {"mcp_servers": {
                    "private": {"type": "http", "url": "https://example.invalid/mcp",
                                "authorization": "Bearer secret"}
                }}}}
            })

    def test_rejects_invalid_native_provider_option_types_and_bounds(self):
        invalid_claude = (
            {"max_turns": True},
            {"max_turns": 0},
            {"setting_sources": ["host-global"]},
            {"approval_timeout": float("inf")},
            {"approval_timeout": 10 ** 1000},
            {"max_budget_usd": 0},
            {"max_budget_usd": 10 ** 1000},
            {"allowed_tools": "Bash"},
        )
        for options in invalid_claude:
            with self.subTest(options=options), self.assertRaises(ConfigError):
                RuntimeConfig.from_mapping({"workers": {"claude": {"options": options}}})
        invalid_antigravity = (
            {"args": "agy acp"},
            {"request_timeout": float("nan")},
            {"approval_timeout": 0},
            {"command": ""},
        )
        for options in invalid_antigravity:
            with self.subTest(options=options), self.assertRaises(ConfigError):
                RuntimeConfig.from_mapping({"workers": {"antigravity": {"options": options}}})

    def test_rejects_path_escape_and_shell_string(self):
        with self.assertRaises(ConfigError):
            RuntimeConfig.from_mapping({"data_dir": "../outside"})
        with self.assertRaises(ConfigError):
            RuntimeConfig.from_mapping({"adapters": {"claude": "claude -p"}})

    def test_validates_native_worker_provider_configuration(self):
        config = RuntimeConfig.from_mapping({"workers": {"claude": {"options": {"model": "sonnet"}}}})
        self.assertEqual(config.workers["claude"]["options"]["model"], "sonnet")
        with self.assertRaises(ConfigError):
            RuntimeConfig.from_mapping({"workers": {"unknown": {"options": {}}}})
        with self.assertRaises(ConfigError):
            RuntimeConfig.from_mapping({"workers": {"claude": {"ipc_secret": "must-not-be-configured"}}})
        with self.assertRaises(ConfigError):
            RuntimeConfig.from_mapping({"workers": {"claude": {"options": {"hooks": {"api_key": "nope"}}}}})

    def test_initialize_and_load_default_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            initialize_layout(root)
            config = load_config(root)
            self.assertEqual(config.schema_version, 1)
            self.assertTrue((root / "data").is_dir())
            self.assertTrue((root / "config" / "runtime.json").is_file())

    def test_atomic_json_replaces_complete_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nested" / "settings.json"
            atomic_write_json(path, {"ok": True})
            self.assertEqual(json.loads(path.read_text()), {"ok": True})

    def test_init_creates_a_missing_root_and_a_bom_is_accepted(self):
        from portable_cli_mcp.cli import main
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "new" / "runtime"
            self.assertEqual(main(["--root", str(root), "init"]), 0)
            path = root / "config" / "runtime.json"
            path.write_text(path.read_text(encoding="utf-8"), encoding="utf-8-sig")
            self.assertEqual(load_config(root), RuntimeConfig())


if __name__ == "__main__":
    unittest.main()
