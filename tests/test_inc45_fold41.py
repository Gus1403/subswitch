#!/usr/bin/env python3
"""Fold 41: keepalive-observed Claude walls remain walls, not auth failures."""

import contextlib
import io
import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from tests.test_subswitchd_unit import REPO_ROOT, SubswitchdTestCase


class ClaudeKeepaliveWallTests(SubswitchdTestCase):
    NOW = datetime(2026, 9, 3, 18, 40, tzinfo=timezone.utc).timestamp()
    RESET = datetime(2026, 9, 3, 20, 30, tzinfo=timezone.utc).timestamp()
    BANNER = "You've hit your session limit · resets 10:30pm (Europe/Berlin)"

    def setUp(self):
        super().setUp()
        self.home = (Path(self.tempdir.name) / ".claude-3").resolve()
        self.home.mkdir()
        self._write_credentials({
            "claudeAiOauth": {
                "accessToken": "expired-access",
                "refreshToken": "still-refreshable",
                "expiresAt": int((self.NOW - 60) * 1000),
            }
        })
        self.config = {
            "notify": False,
            "claude": {
                "enabled": True,
                "homes": [str(self.home)],
                "invisibleThresholdSeconds": 0,
            },
            "codex": {"enabled": False},
        }
        self.daemon.atomic_write(
            self.daemon.CONFIG_PATH,
            json.dumps(self.config, indent=2) + "\n",
        )

    def _write_credentials(self, payload):
        (self.home / ".credentials.json").write_text(
            json.dumps(payload), encoding="utf-8"
        )

    def _wall_hit(self):
        output = io.StringIO()
        with patch.object(self.daemon.time, "time", return_value=self.NOW), \
                contextlib.redirect_stdout(output):
            code = self.daemon.control_main([
                "wall-hit", "--provider", "claude", "--home", str(self.home),
                "--banner", self.BANNER, "--source", "keepalive",
            ])
        self.assertEqual(0, code)
        return json.loads(output.getvalue()), self.daemon.merge_state(
            self.daemon.load_json(self.daemon.STATE_PATH, {})
        )

    def _snapshot(self, error=None, probe_error=None):
        return self.daemon.ProviderSnapshot(
            "claude",
            "1",
            (
                self.daemon.AccountSnapshot(
                    "1",
                    observed_at=self.NOW,
                    error=error,
                    probe_error=probe_error,
                    credential_usable=True,
                ),
            ),
        )

    def _telemetry_state(self, state):
        state["claudeTelemetry"] = {"at": self.NOW, "payload": {
            "activeAccountNumber": 1,
            "accounts": [{
                "number": 1,
                "email": "owner@example.com",
                "usageStatus": "unavailable",
            }],
        }}
        return state

    def _collect(self, state):
        return self.daemon.collect_claude(
            self.config["claude"], self.NOW + 301, self.log, state,
            telemetry=False, runtime_config=self.config, probe_slots=("1",),
        )

    def test_keepalive_banner_control_latches_then_tick_opens_incident(self):
        reply, persisted = self._wall_hit()

        self.assertEqual({
            "home": str(self.home),
            "recorded": True,
            "resetAt": self.RESET,
            "source": "keepalive",
        }, reply)
        latch = persisted["providers"]["claude"]["walled"][str(self.home)]
        self.assertEqual("1", latch["accountId"])
        self.assertEqual(self.RESET, latch["resetAt"])
        self.assertEqual(self.BANNER.lower(), self.daemon.canonical_banner_text(
            latch["wallStatus"]
        ))
        iid = self.daemon.incident_id(
            "claude", str(self.home), "walled-account"
        )
        self.assertNotIn(iid, persisted["incidents"])
        self.daemon.evaluate_wall_incidents(
            persisted,
            self.daemon.claude_wall_incident_hits(persisted, []),
            [], self.NOW, self.log, False,
        )
        self.assertEqual("open", persisted["incidents"][iid]["status"])
        self.assertEqual(self.RESET, persisted["incidents"][iid]["resetAt"])
        self.assertEqual(
            1, persisted["operationalCounters"]["claude_walled_accounts_now"]
        )
        self.assertEqual(
            1, persisted["operationalCounters"]["claude_wall_hits"]
        )

        memory = self.daemon.default_state()
        self.daemon.merge_control_owned_state(memory, persisted)
        self.assertEqual(
            latch,
            memory["providers"]["claude"]["walled"][str(self.home)],
        )
        self.assertEqual("open", memory["incidents"][iid]["status"])

    def test_same_keepalive_banner_twice_is_one_hit(self):
        self._wall_hit()
        _reply, state = self._wall_hit()

        self.assertEqual(1, state["operationalCounters"]["claude_wall_hits"])
        self.daemon.evaluate_wall_incidents(
            state, self.daemon.claude_wall_incident_hits(state, []),
            [], self.NOW, self.log, False,
        )
        self.assertEqual(1, state["wallCounters"]["claude"]["detected"])
        iid = self.daemon.incident_id(
            "claude", str(self.home), "walled-account"
        )
        self.assertEqual(1, state["incidents"][iid]["generation"])

    def test_same_banner_after_reset_is_consumed_not_reparsed_as_tomorrow(self):
        _reply, first = self._wall_hit()
        self.daemon.evaluate_wall_incidents(
            first, self.daemon.claude_wall_incident_hits(first, []),
            [], self.NOW, self.log, False,
        )
        output = io.StringIO()
        with patch.object(
            self.daemon.time, "time", return_value=self.RESET + 1
        ), contextlib.redirect_stdout(output):
            code = self.daemon.control_main([
                "wall-hit", "--provider", "claude", "--home", str(self.home),
                "--banner", self.BANNER, "--source", "keepalive",
            ])

        self.assertEqual(0, code)
        self.assertFalse(json.loads(output.getvalue())["recorded"])
        state = self.daemon.merge_state(
            self.daemon.load_json(self.daemon.STATE_PATH, {})
        )
        self.assertNotIn(
            str(self.home), state["providers"]["claude"]["walled"]
        )
        self.assertEqual(1, state["operationalCounters"]["claude_wall_hits"])
        iid = self.daemon.incident_id(
            "claude", str(self.home), "walled-account"
        )
        self.assertEqual("resolved", state["incidents"][iid]["status"])

    def test_expired_access_token_on_walled_home_is_not_invisible_or_auth_dead(self):
        _reply, state = self._wall_hit()
        self._telemetry_state(state)
        with patch.object(
            self.daemon, "refresh_claude_oauth",
            side_effect=AssertionError("walled home must not attempt token refresh"),
        ):
            snapshot = self._collect(state)
        self.assertIn("walled until", snapshot.accounts[0].probe_error)

        self.daemon.scan_invisible_claude_accounts(
            self.config["claude"], state, snapshot, self.NOW + 301, self.log,
            False, runtime_config=self.config,
        )
        self.daemon.scan_unusable_claude_fleet(
            self.config["claude"], state, snapshot, self.NOW + 301, self.log,
            False, runtime_config=self.config,
        )

        self.assertEqual({}, state["claudeInvisible"])
        # A fleet made entirely of positively walled homes now opens the
        # fleet episode; the expired access token still is not auth death.
        self.assertIn("since", state["claudeFleetUnusable"])
        self.assertNotIn(
            self.daemon.incident_id("claude", "1", "account-unusable"),
            state["incidents"],
        )
        log_text = self.log.path.read_text() if self.log.path.exists() else ""
        self.assertNotIn("NO usable token", log_text)
        self.assertNotIn("INVISIBLE CLAUDE ACCOUNT", log_text)

    def test_walled_home_without_local_tokens_reports_the_wall_not_auth_death(self):
        _reply, state = self._wall_hit()
        self._write_credentials({"claudeAiOauth": {}})
        self._telemetry_state(state)

        with patch.object(
            self.daemon, "refresh_claude_oauth",
            side_effect=AssertionError("walled home must not attempt token refresh"),
        ):
            snapshot = self._collect(state)

        account = snapshot.accounts[0]
        self.assertIn("walled until", account.error)
        self.assertNotEqual("credentials-empty", account.error)
        self.assertEqual((), account.windows)

    def test_reset_clears_latch_requests_one_single_home_refresh_and_resolves(self):
        _reply, state = self._wall_hit()
        self.daemon.evaluate_wall_incidents(
            state, self.daemon.claude_wall_incident_hits(state, []),
            [], self.NOW, self.log, False,
        )
        commands = []

        def runner(arguments, **_kwargs):
            commands.append(list(arguments))
            return 0, "", ""

        with patch.object(self.daemon, "run_command", side_effect=runner):
            self.daemon.apply_claude_wall_hits(
                self._snapshot(), [], self.config["claude"], state, self.RESET
            )
            self.daemon.apply_claude_wall_hits(
                self._snapshot(), [], self.config["claude"], state, self.RESET + 1
            )
            self.daemon._write_control_state(state)
            self.daemon.execute_pending_claude_keepalive_refreshes(
                state, self.log
            )
            self.daemon.execute_pending_claude_keepalive_refreshes(
                state, self.log
            )

        self.assertEqual(
            [[str(REPO_ROOT / "bin" / "claude-keepalive"), str(self.home)]],
            commands,
        )
        self.assertNotIn(
            str(self.home), state["providers"]["claude"]["walled"]
        )
        refresh = state["claudeKeepaliveRefreshes"][str(self.home)]
        self.assertEqual(self.RESET, refresh["requestedAt"])
        self.assertEqual("succeeded", refresh["status"])
        iid = self.daemon.incident_id(
            "claude", str(self.home), "walled-account"
        )
        self.assertEqual("resolved", state["incidents"][iid]["status"])

    def test_empty_credentials_on_nonwalled_home_still_goes_auth_dead(self):
        snapshot = self._snapshot(
            error="credentials-empty", probe_error="credentials-empty"
        )
        result = self.daemon.evaluate(
            snapshot,
            self.daemon.PolicyState(),
            self.daemon.PolicyConfig(harvest_enabled=False),
            self.NOW,
        )
        self.assertIn(
            "1", result.next_state.auth_dead_accounts.get("claude", {})
        )
        state = self.daemon.default_state()
        self.daemon.sync_auth_dead_incidents(
            "claude", self.config["claude"], state,
            snapshot, result.next_state, {}, set(), self.NOW, self.log, False,
        )
        iid = self.daemon.incident_id("claude", "1", "account-unusable")
        self.assertEqual("open", state["incidents"][iid]["status"])
        self.assertIn("reason=credentials-empty", state["incidents"][iid]["detail"])

    def test_keepalive_runner_observes_banner_for_only_requested_home(self):
        sandbox = Path(self.tempdir.name) / "runner"
        sandbox.mkdir()
        claude = sandbox / "claude"
        ctl = sandbox / "subswitchctl"
        argv_file = sandbox / "ctl-argv"
        home_file = sandbox / "claude-home"
        claude.write_text(
            "#!/bin/bash\nprintf '%s' \"$CLAUDE_CONFIG_DIR\" > \"$KEEPALIVE_HOME_FILE\"\n"
            "printf \"%s\\n\" \"$KEEPALIVE_BANNER\"\nexit 1\n",
            encoding="utf-8",
        )
        ctl.write_text(
            "#!/bin/bash\nprintf '%s\\0' \"$@\" > \"$KEEPALIVE_ARGV_FILE\"\n",
            encoding="utf-8",
        )
        claude.chmod(0o755)
        ctl.chmod(0o755)
        environment = {
            **os.environ,
            "SUBSWITCH_CLAUDE_BIN": str(claude),
            "SUBSWITCHCTL_BIN": str(ctl),
            "SUBSWITCH_KEEPALIVE_LOG": str(sandbox / "keepalive.log"),
            "KEEPALIVE_ARGV_FILE": str(argv_file),
            "KEEPALIVE_HOME_FILE": str(home_file),
            "KEEPALIVE_BANNER": self.BANNER,
        }

        completed = subprocess.run(
            [str(REPO_ROOT / "bin" / "claude-keepalive"), str(self.home)],
            capture_output=True, text=True, env=environment, check=False,
        )

        self.assertEqual(0, completed.returncode, completed.stderr)
        self.assertEqual(str(self.home), home_file.read_text(encoding="utf-8"))
        self.assertEqual([
            "wall-hit", "--provider", "claude", "--home", str(self.home),
            "--banner", self.BANNER, "--source", "keepalive",
        ], argv_file.read_bytes().decode().rstrip("\0").split("\0"))

    def test_keepalive_config_mode_skips_homes_without_credentials(self):
        sandbox = Path(self.tempdir.name) / "config-mode"
        sandbox.mkdir()
        logged_out = (Path(self.tempdir.name) / ".claude-9").resolve()
        logged_out.mkdir()
        claude = sandbox / "claude"
        calls = sandbox / "calls"
        claude.write_text(
            "#!/bin/bash\nprintf '%s\\n' \"$CLAUDE_CONFIG_DIR\" >> \"$KEEPALIVE_CALLS\"\n"
            "printf 'OK\\n'\n",
            encoding="utf-8",
        )
        claude.chmod(0o755)
        self.daemon.atomic_write(
            self.daemon.CONFIG_PATH,
            json.dumps({
                "claude": {"homes": [str(logged_out), str(self.home)]},
            }) + "\n",
        )

        completed = subprocess.run(
            [str(REPO_ROOT / "bin" / "claude-keepalive")],
            capture_output=True, text=True, check=False,
            env={
                **os.environ,
                "SUBSWITCH_CONFIG_HOME": str(self.config_root),
                "SUBSWITCH_CLAUDE_BIN": str(claude),
                "SUBSWITCHCTL_BIN": str(sandbox / "absent-subswitchctl"),
                "SUBSWITCH_KEEPALIVE_LOG": str(sandbox / "keepalive.log"),
                "KEEPALIVE_CALLS": str(calls),
            },
        )

        self.assertEqual(0, completed.returncode, completed.stderr)
        self.assertEqual(
            [str(self.home)],
            calls.read_text(encoding="utf-8").split(),
        )


if __name__ == "__main__":
    import unittest

    unittest.main()
