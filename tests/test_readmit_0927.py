"""Regressions for the September 27 idle-home readmission failures."""

import json
import contextlib
import io
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from daemon.health import assess
from tests.test_subswitchd_unit import SubswitchdTestCase, FakeSchedulerClock, Response


ROOT = Path(__file__).resolve().parents[1]


class CodexReadmissionTests(SubswitchdTestCase):
    def run_main(self, *arguments):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = self.d.main(list(arguments))
        return code, stdout.getvalue(), stderr.getvalue()

    def test_refreshed_home_is_refused_by_every_control_admission_surface(self):
        first = self._tick_home("codex-current")
        refreshed = self._tick_home("codex-refreshed")
        now = time.time()
        state = self.d.default_state()
        config = {"enforce": True, "notify": False, "claude": {"enabled": False},
                  "codex": {"enabled": True, "homes": [str(first), str(refreshed)],
                            "planGuard": False, "harvest": {"enabled": False}}}
        self.config_root.mkdir(parents=True, exist_ok=True)
        (self.config_root / "config.json").write_text(json.dumps(config))
        (self.config_root / "codex-current").write_text(str(first) + "\n")
        reset = now + 2000
        def account(home, observed, error=None):
            return self.d.AccountSnapshot(
                str(home), () if error else (
                    self.d.Window("weekly", 10, self.d.WindowKind.WEEKLY, reset),
                ), None if error else observed, error,
                probe_error=error, probe_succeeded_at=None if error else observed,
                probe_allowed=True,
            )
        old = account(refreshed, now - 60)
        state["snapshots"]["codex"] = self.d.snapshot_json(
            self.d.ProviderSnapshot("codex", str(first),
                                    (account(first, now - 60), old))
        )
        state["codexKeepaliveRefreshes"][str(refreshed)] = {
            "status": "succeeded", "episode": "old-token", "completedAt": now - 10,
            "refreshedEpisode": self.d._codex_refresh_identity(str(refreshed)),
        }
        state["probeLedger"]["codex"][str(refreshed)] = {
            "source": "direct", "reason": "success", "direct_reason": "success",
            "observed_at": now - 60,
        }
        def save():
            self.d.atomic_write(self.config_root / "state.json", json.dumps(state))
        for snapshot_account in (old, account(refreshed, now - 60, "codex-refresh-pending")):
            state["snapshots"]["codex"] = self.d.snapshot_json(
                self.d.ProviderSnapshot("codex", str(first),
                                        (account(first, now - 60), snapshot_account))
            )
            save()
            code, output, _ = self.run_main("codex-home", "--check", str(refreshed))
            self.assertEqual(0, code)
            self.assertEqual({"admissible": False, "reason": "auth", "resetAt": None},
                             json.loads(output))
            code, output, _ = self.run_main("codex-homes", "--json")
            self.assertEqual(0, code)
            self.assertFalse(next(row for row in json.loads(output)
                                  if row["home"] == str(refreshed))["freshHealthy"])
            code, output, _ = self.run_main("codex-rotate", "--exhausted", str(first))
            self.assertNotEqual(0, code)
            self.assertNotIn(str(refreshed), output)
            (self.config_root / "codex-current").write_text(str(refreshed) + "\n")
            self.assertNotEqual((0, str(refreshed) + "\n"),
                                self.run_main("codex-home")[:2])
            (self.config_root / "codex-current").write_text(str(first) + "\n")

        state["snapshots"]["codex"] = self.d.snapshot_json(
            self.d.ProviderSnapshot("codex", str(first),
                                    (account(first, now - 60), account(refreshed, now)))
        )
        state["probeLedger"]["codex"][str(refreshed)]["observed_at"] = now
        save()
        self.assertTrue(json.loads(self.run_main(
            "codex-home", "--check", str(refreshed),
        )[1])["admissible"])

    def test_new_token_401_is_reported_without_a_second_refresh(self):
        home = self._tick_home("codex-new-token-401")
        state = self.d.default_state()
        episode = self.d._codex_refresh_identity(str(home))
        state["codexKeepaliveRefreshes"][str(home)] = {
            "status": "succeeded", "episode": "old-token",
            "refreshedEpisode": episode, "completedAt": 900,
        }
        state["probeLedger"]["codex"][str(home)] = {
            "reason": "http-401", "last_outcome_clock": {"wall": 950},
            "last_direct_probe_at": 950,
        }
        observed = self.d.ProviderSnapshot("codex", str(home), (
            self.d.AccountSnapshot(str(home), (), None, "HTTP 401", probe_error="HTTP 401"),
        ))
        with patch.object(self.d, "run_command", return_value=(0, "", "")) as runner:
            result = self.d.refresh_codex_401_accounts(observed, state, 1000, self.log)
        runner.assert_not_called()
        self.assertEqual("HTTP 401", result.accounts[0].error)

    def test_direct_read_without_allowed_verifies_refresh_permanently(self):
        home = self._tick_home("codex-optional-allowed")
        state = self.d.default_state()
        state["codexKeepaliveRefreshes"][str(home)] = {
            "status": "succeeded", "completedAt": 900,
        }
        state["probeLedger"]["codex"][str(home)] = {
            "source": "direct", "direct_reason": "success", "reason": "success",
            "observed_at": 950,
        }
        account = self.d.AccountSnapshot(str(home), (
            self.d.Window("weekly", 10, self.d.WindowKind.WEEKLY, 2000),
        ), 950, probe_succeeded_at=950, probe_allowed=None)
        verified = self.d._gate_unverified_codex_refreshes(
            self.d.ProviderSnapshot("codex", str(home), (account,)), state,
        )
        self.assertIsNone(verified.accounts[0].error)
        self.assertIsNone(verified.accounts[0].probe_allowed)
        self.assertEqual("verified", state["codexKeepaliveRefreshes"][str(home)]["status"])
        state["probeLedger"]["codex"][str(home)]["reason"] = "http-429"
        failed = self.d.AccountSnapshot(str(home), (), None, "transport: timeout",
                                        probe_error="transport: timeout")
        self.assertFalse(self.d._codex_refresh_usage_unverified(state, str(home)))
        gated = self.d._gate_unverified_codex_refreshes(
            self.d.ProviderSnapshot("codex", str(home), (failed,)), state,
        )
        self.assertEqual("transport: timeout", gated.accounts[0].error)

    def test_unverified_refresh_is_unknown_for_fleet_alert(self):
        home = self._tick_home("codex-fleet-pending")
        state = self.d.default_state()
        state["codexKeepaliveRefreshes"][str(home)] = {
            "status": "succeeded", "completedAt": 900,
        }
        snapshot = self.d.ProviderSnapshot("codex", str(home), (
            self.d.AccountSnapshot(str(home), (), None, "codex-refresh-pending",
                                   probe_error="codex-refresh-pending"),
        ))
        self.assertEqual("refresh-pending", self.d._codex_home_admissibility_reasons(
            {"homes": [str(home)]}, state, snapshot, 1000,
        )[str(home)])
        self.assertEqual({}, self.d._codex_fleet_unusable_evidence(
            {"homes": [str(home)]}, state, snapshot, 1000,
        ))

    def test_concurrent_same_account_token_rotation_is_not_dead_auth(self):
        home = self._tick_home("codex-concurrent-refresh")
        state = self.d.default_state()
        observed = self.d.ProviderSnapshot("codex", str(home), (
            self.d.AccountSnapshot(str(home), (), None, "HTTP 401", probe_error="HTTP 401"),
        ))
        def concurrent_refresh(*_args, **_kwargs):
            path = home / "auth.json"
            auth = json.loads(path.read_text())
            auth["tokens"]["access_token"] = "session-rotated-token"
            path.write_text(json.dumps(auth))
            return 2, "", ""
        with patch.object(self.d, "run_command", side_effect=concurrent_refresh):
            pending = self.d.refresh_codex_401_accounts(observed, state, 1000, self.log)
        self.assertEqual("succeeded", state["codexKeepaliveRefreshes"][str(home)]["status"])
        self.assertEqual("codex-refresh-pending", pending.accounts[0].error)

    def test_later_401_after_verified_usage_can_refresh_once(self):
        home = self._tick_home("codex-later-401")
        state = self.d.default_state()
        previous = self.d._codex_refresh_identity(str(home))
        state["codexKeepaliveRefreshes"][str(home)] = {
            "status": "succeeded", "episode": "older-token",
            "refreshedEpisode": previous, "completedAt": 900,
        }
        state["probeLedger"]["codex"][str(home)] = {
            "source": "direct", "direct_reason": "success", "reason": "http-401",
            "observed_at": 950, "last_outcome_clock": {"wall": 1000},
        }
        observed = self.d.ProviderSnapshot("codex", str(home), (
            self.d.AccountSnapshot(str(home), (), None, "HTTP 401", probe_error="HTTP 401"),
        ))
        def refresh(*_args, **_kwargs):
            path = home / "auth.json"
            auth = json.loads(path.read_text())
            auth["tokens"]["access_token"] = "later-renewed-token"
            path.write_text(json.dumps(auth))
            return 0, "", ""
        with patch.object(self.d, "run_command", side_effect=refresh) as runner:
            pending = self.d.refresh_codex_401_accounts(observed, state, 1000, self.log)
        runner.assert_called_once()
        self.assertEqual("succeeded", state["codexKeepaliveRefreshes"][str(home)]["status"])
        self.assertEqual(previous, state["codexKeepaliveRefreshes"][str(home)]["episode"])
        self.assertEqual("codex-refresh-pending", pending.accounts[0].error)

    def test_probe_only_401_triggers_one_refresh(self):
        home = self._tick_home("codex-probe-401")
        state = self.d.default_state()
        self.d.STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        self.d.STATE_PATH.write_text(json.dumps(state), encoding="utf-8")
        observed = self.d.ProviderSnapshot("codex", str(home), (
            self.d.AccountSnapshot(str(home), (), None, None, probe_error="HTTP 401"),
        ))
        def refresh(*_args, **_kwargs):
            path = home / "auth.json"
            auth = json.loads(path.read_text())
            auth["tokens"]["access_token"] = "renewed-access-token"
            path.write_text(json.dumps(auth))
            return 0, "", ""
        with patch.object(self.d, "run_command", side_effect=refresh) as runner:
            refreshed = self.d.refresh_codex_401_accounts(observed, state, 1000, self.log)
        self.assertEqual(1, runner.call_count)
        self.assertEqual("succeeded", state["codexKeepaliveRefreshes"][str(home)]["status"])
        restarted = self.d.merge_state(json.loads(json.dumps(state)))
        self.assertEqual("succeeded", restarted["codexKeepaliveRefreshes"][str(home)]["status"])
        self.assertEqual("codex-refresh-pending", refreshed.accounts[0].error)

    def test_refresh_waits_for_new_token_usage_before_admission(self):
        home = self._tick_home("codex-refresh-admission")
        state = self.d.default_state()
        state["probeLedger"]["codex"][str(home)] = {
            "reason": "http-401", "observed_at": 990,
            "last_direct_probe_at": 995,
            "last_outcome_clock": {"wall": 995},
            "backoff_until_wall": 1900, "direct_until_wall": 1850,
            "source": "direct", "direct_reason": "success",
            "windows": [{"name": "fiveHour", "used_percent": 0.0,
                         "kind": "five_hour", "resets_at": 2000}],
        }
        self.d.STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        self.d.STATE_PATH.write_text(json.dumps(state), encoding="utf-8")
        observed = self.d.ProviderSnapshot("codex", str(home), (
            self.d.AccountSnapshot(str(home), (
                self.d.Window("fiveHour", 0.0, self.d.WindowKind.FIVE_HOUR, 2000),
            ), 990, None, probe_error="HTTP 401", probe_succeeded_at=990),
        ))

        def refresh(*_args, **_kwargs):
            path = home / "auth.json"
            auth = json.loads(path.read_text())
            auth["tokens"]["access_token"] = "renewed-access-token"
            path.write_text(json.dumps(auth))
            return 0, "", ""

        with patch.object(self.d, "run_command", side_effect=refresh):
            pending = self.d.refresh_codex_401_accounts(observed, state, 1000, self.log)
        account = pending.accounts[0]
        self.assertEqual("codex-refresh-pending", account.error)
        self.assertEqual((), account.windows)
        self.assertFalse(self.d.evaluate_account(account, self.d.policy_config(
            {"homes": [str(home)]}, {}, "codex",
        ), 1000).healthy)
        allowed = self.d.direct_probe_budget(
            state, self.d._provider_key("codex", str(home)), 1000, {}, self.log,
            reserve=False, phase_ready=False, clock=FakeSchedulerClock(1000, 1000),
        )
        self.assertTrue(allowed.allowed, allowed.reason)

    def test_401_admissibility_reason_is_login_dead_even_with_old_exhaustion_latch(self):
        home = self._tick_home("codex-auth-label")
        state = self.d.default_state()
        state["providers"]["codex"]["exhausted"][str(home)] = {
            "observedAt": 900, "resetAt": 2000, "reason": "provider-wall",
        }
        observed = self.d.ProviderSnapshot("codex", str(home), (
            self.d.AccountSnapshot(str(home), (), None, None, probe_error="HTTP 401"),
        ))
        reasons = self.d._codex_home_admissibility_reasons(
            {"homes": [str(home)]}, state, observed, 1000,
        )
        self.assertEqual("login-dead", reasons[str(home)])
        with patch.object(self.d, "_persisted_codex_snapshot", return_value=observed):
            check = self.d._codex_home_check_payload(
                str(home), {"codex": {"homes": [str(home)]}}, state, 1000,
            )
        self.assertEqual({"admissible": False, "reason": "login-dead", "resetAt": None}, check)
        state["providers"]["codex"].setdefault("auth_dead_accounts", {}).setdefault(
            "codex", {},
        )[str(home)] = 900
        self.assertEqual("login-dead", self.d._codex_home_admissibility_reasons(
            {"homes": [str(home)]}, state, observed, 1000,
        )[str(home)])

    def test_refreshed_token_gets_first_read_before_old_401_backoff(self):
        home = self._tick_home("codex-new-token")
        state = self.d.default_state()
        state["codexKeepaliveRefreshes"] = {str(home): {
            "status": "succeeded", "completedAt": 990,
            "episode": "prior-auth-file-digest",
            "refreshedEpisode": self.d._codex_refresh_identity(str(home)),
        }}
        state["probeLedger"]["codex"][str(home)] = {
            "reason": "http-401", "last_direct_probe_at": 950,
            "last_outcome_clock": {"wall": 950},
            "backoff_until_wall": 1900, "direct_until_wall": 1850,
            "source": "direct", "direct_reason": "success",
            "observed_at": 950,
            "windows": [{"name": "fiveHour", "used_percent": 0.0,
                         "kind": "five_hour", "resets_at": 2000}],
        }
        state = self.d.merge_state(json.loads(json.dumps(state)))
        self.d.STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        self.d.STATE_PATH.write_text(json.dumps(state), encoding="utf-8")
        key = self.d._provider_key("codex", str(home))
        allowed = self.d.direct_probe_budget(
            state, key, 1000, {}, self.log, reserve=False, phase_ready=False,
            clock=FakeSchedulerClock(1000, 1000),
        )
        self.assertTrue(allowed.allowed, allowed.reason)
        state["probeLedger"]["codex"][str(home)]["reason"] = "http-429"
        self.d.STATE_PATH.write_text(json.dumps(state), encoding="utf-8")
        denied = self.d.direct_probe_budget(
            state, key, 1000, {}, self.log, reserve=False, phase_ready=False,
            clock=FakeSchedulerClock(1000, 1000),
        )
        self.assertFalse(denied.allowed)

    def test_stale_pre_refresh_401_does_not_run_keepalive_twice(self):
        home = self._tick_home("codex-once")
        state = self.d.default_state()
        state["probeLedger"]["codex"][str(home)] = {
            "reason": "http-401", "last_direct_probe_at": 900,
            "last_outcome_clock": {"wall": 900},
        }
        observed = self.d.ProviderSnapshot("codex", str(home), (
            self.d.AccountSnapshot(str(home), (), None, None, probe_error="HTTP 401"),
        ))
        def refresh(*_args, **_kwargs):
            path = home / "auth.json"
            auth = json.loads(path.read_text())
            auth["tokens"]["access_token"] = "renewed-access-token"
            path.write_text(json.dumps(auth))
            return 0, "", ""
        with patch.object(self.d, "run_command", side_effect=refresh) as runner:
            self.d.refresh_codex_401_accounts(observed, state, 1000, self.log)
            self.d.refresh_codex_401_accounts(observed, state, 1060, self.log)
        self.assertEqual(1, runner.call_count)
        self.assertEqual("succeeded", state["codexKeepaliveRefreshes"][str(home)]["status"])

    def test_unchanged_successful_exec_stays_excluded_without_retry_storm(self):
        home = self._tick_home("codex-valid-unchanged")
        state = self.d.default_state()
        observed = self.d.ProviderSnapshot("codex", str(home), (
            self.d.AccountSnapshot(str(home), (
                self.d.Window("fiveHour", 0.0, self.d.WindowKind.FIVE_HOUR, 2000),
            ), 990, None, probe_error="HTTP 401"),
        ))
        def metadata_only(*_args, **_kwargs):
            path = home / "auth.json"
            auth = json.loads(path.read_text())
            auth["last_refresh"] = 1000
            path.write_text(json.dumps(auth))
            return 2, "", ""
        with patch.object(self.d, "run_command", side_effect=metadata_only) as runner, \
             patch.object(self.d.time, "time", return_value=1000):
            first = self.d.refresh_codex_401_accounts(observed, state, 1000, self.log)
            second = self.d.refresh_codex_401_accounts(observed, state, 1060, self.log)
        self.assertEqual(1, runner.call_count)
        self.assertEqual("unchanged", state["codexKeepaliveRefreshes"][str(home)]["status"])
        for account in (first.accounts[0], second.accounts[0]):
            self.assertEqual("codex-usage-auth-pending", account.error)
            self.assertEqual((), account.windows)
        self.assertFalse(self.d.DEAD_AUTH_RE.search(first.accounts[0].error))


class KeepaliveExitTests(unittest.TestCase):
    def _run(self, *, mutates, exit_code, metadata_only=False, other_account=False):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            home = root / "account"
            home.mkdir()
            auth = home / "auth.json"
            auth.write_text('{"tokens":{"account_id":"same","access_token":"old"}}')
            shim = root / ".local" / "bin" / "codex"
            shim.parent.mkdir(parents=True)
            shim.write_text("#!/bin/bash\n" + (
                'printf \'{"tokens":{"account_id":"same","access_token":"new"}}\' > "$CODEX_HOME/auth.json"\n'
                if mutates else
                'printf \'{"tokens":{"account_id":"same","access_token":"old"},"metadata":1}\' > "$CODEX_HOME/auth.json"\n'
                if metadata_only else
                'printf \'{"tokens":{"account_id":"different","access_token":"new"}}\' > "$CODEX_HOME/auth.json"\n'
                if other_account else ""
            ) + f"exit {exit_code}\n")
            shim.chmod(0o755)
            config = root / "config"
            (config / "logs").mkdir(parents=True)
            result = subprocess.run(
                [str(ROOT / "bin" / "codex-keepalive.sh"), str(home)],
                env={**os.environ, "HOME": str(root), "SUBSWITCH_CONFIG_HOME": str(config)},
                capture_output=True, text=True, timeout=10,
            )
            log_path = config / "logs" / "keepalive.log"
            return result.returncode, log_path.read_text() if log_path.exists() else ""

    def test_changed_auth_succeeds_despite_cli_exit_one_and_recent_mtime(self):
        code, log = self._run(mutates=True, exit_code=1)
        self.assertEqual(0, code)
        self.assertIn("refreshed", log)

    def test_cli_zero_without_auth_change_is_not_a_refresh(self):
        code, log = self._run(mutates=False, exit_code=0)
        self.assertEqual(2, code)
        self.assertIn("unchanged", log)

    def test_metadata_or_wrong_account_rewrite_is_not_a_refresh(self):
        for kwargs in ({"metadata_only": True}, {"other_account": True}):
            with self.subTest(kwargs=kwargs):
                code, log = self._run(mutates=False, exit_code=1, **kwargs)
                self.assertEqual(1, code)
                self.assertIn("refresh FAILED", log)


class ClaudeReadmissionTests(SubswitchdTestCase):
    def test_walled_home_still_gets_its_budgeted_direct_usage_read(self):
        home = Path(self.tempdir.name) / ".claude-1"
        home.mkdir()
        credential = home / ".credentials.json"
        credential.write_text(json.dumps({"claudeAiOauth": {"accessToken": "fixture-token"}}))
        credential.chmod(0o600)
        state = self.d.default_state()
        state["providers"]["claude"]["walled"][str(home)] = {
            "accountId": "1", "observedAt": 100, "resetAt": 2000,
            "reason": "provider-wall", "wallKind": "weekly",
        }
        payload = self.claude_payload(usageStatus="error", usageAgeSeconds=901)
        response = Response({"limits": [
            {"kind": "session", "percent": 0, "resets_at": "2099-01-01T00:00:00Z"},
            {"kind": "weekly_all", "percent": 100, "resets_at": "2099-01-08T00:00:00Z"},
        ]})
        with patch.object(self.d, "_claude_token_email", side_effect=self.verified_claude_owner), \
             patch.object(self.d.urllib.request, "urlopen", return_value=response) as transport:
            self.direct_claude_collect(payload, {"homes": [str(home)], "planGuard": False},
                                       state, 1000, probe_slots=("1",))
        self.assertEqual(1, transport.call_count)
        self.assertEqual("success", state["probeLedger"]["claude"]["1"]["direct_reason"])

    def _scheduling_state(self):
        state = self.d.default_state()
        homes = [str(Path(self.tempdir.name) / f".claude-{n}") for n in (1, 2)]
        state["claudeTelemetry"] = {
            "at": 960.0, "lastCollectionMode": "telemetry",
            "payload": {"activeAccountNumber": 2, "accounts": [
                {"number": 1}, {"number": 2},
            ]},
        }
        state["claudeLaneBindings"] = {
            homes[0]: {"credentialChangedAt": 990.0},
        }
        state["probeLedger"]["claude"]["1"] = {
            "source": "direct", "direct_reason": "success",
            "observed_at": 950.0, "last_usage_probe_at": 950.0,
            "windows": [{"name": "fiveHour", "used_percent": 1.0, "kind": "five_hour"}],
            "direct_until_wall": 1850.0,
        }
        return state, homes

    def test_credential_change_schedules_observation_before_old_interval(self):
        state, homes = self._scheduling_state()
        with patch.object(self.d, "_claude_home_access_token", return_value="fixture-token"), \
             patch.object(self.d, "direct_probe_budget", return_value=self.d.ProbeBudgetDecision(True, "due")) as gate:
            mode, slots = self.d.claude_collection_mode(
                {"claude": {"homes": homes}, "probing": {"directMinIntervalSeconds": 900}},
                state, 1000, clock=FakeSchedulerClock(1000, 1000),
            )
        self.assertEqual(("direct", ("2", "1")), (mode, slots))
        self.assertTrue(gate.call_args_list[0].kwargs["phase_ready"])

    def test_refreshed_stored_account_uses_digest_gate(self):
        state, homes = self._scheduling_state()
        digest = "a" * 64
        state["claudeStoreKeepalives"] = {digest: {"status": "refreshed", "at": 990}}
        state["probeLedger"]["claude"][digest] = dict(
            state["probeLedger"]["claude"]["1"]
        )
        runtime = {"claude": {"homes": homes}, "probing": {"directMinIntervalSeconds": 900}}
        stored = {"digest": digest, "email": "stored@example.test", "organizationUuid": "stored"}
        with patch.object(self.d, "_stored_claude_roster_account",
                          side_effect=lambda _config, _state, slot: stored if slot == "1" else None), \
             patch.object(self.d, "_claude_home_access_token", return_value="fixture-token"), \
             patch.object(self.d, "direct_probe_budget",
                          return_value=self.d.ProbeBudgetDecision(True, "due")):
            mode, slots = self.d.claude_collection_mode(
                runtime, state, 1000, clock=FakeSchedulerClock(1000, 1000),
            )
        self.assertEqual(("direct", ("2", "1")), (mode, slots))
        self.d.STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        self.d.STATE_PATH.write_text(json.dumps(state), encoding="utf-8")
        admitted = self.d.direct_probe_budget(
            state, self.d._provider_key("claude", digest), 1000, runtime,
            self.log, reserve=False, phase_ready=False,
            clock=FakeSchedulerClock(1000, 1000),
        )
        self.assertTrue(admitted.allowed, admitted.reason)

    def test_credential_change_gets_interval_admission_but_respects_429_backoff(self):
        state, homes = self._scheduling_state()
        runtime = {"claude": {"homes": homes}, "probing": {"directMinIntervalSeconds": 900}}
        self.d.STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        self.d.STATE_PATH.write_text(json.dumps(state), encoding="utf-8")
        key = self.d._provider_key("claude", "1")
        clock = FakeSchedulerClock(1000, 1000)
        due = self.d.direct_probe_budget(state, key, 1000, runtime, self.log,
                                         phase_ready=True, clock=clock, reserve=False)
        self.assertTrue(due.allowed, due.reason)
        state["probeLedger"]["claude"]["1"].update({
            "reason": "transport", "backoff_until_wall": 2000,
            "backoff_original_duration": 1000,
            "last_outcome_clock": {"wall": 960},
            "call_outcomes": {"identity": {"reason": "http-429", "clock": {"wall": 900}}},
        })
        self.d.STATE_PATH.write_text(json.dumps(state), encoding="utf-8")
        renewed = self.d.direct_probe_budget(state, key, 1000, runtime, self.log,
                                             phase_ready=True, clock=clock, reserve=False)
        self.assertTrue(renewed.allowed, renewed.reason)
        state["probeLedger"]["claude"]["1"].update({
            "reason": "http-429", "backoff_until_wall": 2000,
            "backoff_original_duration": 1000,
        })
        self.d.STATE_PATH.write_text(json.dumps(state), encoding="utf-8")
        denied = self.d.direct_probe_budget(state, key, 1000, runtime, self.log,
                                            phase_ready=True, clock=clock, reserve=False)
        self.assertFalse(denied.allowed)
        self.assertEqual("backoff", denied.reason)


class ClaudeWallHealthTests(unittest.TestCase):
    def test_current_lane_profile_wins_over_stale_legacy_profile(self):
        home = "/fixture/.claude-1"
        digest = "a" * 64
        state = {
            "updatedAt": 1000,
            "claudeLaneBindings": {home: {"digest": digest}},
            "claudeLaneAccounts": {digest: {"home": home, "slot": "1"}},
            "claudeVerifiedProfiles": {"1": {"digest": "b" * 64}},
            "claudeLaneVerifiedProfiles": {"1": {"digest": digest}},
            "providers": {"claude": {"walled": {home: {
                "accountDigest": digest, "wallKind": "weekly", "observedAt": 100,
                "resetAt": 2000,
            }}}},
            "probeLedger": {"claude": {"1": {
                "source": "direct", "direct_reason": "success", "reason": "success",
                "observed_at": 900, "direct_original_duration": 900,
                "call_outcomes": {"direct": {"reason": "success"}},
                "windows": [
                    {"name": "fiveHour", "used_percent": 0, "resets_at": 1500},
                    {"name": "sevenDay", "used_percent": 100, "resets_at": 2000},
                ],
            }}},
        }
        capacity = []
        assess(state, None, 1000, 1000, capacity=capacity)
        issue = next(x for x in capacity
                     if x["key"] == "claude-wall:" + home)
        self.assertEqual("claude-capacity-exhausted", issue["kind"])
        self.assertEqual(900, issue["observedAt"])

    def test_current_direct_limit_freshens_bound_wall_capacity_evidence(self):
        home = "/fixture/.claude-1"
        digest = "a" * 64
        state = {
            "updatedAt": 1000,
            "claudeLaneBindings": {home: {"digest": digest}},
            "claudeLaneAccounts": {digest: {"home": home, "slot": "1"}},
            "claudeVerifiedProfiles": {"1": {"digest": digest}},
            "providers": {"claude": {"walled": {home: {
                "accountDigest": digest, "accountId": "1",
                "wallKind": "weekly", "observedAt": 100, "resetAt": 2000,
            }}}},
            "probeLedger": {"claude": {"1": {
                "source": "direct", "direct_reason": "success", "reason": "success",
                "observed_at": 900, "last_usage_probe_at": 900,
                "direct_original_duration": 900,
                "call_outcomes": {"direct": {"reason": "success"}},
                "windows": [
                    {"name": "fiveHour", "used_percent": 0.0, "resets_at": 1500},
                    {"name": "sevenDay", "used_percent": 100.0,
                     "resets_at": 2000},
                ],
            }}},
        }
        capacity = []
        assess(state, None, 1000, 1000, capacity=capacity)
        issue = next(x for x in capacity
                     if x["key"] == "claude-wall:" + home)
        self.assertEqual("claude-capacity-exhausted", issue["kind"])
        self.assertEqual(900, issue["observedAt"])
        state["claudeLaneVerifiedProfiles"] = state.pop("claudeVerifiedProfiles")
        capacity = []
        assess(state, None, 1000, 1000, capacity=capacity)
        issue = next(x for x in capacity
                     if x["key"] == "claude-wall:" + home)
        self.assertEqual("claude-capacity-exhausted", issue["kind"])
        state["claudeVerifiedProfiles"] = state.pop("claudeLaneVerifiedProfiles")
        state["claudeVerifiedProfiles"]["1"]["digest"] = "b" * 64
        issue = next(x for x in assess(state, None, 1000, 1000)
                     if x["key"] == "claude-wall:" + home)
        self.assertEqual("claude-capacity-evidence-stale", issue["kind"])
        state["claudeVerifiedProfiles"]["1"]["digest"] = digest
        state["probeLedger"]["claude"]["1"]["reason"] = "success"
        state["providers"]["claude"]["walled"][home]["wallKind"] = "usage-limit-dialog"
        issue = next(x for x in assess(state, None, 1000, 1000)
                     if x["key"] == "claude-wall:" + home)
        self.assertEqual("claude-capacity-evidence-stale", issue["kind"])
        state["probeLedger"]["claude"]["1"]["reason"] = "http-429"
        issue = next(x for x in assess(state, None, 1000, 1000)
                     if x["key"] == "claude-wall:" + home)
        self.assertEqual("claude-capacity-evidence-stale", issue["kind"])
