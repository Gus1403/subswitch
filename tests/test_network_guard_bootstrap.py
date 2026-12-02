"""Regression coverage for process-wide test delivery isolation."""

import io
import os
from pathlib import Path
import pwd
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tests.provider_network_guard import ProviderNetworkBypassError
from tests.network_guard_bootstrap import (
    CredentialAccessBypassError,
    ProcessInventoryBypassError,
    clear_guarded_accesses,
    guarded_accesses,
)


class NetworkGuardBootstrapTests(unittest.TestCase):
    def test_credential_guard_rejects_real_home_after_home_is_overridden(self):
        """Mutable HOME cannot hide the real credential roots from the guard."""

        clear_guarded_accesses()
        real_home = Path(pwd.getpwuid(os.getuid()).pw_dir)
        credentials = (
            real_home / ".claude-fold36-missing" / ".credentials.json",
            real_home / ".codex-fold36-missing" / "auth.json",
        )
        with patch.dict(os.environ, {"HOME": "/tmp/subswitch-overridden-home"}):
            for credential in credentials:
                operations = (
                    lambda: open(credential, "rb"),
                    lambda: os.open(credential, os.O_RDONLY),
                    lambda: io.open(credential, "rb"),
                    lambda: os.stat(credential),
                    lambda: credential.read_text(encoding="utf-8"),
                    lambda: credential.read_bytes(),
                )
                for operation in operations:
                    with self.subTest(
                        credential=credential, operation=operation,
                    ), self.assertRaises(CredentialAccessBypassError):
                        operation()
        self.assertEqual(12, len(guarded_accesses()))

    def test_credential_fixture_root_cannot_be_widened_after_install(self):
        real_home = Path(pwd.getpwuid(os.getuid()).pw_dir)
        credential = real_home / ".claude-fold36-missing" / ".credentials.json"
        with patch.object(tempfile, "tempdir", str(real_home)), self.assertRaises(
            ProviderNetworkBypassError
        ):
            io.open(credential, "rb")

    def test_credential_guard_allows_fixture_homes_under_tmpdir(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            credential = Path(temporary_directory) / ".codex-fixture" / "auth.json"
            credential.parent.mkdir()
            credential.write_text('{"tokens": {}}', encoding="utf-8")
            self.assertEqual(
                '{"tokens": {}}', credential.read_text(encoding="utf-8")
            )

    def test_provider_subprocess_guard_includes_tmux_and_security(self):
        for command in (
            ["tmux", "list-panes"],
            ["security", "find-generic-password", "-s", "Claude Code-credentials"],
        ):
            with self.subTest(command=command), self.assertRaises(
                ProviderNetworkBypassError
            ):
                subprocess.run(command, check=False)

    def test_private_tmux_exception_rejects_every_noncanonical_shape(self):
        """Only the exact private -L/-f prefix may reach real tmux."""

        prefix = ["tmux", "-L", "subswitch-test-guard_1", "-f", "/dev/null"]
        commands = (
            [*prefix, "-S", "/tmp/subswitch-guard.sock", "list-panes"],
            [
                "tmux", "-L", "subswitch-test-one", "-L",
                "subswitch-test-two", "-f", "/dev/null", "list-panes",
            ],
            [
                "tmux", "-L", "subswitch-test-one", "-f", "/dev/null",
                "-f", "/dev/null", "list-panes",
            ],
            ["tmux", "-L", "subswitch-test-", "-f", "/dev/null", "list-panes"],
            ["tmux", "-L", "subswitch-test-bad.name", "-f", "/dev/null", "list-panes"],
            ["tmux", "-L", "subswitch-test-late", "list-panes", "-f", "/dev/null"],
            "tmux -L subswitch-test-string -f /dev/null list-panes",
            [
                "/bin/sh", "-c",
                "tmux -L subswitch-test-shell -f /dev/null list-panes",
            ],
            ["tmux", "list-panes"],
        )
        for command in commands:
            with self.subTest(command=command), self.assertRaises(
                ProviderNetworkBypassError
            ):
                subprocess.run(command, check=False)

    def test_process_inventory_guard_rejects_real_proc_and_ps(self):
        """No test may silently use the host process inventory."""

        with self.assertRaises(ProcessInventoryBypassError):
            list(Path("/proc").iterdir())
        with self.assertRaises(ProcessInventoryBypassError):
            subprocess.run(["ps", "-axo", "pid="], check=False)
        with self.assertRaises(ProcessInventoryBypassError):
            Path("/proc/999999/comm").read_text(encoding="utf-8")
        with self.assertRaises(ProcessInventoryBypassError):
            Path("/proc/self/stat").read_text(encoding="utf-8")
        with self.assertRaises(ProcessInventoryBypassError):
            Path("/proc/999999").is_dir()
        with self.assertRaises(ProcessInventoryBypassError):
            os.readlink("/proc/999999/cwd")
        with self.assertRaises(ProcessInventoryBypassError):
            subprocess.run(["/bin/sh", "-c", "ps -axo pid="], check=False)
        with self.assertRaises(ProcessInventoryBypassError):
            subprocess.run("/bin/sh -c 'ps -axo pid='", check=False)

    def test_process_inventory_guard_error_includes_the_python_stack(self):
        with self.assertRaises(ProcessInventoryBypassError) as raised:
            list(Path("/proc").iterdir())
        self.assertIn("Python stack:", str(raised.exception))

    def test_process_inventory_guard_covers_builtin_and_os_primitives(self):
        status = "/proc/%d/status" % os.getpid()
        with self.assertRaises(ProcessInventoryBypassError):
            open(status, encoding="utf-8")
        with self.assertRaises(ProcessInventoryBypassError):
            os.stat(status)
        with self.assertRaises(ProcessInventoryBypassError):
            os.lstat(status)

    def test_delivery_guard_is_active_before_this_module_runs(self):
        """Every Python test module starts beneath the real-transport guard."""

        with self.assertRaises(ProviderNetworkBypassError):
            subprocess.run(
                ["/tmp/subswitch-guard-regression/wacli", "send", "text"],
                check=False,
            )
        with self.assertRaises(ProviderNetworkBypassError):
            subprocess.run(
                ["/tmp/subswitch-guard-regression/wacli send text"], check=False
            )
        with self.assertRaises(ProviderNetworkBypassError):
            subprocess.run(
                ["/bin/sh", "-c", "/tmp/subswitch-guard-regression/wacli send text"],
                check=False,
            )

if __name__ == "__main__":
    unittest.main()
