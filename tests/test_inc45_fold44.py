#!/usr/bin/env python3
"""Fold 44: wall observation and reset refreshes stay lock-safe and durable."""

import contextlib
import io
import json
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from tests.test_subswitchd_unit import REPO_ROOT, SubswitchdTestCase


class ClaudeKeepaliveHardeningTests(SubswitchdTestCase):
    NOW = 1_788_450_000.0
    RESET = NOW + 60.0
    BANNER = "You've hit your session limit · resets 8:30pm (UTC)"

    def setUp(self):
        super().setUp()
        self.home = (Path(self.tempdir.name) / ".claude-1").resolve()
        self.home.mkdir()
        self.config = {
            "notify": True,
            "claude": {"enabled": True, "homes": [str(self.home)]},
            "codex": {"enabled": False},
        }
        self.daemon.atomic_write(
            self.daemon.CONFIG_PATH, json.dumps(self.config) + "\n"
        )
        # `tick` collection is not under test here; the locked phase is. Keeping
        # both providers dark leaves the control lock as the only shared seam.
        self.tick_config = {
            "notify": True,
            "claude": {"enabled": False},
            "codex": {"enabled": False},
        }

    def _control_wall_hit(self, banner=None, now=None):
        output = io.StringIO()
        with patch.object(self.daemon.time, "time", return_value=now or self.NOW), \
                contextlib.redirect_stdout(output):
            code = self.daemon.control_wall_hit(
                "claude", str(self.home), banner or self.BANNER, "keepalive"
            )
        return code, json.loads(output.getvalue())

    def _expired_latch_state(self):
        state = self.daemon.default_state()
        state["providers"]["claude"]["walled"] = {
            str(self.home): {
                "accountId": "1",
                "observedAt": self.NOW - 600,
                "resetAt": self.RESET,
                "reason": "provider-wall",
                "fingerprint": "old-wall",
                "wallKind": "session",
                "wallStatus": self.BANNER,
                "resetSource": "banner",
            }
        }
        return state

    def _fake_locked_tick(self, state):
        """Stand in for the locked phase, holding control.lock exactly as it does."""

        def fake_locked_tick(*_args, **_kwargs):
            handle = self.daemon.acquire_control_lock()
            self.assertIsNotNone(handle)
            try:
                latch = state["providers"]["claude"]["walled"][str(self.home)]
                self.daemon._silently_clear_claude_wall(
                    state, str(self.home), latch, self.RESET,
                    reset_expired=True, log=self.log,
                )
                state["updatedAt"] = self.RESET
                self.daemon._write_control_state(state)
            finally:
                self.daemon.release_control_lock(handle)
            return {"at": "test", "enforce": False, "decisions": []}

        return fake_locked_tick

    def test_wall_hit_never_calls_delivery_transport(self):
        with patch.object(
            self.daemon, "notify",
            side_effect=AssertionError("control command attempted delivery"),
        ):
            code, reply = self._control_wall_hit()

        self.assertEqual(0, code)
        self.assertTrue(reply["recorded"])
        state = self.daemon.merge_state(
            self.daemon.load_json(self.daemon.STATE_PATH, {})
        )
        self.assertEqual({}, state["incidents"])
        self.assertEqual(1, state["operationalCounters"]["claude_wall_hits"])
        self.assertTrue(state["wallHitTombstones"])

    def test_unclassified_keepalive_failure_does_not_fabricate_refresh_401(self):
        sandbox = Path(self.tempdir.name) / "auth-failure"
        sandbox.mkdir()
        claude = sandbox / "claude"
        ctl = sandbox / "subswitchctl"
        claude.write_text(
            "#!/bin/bash\nprintf '\\033[31mHTTP 401 authentication failed\\033[0m\\n'\nexit 17\n"
        )
        ctl.write_text("#!/bin/bash\nexit 2\n")
        claude.chmod(0o755)
        ctl.chmod(0o755)
        log_path = sandbox / "keepalive.log"
        completed = subprocess.run(
            [str(REPO_ROOT / "bin" / "claude-keepalive"), str(self.home)],
            env={
                **os.environ,
                "SUBSWITCH_CLAUDE_BIN": str(claude),
                "SUBSWITCHCTL_BIN": str(ctl),
                "SUBSWITCH_KEEPALIVE_LOG": str(log_path),
            },
            capture_output=True, text=True, check=False,
        )

        self.assertNotEqual(0, completed.returncode)
        self.assertNotIn("\x1b", log_path.read_text(encoding="utf-8"))

        state = self.daemon.default_state()
        state["claudeKeepaliveRefreshes"][str(self.home)] = {
            "requestedAt": self.RESET,
            "wallObservedAt": self.NOW,
            "status": "failed",
            "exitCode": completed.returncode,
        }
        snapshot = self.daemon.ProviderSnapshot(
            "claude", "1", (self.daemon.AccountSnapshot("1"),)
        )
        snapshot = self.daemon.apply_claude_keepalive_refresh_failures(
            snapshot, self.config["claude"], state
        )
        self.assertIsNone(snapshot.accounts[0].probe_error)
        self.assertEqual("failed", state["claudeKeepaliveRefreshes"][str(self.home)]["status"])
        self.assertEqual({}, state["incidents"])

    def test_keepalive_wall_is_success_only_after_wall_hit_accepts_it(self):
        sandbox = Path(self.tempdir.name) / "wall"
        sandbox.mkdir()
        claude = sandbox / "claude"
        claude.write_text("#!/bin/bash\nprintf '%s\\n' \"$WALL_BANNER\"\nexit 1\n")
        claude.chmod(0o755)
        current_reset = (
            datetime.now(timezone.utc) + timedelta(hours=1)
        ).strftime("%-I:%M%p (UTC)").lower()
        completed = subprocess.run(
            [str(REPO_ROOT / "bin" / "claude-keepalive"), str(self.home)],
            env={
                **os.environ,
                "SUBSWITCH_CLAUDE_BIN": str(claude),
                "SUBSWITCHCTL_BIN": str(REPO_ROOT / "bin" / "subswitchctl"),
                "SUBSWITCH_KEEPALIVE_LOG": str(sandbox / "keepalive.log"),
                "WALL_BANNER": (
                    "You've hit your session limit · resets %s" % current_reset
                ),
            },
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(0, completed.returncode, completed.stderr)
        persisted = self.daemon.merge_state(
            self.daemon.load_json(self.daemon.STATE_PATH, {})
        )
        self.assertIn(str(self.home), persisted["providers"]["claude"]["walled"])

    def test_keepalive_unknown_success_output_is_failure(self):
        sandbox = Path(self.tempdir.name) / "unknown"
        sandbox.mkdir()
        claude = sandbox / "claude"
        ctl = sandbox / "subswitchctl"
        claude.write_text("#!/bin/bash\nprintf 'unexpected success\\n'\nexit 0\n")
        ctl.write_text("#!/bin/bash\nexit 2\n")
        claude.chmod(0o755)
        ctl.chmod(0o755)

        completed = subprocess.run(
            [str(REPO_ROOT / "bin" / "claude-keepalive"), str(self.home)],
            env={
                **os.environ,
                "SUBSWITCH_CLAUDE_BIN": str(claude),
                "SUBSWITCHCTL_BIN": str(ctl),
                "SUBSWITCH_KEEPALIVE_LOG": str(sandbox / "keepalive.log"),
            },
            capture_output=True, text=True, check=False,
        )

        self.assertNotEqual(0, completed.returncode)

    def test_reset_refresh_runs_after_unlock_and_child_wall_persists(self):
        state = self._expired_latch_state()
        runner_calls = []

        def runner(arguments, **_kwargs):
            runner_calls.append(list(arguments))
            probe = self.daemon.acquire_control_lock(timeout_seconds=0)
            self.assertIsNotNone(probe, "keepalive ran while tick held the lock")
            self.daemon.release_control_lock(probe)
            code, _reply = self._control_wall_hit(
                "You've hit your usage limit · resets 9:30pm (UTC)",
                self.RESET + 1,
            )
            return code, "", ""

        with patch.object(
            self.daemon, "_tick_under_control_lock",
            side_effect=self._fake_locked_tick(state),
        ), patch.object(self.daemon, "run_command", side_effect=runner):
            self.daemon.tick(self.tick_config, state, False, self.log)

        self.assertEqual(
            [[str(REPO_ROOT / "bin" / "claude-keepalive"), str(self.home)]],
            runner_calls,
        )
        persisted = self.daemon.merge_state(
            self.daemon.load_json(self.daemon.STATE_PATH, {})
        )
        self.assertIn(str(self.home), persisted["providers"]["claude"]["walled"])
        self.assertEqual(
            "succeeded",
            persisted["claudeKeepaliveRefreshes"][str(self.home)]["status"],
        )

    def test_crash_after_refresh_execution_does_not_execute_again(self):
        state = self._expired_latch_state()
        calls = []

        def crash_after_execution(arguments, **_kwargs):
            calls.append(list(arguments))
            raise SystemExit("crash after child execution")

        with patch.object(
            self.daemon, "_tick_under_control_lock",
            side_effect=self._fake_locked_tick(state),
        ), patch.object(
            self.daemon, "run_command", side_effect=crash_after_execution
        ), self.assertRaisesRegex(SystemExit, "crash after child execution"):
            self.daemon.tick(self.tick_config, state, False, self.log)

        restarted = self.daemon.merge_state(
            self.daemon.load_json(self.daemon.STATE_PATH, {})
        )
        # Contract change (fold 52): pendingness is time-bounded, so the
        # runner takes the tick's clock. This test owns "never executed
        # twice"; the bound itself, and what happens past it, is fold 52's.
        with patch.object(self.daemon, "run_command") as runner:
            self.daemon.execute_pending_claude_keepalive_refreshes(
                restarted, self.log, self.NOW + 1.0,
            )
        runner.assert_not_called()
        self.assertEqual(1, len(calls))
        self.assertEqual(
            "requested",
            restarted["claudeKeepaliveRefreshes"][str(self.home)]["status"],
        )

    def test_wall_union_is_not_overwritten_by_switch_bookkeeping(self):
        memory = self.daemon.default_state()
        disk = self.daemon.default_state()
        memory_provider = memory["providers"]["claude"]
        disk_provider = disk["providers"]["claude"]
        memory_provider["last_switch_at"] = {"claude": 100.0}
        disk_provider["last_switch_at"] = {"claude": 100.0}
        memory_provider["walled"] = {
            "/A-pane": {"observedAt": 101.0, "wallStatus": "pane"}
        }
        disk_provider["walled"] = {
            "/B-keepalive": {
                "observedAt": 102.0, "wallStatus": "control", "source": "keepalive"
            }
        }

        self.daemon.merge_control_owned_state(memory, disk)

        self.assertEqual(
            {"/A-pane", "/B-keepalive"},
            set(memory["providers"]["claude"]["walled"]),
        )
        self.assertNotIn(
            "walled", self.daemon.CONTROL_OWNED_PROVIDER_SWITCH_BOOKKEEPING_FIELDS
        )

    def test_keepalive_log_strips_terminal_controls(self):
        sandbox = Path(self.tempdir.name) / "controls"
        sandbox.mkdir()
        claude = sandbox / "claude"
        ctl = sandbox / "subswitchctl"
        claude.write_bytes(
            b"#!/bin/bash\nprintf '\\033]0;owned\\a\\033[31mAUTH\\033[0m\\r\\b\\n'\nexit 3\n"
        )
        ctl.write_text("#!/bin/bash\nexit 2\n")
        claude.chmod(0o755)
        ctl.chmod(0o755)
        log_path = sandbox / "keepalive.log"

        completed = subprocess.run(
            [str(REPO_ROOT / "bin" / "claude-keepalive"), str(self.home)],
            env={
                **os.environ,
                "SUBSWITCH_CLAUDE_BIN": str(claude),
                "SUBSWITCHCTL_BIN": str(ctl),
                "SUBSWITCH_KEEPALIVE_LOG": str(log_path),
            },
            capture_output=True, text=True, check=False,
        )

        self.assertNotEqual(0, completed.returncode)
        log_bytes = log_path.read_bytes()
        self.assertIn(b"AUTH", log_bytes)
        self.assertFalse(any(byte < 32 and byte not in (9, 10) for byte in log_bytes))


if __name__ == "__main__":
    import unittest

    unittest.main()
