import unittest
from types import SimpleNamespace

from portable_cli_mcp.capabilities import CapabilityStatus
from portable_cli_mcp.providers.detection import detect_antigravity, detect_claude


class ProviderDetectionTests(unittest.TestCase):
    def test_claude_probe_does_not_promote_unverified_features(self):
        calls = []

        def run(argv, **kwargs):
            calls.append(argv)
            return SimpleNamespace(returncode=0, stdout="Claude Code 2.1.0", stderr="")

        manifest = detect_claude(
            which=lambda name: "/tools/claude",
            run=run,
            sdk_available=True,
        )
        self.assertEqual(manifest.provider_version, "Claude Code 2.1.0")
        self.assertEqual(manifest.primary_interface, "agent-sdk")
        self.assertEqual(len(calls), 1)
        self.assertTrue(all(item.status is CapabilityStatus.UNKNOWN for item in manifest.capabilities))

    def test_antigravity_probe_checks_acp_help_without_claiming_runtime_support(self):
        calls = []

        def run(argv, **kwargs):
            calls.append(argv)
            if argv[-1] == "--version":
                return SimpleNamespace(returncode=0, stdout="Antigravity 1.5.0", stderr="")
            return SimpleNamespace(returncode=0, stdout="ACP server help", stderr="")

        manifest = detect_antigravity(which=lambda name: "/tools/agy", run=run)
        self.assertEqual(manifest.primary_interface, "acp-stdio")
        self.assertEqual(len(calls), 2)
        self.assertTrue(all(item.status is CapabilityStatus.UNKNOWN for item in manifest.capabilities))

    def test_missing_cli_is_reported_without_running_a_process(self):
        def unexpected_run(*args, **kwargs):
            raise AssertionError("must not execute when binary is absent")

        manifest = detect_antigravity(which=lambda name: None, run=unexpected_run)
        self.assertEqual(manifest.provider_version, "not-installed")
        self.assertIn("binary=missing", manifest.diagnostics)
        self.assertTrue(all(item.status is CapabilityStatus.UNKNOWN for item in manifest.capabilities))


if __name__ == "__main__":
    unittest.main()
