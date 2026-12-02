"""Command-boundary contracts for the observation-only signal tools."""
import json
import shutil
import importlib.machinery
from pathlib import Path
from unittest import mock
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/claude-signals-statusline.json"


class SignalCommands(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.env = {**os.environ, "SUBSWITCH_CONFIG_HOME": str(self.root),
                    "CLAUDE_CONFIG_DIR": str(self.root / ".claude")}

    def run_cmd(self, name, *args, input_text="", env=None):
        return subprocess.run([str(ROOT / "bin" / name), *args], input=input_text,
                              text=True, capture_output=True, env=env or self.env, check=True)

    def test_collector_preserves_missing_windows_and_failure_log(self):
        payload = json.loads(FIXTURE.read_text())
        sid = payload["session_id"]
        self.run_cmd("claude-signals", "statusline", input_text=json.dumps(payload))
        path = next((self.root / "signals").glob(sid + "__*.json"))
        record = json.loads(path.read_text())
        self.assertEqual(record["model_id"], "claude-opus-5-5")
        self.assertEqual(record["rate_limits"]["five_hour"]["used_percentage"], 26.5)
        self.assertEqual(record["rate_limits"]["seven_day"]["resets_at"], 1790903600)
        self.assertEqual(record["CLAUDE_CONFIG_DIR"], str(self.root / ".claude"))
        self.assertIsInstance(record["ppid_start_time"], int)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        payload.pop("rate_limits")
        self.run_cmd("claude-signals", "statusline", input_text=json.dumps(payload))
        self.assertNotIn("rate_limits", json.loads(path.read_text()))
        failure = {"session_id": sid, "error": "rate_limit", "error_details": "429"}
        self.run_cmd("claude-signals", "stop-failure", input_text=json.dumps(failure))
        record = json.loads(path.read_text())
        self.assertEqual(record["lastFailure"]["error"], "rate_limit")
        line = json.loads((self.root / "signals/failures.jsonl").read_text())
        self.assertEqual(line["error_details"], "429")
        self.assertEqual((self.root / "signals/failures.jsonl").stat().st_mode & 0o777, 0o600)
        self.run_cmd("claude-signals", "statusline", input_text="{bad")
        self.assertEqual(record, json.loads(path.read_text()))
        self.assertFalse(list((self.root / "signals").glob("bad*.json")))

    def test_statusline_renders_existing_fields_and_optional_usage(self):
        payload = json.loads(FIXTURE.read_text())
        env = {**self.env, "SUBSWITCH_SIGNALS_BIN": str(ROOT / "bin/claude-signals")}
        full = self.run_cmd("claude-statusline.sh", input_text=json.dumps(payload), env=env).stdout
        payload.pop("rate_limits")
        plain = self.run_cmd("claude-statusline.sh", input_text=json.dumps(payload), env=env).stdout
        strip = lambda value: re.sub(r"\x1b\[[0-9;]*m", "", value)
        self.assertEqual(strip(plain).strip(), "Opus | ctx: 45.2k/200.0k (27%)")
        self.assertEqual(strip(full).strip(), strip(plain).strip() + " | 5h 26% · 7d 41%")
        payload["rate_limits"] = {"seven_day": {"used_percentage": 29.7}}
        weekly = self.run_cmd("claude-statusline.sh", input_text=json.dumps(payload), env=env).stdout
        self.assertEqual(strip(weekly).strip(), strip(plain).strip() + " | 7d 29%")

    def test_installer_idempotent_and_restores_original_bytes(self):
        homes = [self.root / ".claude", self.root / ".claude-3", self.root / ".claude-6"]
        original = b'{"statusLine":{"type":"command","command":"old"},"hooks":{"Stop":[{"hooks":[{"type":"command","command":"keep"}]}]},"env":{"A":"B"}}\n'
        for home in homes:
            home.mkdir()
            (home / "settings.json").write_bytes(original)
        script = homes[0] / "statusline-command.sh"
        script.write_text("old script\n")
        config = self.root / "config.json"
        config.write_text(json.dumps({"claude": {"homes": ["~/.claude", "~/.claude-3", "~/.claude-6"]}}))
        backup = self.root / "backups"
        args = ("--config", str(config), "--settings-root", str(self.root), "--backup-dir", str(backup))
        dry = self.run_cmd("install-claude-signals", "--dry-run", *args).stdout
        self.assertIn("StopFailure", dry)
        self.assertIn("refreshInterval", dry)
        self.assertEqual((homes[0] / "settings.json").read_bytes(), original)
        self.run_cmd("install-claude-signals", *args)
        installed = [(home / "settings.json").read_bytes() for home in homes]
        self.assertEqual(self.run_cmd("install-claude-signals", *args).stdout.strip(), "already installed")
        self.assertEqual(installed, [(home / "settings.json").read_bytes() for home in homes])
        for home in homes:
            data = json.loads((home / "settings.json").read_text())
            self.assertEqual(data["hooks"]["Stop"], json.loads(original)["hooks"]["Stop"])
            self.assertEqual(len(data["hooks"]["StopFailure"]), 1)
            self.assertEqual(data["statusLine"]["refreshInterval"], 60)
        self.run_cmd("install-claude-signals", "--uninstall", *args)
        self.assertEqual([(home / "settings.json").read_bytes() for home in homes], [original] * 3)
        self.assertEqual(script.read_text(), "old script\n")

    def test_same_session_on_two_homes_and_canonical_binding(self):
        payload = json.loads(FIXTURE.read_text())
        home_a = self.root / "home-a"
        home_b = self.root / "home-b"
        home_a.mkdir()
        home_b.mkdir()
        alias = self.root / "alias"
        alias.symlink_to(home_a)
        for home in (alias, home_b):
            self.run_cmd("claude-signals", "statusline", input_text=json.dumps(payload),
                         env={**self.env, "CLAUDE_CONFIG_DIR": str(home)})
        records = [json.loads(p.read_text()) for p in (self.root / "signals").glob("*.json")]
        self.assertEqual(len(records), 2)
        self.assertEqual({r["CLAUDE_CONFIG_DIR"] for r in records}, {str(home_a), str(home_b)})
        (self.root / "state.json").write_text(json.dumps({"claudeLaneBindings": {
            str(home_a): {"email": "a@example.test"}, str(home_b): {"email": "b@example.test"}}}))
        report = self.run_cmd("signals-report", "--config-home", str(self.root)).stdout
        self.assertIn(f"{home_a} | a@example.test", report)
        self.assertIn(f"{home_b} | b@example.test", report)

    def test_report_old_account_and_freshest_usage(self):
        signals = self.root / "signals"
        signals.mkdir()
        home = str(self.root / "home")
        now = time.time()
        (signals / "old.json").write_text(json.dumps({"session_id": "old", "CLAUDE_CONFIG_DIR": home,
            "observed_at": now - 200, "usage_observed_at": now - 200,
            "rate_limits": {"five_hour": {"used_percentage": 97}}}))
        (signals / "new.json").write_text(json.dumps({"session_id": "new", "CLAUDE_CONFIG_DIR": home,
            "observed_at": now, "usage_observed_at": None}))
        (self.root / "state.json").write_text(json.dumps({"claudeLaneBindings": {
            home: {"email": "new@example.test", "accountIdentityChangedAt": now - 100}}}))
        report = self.run_cmd("signals-report", "--config-home", str(self.root)).stdout
        self.assertIn("previous account of", report)
        self.assertIn("5h=97%", report)
        self.assertNotIn("new@example.test | live=0 | 5h=97%", report)

    def test_usage_history_survives_cleared_snapshot_and_dedupes(self):
        payload = json.loads(FIXTURE.read_text())
        payload["rate_limits"] = {"five_hour": {"used_percentage": 96}}
        for _ in range(2):
            self.run_cmd("claude-signals", "statusline", input_text=json.dumps(payload))
        history = self.root / "signals/usage-hits.jsonl"
        self.assertEqual(len(history.read_text().splitlines()), 1)
        payload.pop("rate_limits")
        self.run_cmd("claude-signals", "statusline", input_text=json.dumps(payload))
        status = self.root / "status.json"
        status.write_text(json.dumps({"claudePanes": {"%1": {"sessionId": payload["session_id"],
            "wallStatus": "limit", "wallHitAt": time.time()}}}))
        report = self.run_cmd("signals-report", "--config-home", str(self.root),
                              "--compare-daemon", "--daemon-status-file", str(status)).stdout
        self.assertIn("agreement=1", report)

    def test_report_null_timestamps_and_daemon_errors(self):
        signals = self.root / "signals"
        signals.mkdir()
        (signals / "null.json").write_text(json.dumps({"session_id": "null", "CLAUDE_CONFIG_DIR": "h",
            "observed_at": None, "usage_observed_at": None, "rate_limits": {}}))
        status = self.root / "status.json"
        status.write_text(json.dumps({"claudePanes": {"%1": {"sessionId": "null",
            "wallStatus": "limit", "wallHitAt": None}}}))
        report = self.run_cmd("signals-report", "--config-home", str(self.root),
                              "--compare-daemon", "--daemon-status-file", str(status)).stdout
        self.assertIn("agreement=0", report)
        status.write_text("not json")
        failed = subprocess.run([str(ROOT / "bin/signals-report"), "--config-home", str(self.root),
            "--compare-daemon", "--daemon-status-file", str(status)], capture_output=True, text=True)
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("daemon status", failed.stderr)
        self.assertNotIn("Traceback", failed.stderr)

    def test_statusline_closes_stdout_while_collector_sleeps(self):
        slow = self.root / "slow"
        slow.write_text("#!/bin/sh\nsleep 2\n")
        slow.chmod(0o755)
        payload = FIXTURE.read_text()
        started = time.monotonic()
        self.run_cmd("claude-statusline.sh", input_text=payload,
                     env={**self.env, "SUBSWITCH_SIGNALS_BIN": str(slow)})
        elapsed = time.monotonic() - started
        # The host can be heavily loaded; a detached two-second collector
        # still must not keep the statusline's stdout open for a full second.
        print(f"stdout-close elapsed={elapsed:.3f}s (<1.000s)")
        self.assertLess(elapsed, 1.0)

    def test_explicit_pid_metadata_and_stop_failure_parent(self):
        payload = json.loads(FIXTURE.read_text())
        parent = os.getpid()
        birth = 123456789
        env = {**self.env, "CLAUDE_SIGNALS_CLAUDE_PID": str(parent),
               "CLAUDE_SIGNALS_CLAUDE_START": str(birth)}
        self.run_cmd("claude-signals", "statusline", input_text=json.dumps(payload), env=env)
        record = json.loads(next((self.root / "signals").glob("*.json")).read_text())
        self.assertEqual((record["claude_pid"], record["claude_pid_start_time"]), (parent, birth))
        self.run_cmd("claude-signals", "stop-failure", input_text=json.dumps({
            "session_id": payload["session_id"], "error": "rate_limit"}))
        record = json.loads(next((self.root / "signals").glob("*.json")).read_text())
        self.assertEqual(record["ppid"], os.getpid())
        self.assertEqual(record["claude_pid"], os.getpid())

    def test_installer_rolls_back_and_uninstalls_partial_manifest(self):
        homes = [self.root / ".claude", self.root / ".claude-3"]
        original = b'{"statusLine":{"type":"command","command":"old"}}\n'
        for home in homes:
            home.mkdir()
            (home / "settings.json").write_bytes(original)
        config = self.root / "config.json"
        config.write_text(json.dumps({"claude": {"homes": [str(h) for h in homes]}}))
        backup = self.root / "backups"
        args = ["install-claude-signals", "--config", str(config), "--settings-root", str(self.root),
                "--backup-dir", str(backup)]
        module = importlib.machinery.SourceFileLoader("signals_installer", str(ROOT / "bin/install-claude-signals")).load_module()
        original_write = module.write_atomic
        def fail_second(path, data, mode):
            if path == homes[1] / "settings.json":
                raise OSError("injected failure")
            return original_write(path, data, mode)
        with mock.patch.object(module, "write_atomic", side_effect=fail_second), mock.patch("sys.argv", args):
            with self.assertRaisesRegex(OSError, "injected failure"):
                module.main()
        self.assertEqual([(h / "settings.json").read_bytes() for h in homes], [original] * 2)
        self.assertFalse((backup / "manifest.json").exists())
        self.run_cmd("install-claude-signals", *args[1:])
        self.run_cmd("install-claude-signals", "--uninstall", *args[1:])
        self.assertEqual([(h / "settings.json").read_bytes() for h in homes], [original] * 2)

    def test_installer_preserves_later_settings_edits_and_script_drift(self):
        home = self.root / ".claude"
        home.mkdir()
        settings = home / "settings.json"
        settings.write_text('{"statusLine":{"type":"command","command":"old","refreshInterval":25},"env":{"keep":"yes"}}')
        script = home / "statusline-command.sh"
        script.write_text("old script\n")
        config = self.root / "config.json"
        config.write_text(json.dumps({"claude": {"homes": [str(home)]}}))
        args = ("--config", str(config), "--settings-root", str(self.root),
                "--backup-dir", str(self.root / "backups"))
        self.run_cmd("install-claude-signals", *args)
        data = json.loads(settings.read_text())
        data["env"]["later"] = "edit"
        settings.write_text(json.dumps(data))
        script.write_text("user replacement\n")
        self.assertEqual(self.run_cmd("install-claude-signals", *args).stdout.strip(), "already installed")
        self.run_cmd("install-claude-signals", "--uninstall", *args)
        data = json.loads(settings.read_text())
        self.assertEqual(data["env"], {"keep": "yes", "later": "edit"})
        self.assertEqual(data["statusLine"]["refreshInterval"], 25)
        self.assertEqual(data.get("hooks", {}).get("StopFailure", []), [])
        self.assertEqual(script.read_text(), "user replacement\n")

    def test_installer_upgrades_its_own_unmodified_statusline(self):
        import hashlib
        home = self.root / ".claude"
        home.mkdir()
        (home / "settings.json").write_text('{"statusLine":{"type":"command","command":"old"}}')
        script = home / "statusline-command.sh"
        script.write_text("old script\n")
        config = self.root / "config.json"
        config.write_text(json.dumps({"claude": {"homes": [str(home)]}}))
        backup = self.root / "backups"
        args = ("--config", str(config), "--settings-root", str(self.root), "--backup-dir", str(backup))
        self.run_cmd("install-claude-signals", *args)
        # Simulate an earlier release of our own script recorded in the manifest.
        previous = b"previous release of our statusline\n"
        script.write_bytes(previous)
        manifest = json.loads((backup / "manifest.json").read_text())
        for item in manifest["files"]:
            if item["kind"] == "script":
                item["installed_sha256"] = hashlib.sha256(previous).hexdigest()
        (backup / "manifest.json").write_text(json.dumps(manifest))
        self.assertIn("upgraded", self.run_cmd("install-claude-signals", *args).stdout)
        self.assertEqual(script.read_bytes(), (ROOT / "bin/claude-statusline.sh").read_bytes())
        self.assertEqual(self.run_cmd("install-claude-signals", *args).stdout.strip(), "already installed")
        self.run_cmd("install-claude-signals", "--uninstall", *args)
        self.assertEqual(script.read_text(), "old script\n")

    def test_settings_root_ignores_real_extra_home(self):
        home = self.root / ".claude"
        home.mkdir()
        (home / "settings.json").write_text("{}")
        config = self.root / "config.json"
        config.write_text(json.dumps({"claude": {"homes": [str(home)]}}))
        result = self.run_cmd("install-claude-signals", "--dry-run", "--config", str(config),
                              "--settings-root", str(self.root)).stdout
        self.assertNotIn(".claude-6", result)

    def test_installer_uninstalls_partial_manifest_after_interruption(self):
        home = self.root / ".claude"
        home.mkdir()
        settings = home / "settings.json"
        original = b'{"statusLine":{"type":"command","command":"old"}}\n'
        settings.write_bytes(original)
        config = self.root / "config.json"
        config.write_text(json.dumps({"claude": {"homes": [str(home)]}}))
        backup = self.root / "backups"
        args = ("--config", str(config), "--settings-root", str(self.root), "--backup-dir", str(backup))
        self.run_cmd("install-claude-signals", *args)
        # A crash can leave the later target untouched while the manifest exists.
        script = home / "statusline-command.sh"
        script.unlink()
        self.run_cmd("install-claude-signals", "--uninstall", *args)
        self.assertEqual(settings.read_bytes(), original)
        self.assertFalse((backup / "manifest.json").exists())

    def test_report_live_daemon_failure_modes(self):
        module = importlib.machinery.SourceFileLoader("signals_report", str(ROOT / "bin/signals-report")).load_module()
        args = ["signals-report", "--config-home", str(self.root), "--compare-daemon"]
        for outcome, message in ((subprocess.CompletedProcess([], 3, "", "broken"), "exited 3"),
                                 (subprocess.CompletedProcess([], 0, "invalid", ""), "invalid JSON"),
                                 (subprocess.TimeoutExpired("daemon", 10), "unavailable")):
            with self.subTest(message=message), mock.patch.object(module.subprocess, "run") as run:
                if isinstance(outcome, Exception):
                    run.side_effect = outcome
                else:
                    run.return_value = outcome
                with mock.patch("sys.argv", args):
                    with self.assertRaisesRegex(RuntimeError, message):
                        module.main()

    def test_statusline_exports_claude_ancestor_pid_and_start(self):
        # Claude may launch the statusline through an intermediate shell; the
        # script must resolve the process whose comm is "claude".
        fake = self.root / "capture"
        receipt = self.root / "pid.txt"
        fake.write_text('#!/bin/sh\nprintf "%s %s" "$CLAUDE_SIGNALS_CLAUDE_PID" "$CLAUDE_SIGNALS_CLAUDE_START" > "$SIGNAL_RECEIPT"\n')
        fake.chmod(0o755)
        fake_claude = self.root / "claude"
        shutil.copy("/bin/bash", fake_claude)
        script = ROOT / "bin/claude-statusline.sh"
        env = {**self.env, "SUBSWITCH_SIGNALS_BIN": str(fake), "SIGNAL_RECEIPT": str(receipt)}
        proc = subprocess.Popen(
            [str(fake_claude), "-c", f'sh -c "bash {script} < {FIXTURE}; sleep 0.5"; sleep 0.5'],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            deadline = time.monotonic() + 3
            while not receipt.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(receipt.exists())
            pid, start = receipt.read_text().split()
            self.assertEqual(int(pid), proc.pid)
            self.assertGreater(int(start), 0)
        finally:
            proc.wait(timeout=5)

    def test_report_groups_email_and_compares_current_daemon_walls(self):
        sid = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
        home = str(self.root / ".claude")
        signals = self.root / "signals"
        signals.mkdir()
        start = 1
        record = {"session_id": sid, "CLAUDE_CONFIG_DIR": home, "claude_pid": 999999999,
                  "claude_pid_start_time": start, "observed_at": time.time(), "usage_observed_at": time.time(),
                  "rate_limits": {"five_hour": {"used_percentage": 100}}}
        (signals / (sid + ".json")).write_text(json.dumps(record))
        (signals / "failures.jsonl").write_text(json.dumps({"session_id": sid,
            "CLAUDE_CONFIG_DIR": home, "error": "rate_limit", "at": time.time()}) + "\n")
        (self.root / "state.json").write_text(json.dumps({"claudeLaneBindings": {home: {"email": "a@example.test"}}}))
        status = self.root / "status.json"
        status.write_text(json.dumps({"claudePanes": {"%1": {"sessionId": sid,
            "wallStatus": "Usage limit reached", "wallHitAt": time.time()}}}))
        result = self.run_cmd("signals-report", "--config-home", str(self.root),
                              "--compare-daemon", "--daemon-status-file", str(status)).stdout
        self.assertIn("a@example.test | live=0 | 5h=100% | 7d=?", result)
        self.assertIn("rate_limit_24h=1", result)
        self.assertIn("agreement=1 | daemon_only=0 | signals_only=0", result)


if __name__ == "__main__":
    unittest.main()
