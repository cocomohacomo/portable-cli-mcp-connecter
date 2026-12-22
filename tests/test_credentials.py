"""Host credential lifecycle and CLI safety tests."""
from __future__ import annotations

import io
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from portable_cli_mcp.cli import main
from portable_cli_mcp.config import initialize_layout
from portable_cli_mcp.security import HostCredentialBroker, SecurityError


class FakeBackend:
    __module__ = "keyring.backends.Windows"
    priority = 1

    def __init__(self):
        self.values = {}
        self.corrupt_next_write = False

    def set_password(self, service, account, value):
        self.values[(service, account)] = "corrupt" if self.corrupt_next_write else value
        self.corrupt_next_write = False

    def get_password(self, service, account):
        return self.values.get((service, account))

    def delete_password(self, service, account):
        self.values.pop((service, account), None)


def fake_keyring(backend):
    module = types.ModuleType("keyring")
    module.get_keyring = lambda: backend
    module.set_password = backend.set_password
    module.get_password = backend.get_password
    module.delete_password = backend.delete_password
    return module


class HostCredentialLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.backend = FakeBackend()
        self.module = fake_keyring(self.backend)
        self.modules = patch.dict(sys.modules, {"keyring": self.module})
        self.modules.start()
        self.addCleanup(self.modules.stop)
        self.credentials = HostCredentialBroker()

    def test_set_rotate_compare_and_swap_and_delete(self):
        self.credentials.set("mcp", "docs-token", "first-secret")
        self.assertEqual(self.credentials.get("mcp", "docs-token"), "first-secret")
        self.assertTrue(self.credentials.exists("mcp", "docs-token"))
        self.assertTrue(self.credentials.rotate(
            "mcp", "docs-token", "second-secret", expected_previous="first-secret"
        ))
        self.assertEqual(self.credentials.get("mcp", "docs-token"), "second-secret")
        self.assertFalse(self.credentials.rotate("mcp", "docs-token", "second-secret"))
        with self.assertRaises(SecurityError):
            self.credentials.rotate(
                "mcp", "docs-token", "third-secret", expected_previous="stale-secret"
            )
        self.assertEqual(self.credentials.get("mcp", "docs-token"), "second-secret")
        self.assertTrue(self.credentials.delete("mcp", "docs-token"))
        self.assertFalse(self.credentials.exists("mcp", "docs-token"))
        self.assertFalse(self.credentials.delete("mcp", "docs-token"))

    def test_unicode_credentials_round_trip_and_rotate(self):
        self.credentials.set("mcp", "unicode-token", "初期-秘密")
        self.assertTrue(self.credentials.rotate("mcp", "unicode-token", "更新-秘密"))
        self.assertEqual(self.credentials.get("mcp", "unicode-token"), "更新-秘密")

    def test_rotation_failure_restores_previous_credential(self):
        self.credentials.set("mcp", "docs-token", "previous-secret")
        self.backend.corrupt_next_write = True
        with self.assertRaises(SecurityError):
            self.credentials.rotate("mcp", "docs-token", "new-secret")
        self.assertEqual(self.credentials.get("mcp", "docs-token"), "previous-secret")

    def test_set_failure_restores_existing_credential(self):
        self.credentials.set("mcp", "docs-token", "previous-secret")
        self.backend.corrupt_next_write = True
        with self.assertRaises(SecurityError):
            self.credentials.set("mcp", "docs-token", "new-secret")
        self.assertEqual(self.credentials.get("mcp", "docs-token"), "previous-secret")

    def test_cli_prompts_for_secret_and_never_accepts_secret_arguments(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            initialize_layout(root)
            output = io.StringIO()
            tty_stdin = io.StringIO("")
            tty_stdin.isatty = lambda: True
            with patch("portable_cli_mcp.cli.sys.stdin", tty_stdin), patch(
                "portable_cli_mcp.cli.getpass.getpass",
                side_effect=["first-secret", "first-secret"],
            ), patch("sys.stdout", output):
                self.assertEqual(main(["--root", str(root), "credential-set", "docs-token"]), 0)
            self.assertNotIn("first-secret", output.getvalue())
            self.assertTrue(self.credentials.exists("mcp", "docs-token"))

            output = io.StringIO()
            with patch("sys.stdout", output):
                self.assertEqual(main(["--root", str(root), "credential-status", "docs-token"]), 0)
            self.assertTrue(json.loads(output.getvalue())["exists"])
            self.assertNotIn("first-secret", output.getvalue())

            tty_stdin = io.StringIO("")
            tty_stdin.isatty = lambda: True
            with patch("portable_cli_mcp.cli.sys.stdin", tty_stdin), patch(
                "portable_cli_mcp.cli.getpass.getpass",
                side_effect=["second-secret", "second-secret"],
            ), patch("sys.stdout", io.StringIO()):
                self.assertEqual(main(["--root", str(root), "credential-rotate", "docs-token"]), 0)
            self.assertEqual(self.credentials.get("mcp", "docs-token"), "second-secret")

            with patch("sys.stdout", io.StringIO()):
                self.assertEqual(main(["--root", str(root), "credential-delete", "docs-token", "--yes"]), 0)
            self.assertFalse(self.credentials.exists("mcp", "docs-token"))


    def test_secret_prompt_refuses_redirected_stdin(self):
        from portable_cli_mcp.cli import _prompt_secret
        with patch("portable_cli_mcp.cli.sys.stdin", io.StringIO("")), patch(
            "portable_cli_mcp.cli.getpass.getpass"
        ) as prompt:
            with self.assertRaises(RuntimeError):
                _prompt_secret("secret: ")
            prompt.assert_not_called()

    def test_cli_rejects_mismatched_confirmation_without_storing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            initialize_layout(root)
            tty_stdin = io.StringIO("")
            tty_stdin.isatty = lambda: True
            with patch("portable_cli_mcp.cli.sys.stdin", tty_stdin), patch(
                "portable_cli_mcp.cli.getpass.getpass",
                side_effect=["secret-one", "secret-two"],
            ), patch("sys.stderr", io.StringIO()):
                self.assertEqual(main(["--root", str(root), "credential-set", "docs-token"]), 2)
            self.assertFalse(self.credentials.exists("mcp", "docs-token"))


if __name__ == "__main__":
    unittest.main()
