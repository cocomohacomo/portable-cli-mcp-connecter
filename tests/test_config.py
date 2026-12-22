import json
import tempfile
import unittest
from pathlib import Path

from portable_cli_mcp.config import ConfigError, RuntimeConfig, atomic_write_json, initialize_layout, load_config


class ConfigTests(unittest.TestCase):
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
        with self.assertRaises(ConfigError):
            RuntimeConfig.from_mapping({"workers": {"claude": {"options": {
                "mcp_servers": {"private": {"command": "server", "env": {"TOKEN": "secret"}}}
            }}}})
        with self.assertRaises(ConfigError):
            RuntimeConfig.from_mapping({"workers": {"claude": {"options": {"approval_timeout": 0}}}})
        with self.assertRaises(ConfigError):
            RuntimeConfig.from_mapping({"workers": {"claude": {"options": {"allowed_tools": "Read"}}}})
        with self.assertRaises(ConfigError):
            RuntimeConfig.from_mapping({"workers": {"claude": {"options": {"permission_mode": "bypassPermissions"}}}})
        with self.assertRaises(ConfigError):
            RuntimeConfig.from_mapping({"workers": {"claude": {"options": {"hooks": {"PreToolUse": []}}}})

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


if __name__ == "__main__":
    unittest.main()
