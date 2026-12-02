"""Offline regressions for weekly-only Claude usage and due Codex probes."""

import importlib.util
import contextlib
import io
import json
import os
from pathlib import Path
from unittest.mock import patch

from tests.test_subswitchd_unit import FakeSchedulerClock, Response, SubswitchdTestCase


FIXTURE = Path(__file__).parent / "fixtures" / "claude-usage-synthetic-weekly-20261105.json"


class UsageRecoveryTests(SubswitchdTestCase):
    def test_walled_claude_successful_reads_refresh_observation_over_two_hours(self):
        home = Path(self.tempdir.name) / "walled"
        home.mkdir()
        credential = home / ".credentials.json"
        credential.write_text(json.dumps({"claudeAiOauth": {"accessToken": "live"}}))
        credential.chmod(0o600)
        reset_at = 1794208800.0
        payload = json.loads(FIXTURE.read_text())["responses"][".claude-5.parked-20260906"]
        config = {"claude": {"homes": [str(home)], "planGuard": False},
                  "watcher": {"coordLog": str(self.config_root / "coord.log")},
                  "probing": {"directMinIntervalSeconds": 900}}
        state = self.d.default_state()
        wall = {"accountId": "1", "reason": "provider-wall", "resetAt": reset_at,
                "observedAt": 1793847500.0, "wallKind": "usage"}
        state["providers"]["claude"]["exhausted"]["1"] = dict(wall, home=str(home))
        state["providers"]["claude"]["walled"][str(home)] = dict(wall)
        roster = {"activeAccountNumber": 1, "accounts": [{
            "number": 1, "email": "one@example.test", "organizationUuid": "org-one",
            "usageStatus": "unavailable",
        }]}
        self.config_root.mkdir(parents=True, exist_ok=True)
        self.d.CONFIG_PATH.write_text(json.dumps(config))
        readings = []
        with patch.object(self.d, "_claude_token_email", side_effect=self.verified_claude_owner), \
                patch.object(self.d.urllib.request, "urlopen", return_value=Response(payload)):
            for elapsed in range(0, 2 * 3600 + 1, 900):
                # A long tick may reach the provider well after its start time.
                tick_at = 1793850000.0 + elapsed
                read_at = tick_at + 2700.0
                state["claudeTelemetry"] = {"at": tick_at, "payload": roster}
                clock = FakeSchedulerClock(read_at, read_at)
                snapshot = self.d.collect_claude(
                    config["claude"], tick_at, self.log, state, telemetry=False,
                    runtime_config=config, probe_slots=("1",), clock=clock,
                )
                state["snapshots"]["claude"] = self.d.snapshot_json(snapshot)
                self.d.scan_usage_visibility(config, state, read_at + 60, self.log)
                entry = state["probeLedger"]["claude"]["1"]
                readings.append((entry["observed_at"], entry["last_usage_probe_at"],
                                 entry["windows"][0]["used_percent"]))
                self.assertIn(str(home), state["providers"]["claude"]["walled"])
                self.assertIn("1", state["providers"]["claude"]["exhausted"])
                freshness = self.d.usage_freshness(config, state, read_at + 60)["claude"][str(home)]
                self.assertLess(freshness["ageSeconds"], 1200.0)
                self.assertEqual(reset_at, freshness["walledUntil"])
                self.assertFalse((self.config_root / "coord.log").exists())
        self.assertEqual(9, len(readings))
        self.assertTrue(all(observed == probed and pct == 100.0
                            for observed, probed, pct in readings))
        self.d.STATE_PATH.write_text(json.dumps(state))
        with contextlib.redirect_stdout(output := io.StringIO()), patch.object(
            self.d.time, "time", return_value=read_at + 60,
        ):
            self.assertEqual(0, self.d.main(["--status"]))
        row = json.loads(output.getvalue())["usageFreshness"]["claude"][str(home)]
        self.assertEqual(100.0, row["windows"]["sevenDay"])
        self.assertEqual(reset_at, row["walledUntil"])
        self.assertFalse(row["eligible"])

        with patch.object(self.d, "_request_claude_keepalive_refresh"):
            self.d._reconcile_claude_wall_latches(snapshot, state, reset_at, self.log)
        self.assertNotIn(str(home), state["providers"]["claude"]["walled"])
        self.assertNotIn("1", state["providers"]["claude"]["exhausted"])
        payload["seven_day"]["utilization"] = 25.0
        payload["limits"][0].update(percent=25.0, severity="normal")
        payload["seven_day"]["resets_at"] = "2026-11-13T10:00:00Z"
        payload["limits"][0]["resets_at"] = "2026-11-13T10:00:00Z"
        post_reset = reset_at + 900
        state["claudeTelemetry"] = {"at": post_reset, "payload": roster}
        with patch.object(self.d, "_claude_token_email", side_effect=self.verified_claude_owner), \
                patch.object(self.d.urllib.request, "urlopen", return_value=Response(payload)):
            recovered = self.d.collect_claude(
                config["claude"], post_reset, self.log, state, telemetry=False,
                runtime_config=config, probe_slots=("1",),
                clock=FakeSchedulerClock(post_reset, post_reset),
            )
        self.assertEqual(25.0, recovered.accounts[0].windows[0].used_percent)
        self.assertIsNone(self.d.usage_freshness(config, state, post_reset)["claude"][str(home)]["walledUntil"])

    def test_walled_claude_failed_reads_alert_once(self):
        home = Path(self.tempdir.name) / "walled-failing"
        home.mkdir()
        credential = home / ".credentials.json"
        credential.write_text(json.dumps({"claudeAiOauth": {"accessToken": "live"}}))
        credential.chmod(0o600)
        config = {"claude": {"homes": [str(home)], "planGuard": False},
                  "watcher": {"coordLog": str(self.config_root / "coord.log")},
                  "probing": {"directMinIntervalSeconds": 900}}
        state = self.d.default_state()
        state["providers"]["claude"]["walled"][str(home)] = {
            "accountId": "1", "reason": "provider-wall", "resetAt": 1793959200.0,
            "observedAt": 1793847500.0, "wallKind": "usage",
        }
        roster = {"activeAccountNumber": 1, "accounts": [{
            "number": 1, "email": "one@example.test", "organizationUuid": "org-one",
            "usageStatus": "unavailable",
        }]}
        self.config_root.mkdir(parents=True, exist_ok=True)
        with patch.object(self.d, "_claude_token_email", side_effect=self.verified_claude_owner), \
                patch.object(self.d.urllib.request, "urlopen", side_effect=OSError("offline")):
            for elapsed in range(0, 2 * 3600 + 1, 900):
                now = 1793850000.0 + elapsed
                state["claudeTelemetry"] = {"at": now, "payload": roster}
                self.d.collect_claude(
                    config["claude"], now, self.log, state, telemetry=False,
                    runtime_config=config, probe_slots=("1",),
                    clock=FakeSchedulerClock(now, now),
                )
                self.d.scan_usage_visibility(config, state, now, self.log)
        self.assertEqual(1, (self.config_root / "coord.log").read_text().count(
            "usage stale provider=claude"))

    def test_stale_episode_survives_tick_rebase_and_restart(self):
        home = Path(self.tempdir.name) / "empty-home"
        home.mkdir()
        config = {"claude": {"homes": [str(home)]},
                  "watcher": {"coordLog": str(self.config_root / "coord.log")}}
        self.config_root.mkdir(parents=True, exist_ok=True)
        (self.config_root / "coord.log").write_text("")
        state = self.d.default_state()
        self.d.atomic_write(self.d.STATE_PATH, json.dumps(state))
        for now in (1000.0, 1060.0, 1120.0):
            self.d.scan_usage_visibility(config, state, now, self.log)
            self.d._persist_claude_lane_state(state)
            state = self.d.default_state()
            self.assertFalse(self.d._reload_tick_state(state))
            if now == 1060.0:
                self.assertEqual(1, (self.config_root / "coord.log").read_text().count(
                    "usage stale provider=claude"))
        self.assertEqual(1, (self.config_root / "coord.log").read_text().count(
            "usage stale provider=claude"))
        self.assertTrue(state["usageVisibility"]["homes"]["claude"][str(home)]["coordSent"])

    def test_empty_home_alerts_once_per_credential_state_over_six_hours(self):
        home = Path(self.tempdir.name) / "empty-home"
        home.mkdir()
        credential = home / ".credentials.json"
        config = {"claude": {"homes": [str(home)]},
                  "watcher": {"coordLog": str(self.config_root / "coord.log")}}
        self.config_root.mkdir(parents=True, exist_ok=True)
        (self.config_root / "coord.log").write_text("")
        state = self.d.default_state()
        self.d.atomic_write(self.d.STATE_PATH, json.dumps(state))
        for now in range(1000, 1000 + 6 * 3600, 60):
            self.d.scan_usage_visibility(config, state, float(now), self.log)
            self.d._persist_claude_lane_state(state)
            state = self.d.default_state()
            self.assertFalse(self.d._reload_tick_state(state))
        coord = self.config_root / "coord.log"
        self.assertEqual(1, coord.read_text().count("usage stale provider=claude"))
        credential.write_text('{"claudeAiOauth": {}}')
        credential.chmod(0o600)
        for now in (1000 + 6 * 3600, 1000 + 6 * 3600 + 60):
            self.d.scan_usage_visibility(config, state, float(now), self.log)
            self.d._persist_claude_lane_state(state)
            state = self.d.default_state()
            self.assertFalse(self.d._reload_tick_state(state))
        self.assertEqual(2, coord.read_text().count("usage stale provider=claude"))

    def test_blind_reminder_survives_tick_rebase(self):
        home = Path(self.tempdir.name) / "empty-home"
        home.mkdir()
        config = {"claude": {"homes": [str(home)]},
                  "watcher": {"coordLog": str(self.config_root / "coord.log")}}
        self.config_root.mkdir(parents=True, exist_ok=True)
        (self.config_root / "coord.log").write_text("")
        state = self.d.default_state()
        self.d.atomic_write(self.d.STATE_PATH, json.dumps(state))
        for now in (1000.0, 1060.0, 1000.0 + 86400, 1000.0 + 86460):
            self.d.scan_usage_visibility(config, state, now, self.log)
            self.d._persist_claude_lane_state(state)
            state = self.d.default_state()
            self.assertFalse(self.d._reload_tick_state(state))
        self.assertEqual(1, (self.config_root / "coord.log").read_text().count(
            "usage blind provider=claude"))

    def test_subscription_shadow_clock_survives_tick_rebase(self):
        state = self.d.default_state()
        self.config_root.mkdir(parents=True, exist_ok=True)
        self.d.atomic_write(self.d.STATE_PATH, json.dumps(state))
        state["claudeSubscriptionUnusable"]["1"] = {
            "home": "/fixture/home", "firstShadowAt": 1000.0,
            "accountDigest": "a" * 64,
        }
        state.setdefault("claudeVerifiedProfiles", {})["1"] = {
            "digest": "a" * 64, "accessTokenDigest": "token"}
        state["claudePanes"]["%1"] = {"resumeDeferredReason": "target-no-longer-ready",
                                         "resumeDeferredSessionId": "session"}
        state["planVerdicts"]["claude|1|token|seed"] = {"verdict": "free", "at": 1000.0}
        state["claudeFleetUnusable"]["ownerAttemptedAt"] = 1000.0
        state["claudeFleetUnusable"]["ownerAttemptOutcome"] = "unknown"
        state["codexUnusable"]["ownerNotifiedAt"] = 1000.0
        state["probeLedger"]["claude"]["1"] = {
            "observed_at": 1000.0, "source": "direct", "direct_reason": "success"}
        state["probeCounters"]["scheduler_denials"]["codex"]["phase"] = 2
        state["operationalCounters"]["claude_usage_incomplete"] = 4
        self.d._persist_claude_lane_state(state)
        reloaded = self.d.default_state()
        self.assertFalse(self.d._reload_tick_state(reloaded))
        self.assertEqual(1000.0, reloaded["claudeSubscriptionUnusable"]["1"]["firstShadowAt"])
        self.assertEqual("target-no-longer-ready", reloaded["claudePanes"]["%1"]["resumeDeferredReason"])
        self.assertEqual("free", reloaded["planVerdicts"]["claude|1|token|seed"]["verdict"])
        self.assertEqual("unknown", reloaded["claudeFleetUnusable"]["ownerAttemptOutcome"])
        self.assertEqual(1000.0, reloaded["codexUnusable"]["ownerNotifiedAt"])
        self.assertEqual(1000.0, reloaded["probeLedger"]["claude"]["1"]["observed_at"])
        self.assertEqual(2, reloaded["probeCounters"]["scheduler_denials"]["codex"]["phase"])
        self.assertEqual(4, reloaded["operationalCounters"]["claude_usage_incomplete"])
        hit = {"accountId": "1", "subscriptionUnusable": True,
               "home": "/fixture/home", "pane": "%1", "session": "session",
               "fingerprint": "banner"}
        with patch.object(self.d, "_claude_home_access_token_digest", return_value="token"):
            self.assertFalse(self.d._subscription_unusable_move_allowed(
                hit, reloaded, 1000.0 + 86400 - 1, self.log))
            self.assertTrue(self.d._subscription_unusable_move_allowed(
                hit, reloaded, 1000.0 + 86400, self.log))
        # A new daemon process loads the same durable state rather than the
        # current tick's Python object.
        restarted = self.d.merge_state(self.d.load_json(self.d.STATE_PATH, {}))
        self.assertEqual(1000.0, restarted["claudeSubscriptionUnusable"]["1"]["firstShadowAt"])

    def test_real_claude_weekly_only_responses_are_complete_in_both_parsers(self):
        spec = importlib.util.spec_from_file_location(
            "claude_pointer_usage_test", Path(__file__).parents[1] / "bin" / "claude_pointer.py"
        )
        pointer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(pointer)
        responses = json.loads(FIXTURE.read_text())["responses"]
        expected = {
            ".claude": 24.0,
            ".claude-12": 47.0,
            ".claude-13": 63.0,
            ".claude-5.parked-20260906": 100.0,
        }
        for home, payload in responses.items():
            with self.subTest(home=home), patch.object(
                self.d, "provider_call",
                return_value=self.d.ProviderCallResult(True, "due", json.dumps(payload).encode()),
            ):
                windows = self.d._claude_direct_windows("test-token")
                roster = pointer._usage_from_response(payload)
                self.assertEqual(["sevenDay", "scoped:Fable"], [window.name for window in windows])
                self.assertEqual(expected[home], windows[0].used_percent)
                self.assertIsNotNone(windows[0].resets_at)
                self.assertEqual(expected[home], roster["sevenDay"]["pct"])
                self.assertNotIn("fiveHour", roster)
                self.assertEqual(0.0, windows[1].used_percent)
                self.assertIsNotNone(windows[1].resets_at)
                self.assertEqual([{"name": "Fable", "pct": 0.0,
                                   "resetsAt": payload["limits"][1]["resets_at"]}], roster["scoped"])

    def test_unknown_limit_shapes_make_both_usage_parsers_incomplete(self):
        spec = importlib.util.spec_from_file_location(
            "claude_pointer_usage_test", Path(__file__).parents[1] / "bin" / "claude_pointer.py"
        )
        pointer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(pointer)
        original = json.loads(FIXTURE.read_text())["responses"][".claude"]
        for extra in ({"kind": "new_limit", "severity": "critical"},
                      {"kind": "new_limit", "group": "session", "percent": 10,
                       "resets_at": "2026-11-06T10:00:00Z"}):
            with self.subTest(extra=extra):
                payload = json.loads(json.dumps(original))
                payload["limits"].append(extra)
                with patch.object(self.d, "provider_call", return_value=self.d.ProviderCallResult(
                    True, "due", json.dumps(payload).encode(),
                )):
                    self.assertEqual((), self.d._claude_direct_windows("test-token"))
                self.assertIsNone(pointer._usage_from_response(payload))

    def test_never_successful_home_emits_one_stale_line_after_two_ticks(self):
        home = Path(self.tempdir.name) / "never"
        home.mkdir()
        coord = self.config_root / "coord.log"
        self.config_root.mkdir(parents=True, exist_ok=True)
        config = {"claude": {"homes": [str(home)]}, "watcher": {"coordLog": str(coord)}}
        state = self.d.default_state()
        for elapsed in range(0, 4000, 60):
            self.d.scan_usage_visibility(config, state, 1000.0 + elapsed, self.log)
        episode = state["usageVisibility"]["homes"]["claude"][str(home)]
        self.assertEqual(1000.0, episode["firstMissingAt"])
        self.assertEqual(1, coord.read_text().count("usage stale provider=claude"))

    def test_weekly_only_fable_landing_and_low_reserve_recovery(self):
        now = 1793830000.0
        payload = json.loads(FIXTURE.read_text())["responses"][".claude"]
        with patch.object(self.d, "provider_call", return_value=self.d.ProviderCallResult(
            True, "due", json.dumps(payload).encode(),
        )):
            windows = self.d._claude_direct_windows("test-token")
        account = self.d.AccountSnapshot("4", windows, now - 5,
                                         probe_succeeded_at=now - 5,
                                         credential_usable=True, five_hour_not_applicable=True)
        snapshot = self.d.ProviderSnapshot("claude", "4", (account,))
        state = self.d.default_state()
        state["snapshots"]["claude"] = self.d.snapshot_json(snapshot)
        allowed, reason, headroom = self.d._claude_landing_fable_headroom(
            snapshot, state, {}, "4", now)
        self.assertEqual((True, "ok", 100.0), (allowed, reason, headroom))
        without_scoped = self.d.dataclasses.replace(account, windows=(windows[0],))
        uncapped = self.d.ProviderSnapshot("claude", "4", (without_scoped,))
        state["snapshots"]["claude"] = self.d.snapshot_json(uncapped)
        self.assertEqual((True, "ok", 100.0),
                         self.d._claude_landing_fable_headroom(uncapped, state, {}, "4", now))
        low_reserve = self.d.dataclasses.replace(account, windows=(
            self.d.Window("sevenDay", 90.0, self.d.WindowKind.WEEKLY, now + 86400),
            self.d.Window("scoped:Fable", 90.0, self.d.WindowKind.WEEKLY, now + 86400)))
        evaluation = self.d._claude_fable_recovery_evaluation(
            low_reserve, self.d._claude_fable_recovery_policy({}), now)
        self.assertTrue(evaluation.healthy, evaluation.unknown_reason)

    def test_claude_present_five_hour_and_active_scoped_still_apply(self):
        spec = importlib.util.spec_from_file_location(
            "claude_pointer_usage_test", Path(__file__).parents[1] / "bin" / "claude_pointer.py"
        )
        pointer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(pointer)
        payload = json.loads(FIXTURE.read_text())["responses"][".claude"]
        payload["five_hour"] = {"utilization": 100, "resets_at": "2026-11-05T05:00:00Z"}
        payload["limits"][1].update(is_active=True, percent=100, severity="critical")
        with patch.object(
            self.d, "provider_call",
            return_value=self.d.ProviderCallResult(True, "due", json.dumps(payload).encode()),
        ):
            windows = self.d._claude_direct_windows("test-token")
        self.assertEqual(["fiveHour", "sevenDay", "scoped:Fable"], [w.name for w in windows])
        self.assertEqual(100.0, windows[0].used_percent)
        self.assertEqual(100.0, windows[2].used_percent)
        self.assertEqual(100.0, pointer._usage_from_response(payload)["scoped"][0]["pct"])
        payload["five_hour"] = {"utilization": 10, "resets_at": "2026-11-05T05:00:00Z"}
        with patch.object(
            self.d, "provider_call",
            return_value=self.d.ProviderCallResult(True, "due", json.dumps(payload).encode()),
        ):
            scoped_windows = self.d._claude_direct_windows("test-token")
        scoped_account = self.d.evaluate_account(
            self.d.AccountSnapshot("1", scoped_windows, observed_at=1793820000.0),
            self.d.PolicyConfig(), 1793820001.0,
        )
        self.assertTrue(scoped_account.known)
        self.assertFalse(scoped_account.universal_blocked)
        self.assertFalse(scoped_account.fully_blocked)
        self.assertEqual(100.0, scoped_account.fable_percent)
        payload["five_hour"] = {"utilization": None}
        with patch.object(
            self.d, "provider_call",
            return_value=self.d.ProviderCallResult(True, "due", json.dumps(payload).encode()),
        ):
            self.assertEqual((), self.d._claude_direct_windows("test-token"))
        self.assertIsNone(pointer._usage_from_response(payload))
        payload["five_hour"] = "malformed"
        with patch.object(
            self.d, "provider_call",
            return_value=self.d.ProviderCallResult(True, "due", json.dumps(payload).encode()),
        ):
            self.assertEqual((), self.d._claude_direct_windows("test-token"))
        self.assertIsNone(pointer._usage_from_response(payload))
        payload["five_hour"] = {"utilization": 10, "resets_at": "2026-11-05T05:00:00Z"}
        payload["limits"][0].update(percent=20, severity="critical")
        with patch.object(
            self.d, "provider_call",
            return_value=self.d.ProviderCallResult(True, "due", json.dumps(payload).encode()),
        ):
            critical = self.d._claude_direct_windows("test-token")
        self.assertEqual(100.0, next(w.used_percent for w in critical if w.name == "sevenDay"))
        self.assertEqual(100.0, pointer._usage_from_response(payload)["sevenDay"]["pct"])
        payload["limits"][0].pop("percent")
        with patch.object(
            self.d, "provider_call",
            return_value=self.d.ProviderCallResult(True, "due", json.dumps(payload).encode()),
        ):
            critical = self.d._claude_direct_windows("test-token")
        self.assertEqual(100.0, next(w.used_percent for w in critical if w.name == "sevenDay"))
        self.assertEqual(100.0, pointer._usage_from_response(payload)["sevenDay"]["pct"])
        payload["limits"][0]["resets_at"] = None
        payload["seven_day"]["resets_at"] = None
        self.assertIsNone(pointer._usage_from_response(payload))
        payload["limits"][0]["resets_at"] = "2026-11-11T12:59:59Z"
        payload["seven_day"]["resets_at"] = "2026-11-11T12:59:59Z"
        payload.pop("seven_day")
        payload["limits"] = [row for row in payload["limits"] if row["kind"] != "weekly_all"]
        with patch.object(
            self.d, "provider_call",
            return_value=self.d.ProviderCallResult(True, "due", json.dumps(payload).encode()),
        ):
            self.assertEqual((), self.d._claude_direct_windows("test-token"))
        self.assertIsNone(pointer._usage_from_response(payload))

    def test_two_due_unlatched_codex_homes_probe_outside_phase_but_backoff_holds(self):
        now = 20_041.5  # one and a half seconds after the server's minute phase
        homes = [self.codex_home("due-%s" % i, "due-%s" % i).resolve() for i in (1, 2, 3)]
        state = self.d.default_state()
        for home in homes:
            state["probeLedger"]["codex"][str(home)] = {
                "source": "direct", "direct_reason": "success", "reason": "success",
                "observed_at": now - 901,
                "windows": [self.d.dataclasses.asdict(self.d.Window(
                    "weekly", 60.0, self.d.WindowKind.WEEKLY,
                ))],
            }
        blocked = state["probeLedger"]["codex"][str(homes[2])]
        blocked.update(reason="http-429", backoff_until_wall=now + 120,
                       backoff_epoch="legacy")
        self.config_root.mkdir(parents=True, exist_ok=True)
        self.d.STATE_PATH.write_text(json.dumps(state))
        config = {"codex": {"homes": [str(h) for h in homes], "planGuard": False},
                  "probing": {"directMinIntervalSeconds": 900}}
        clock = FakeSchedulerClock(now, 1000.0)
        with patch.object(self.d.urllib.request, "urlopen", return_value=self._codex_usage_response(9.0)) as usage:
            first = self.d.collect_codex(config["codex"], state, now, self.log,
                                         runtime_config=config, phase_ready=False, clock=clock)
            clock.advance(60)
            self.d.collect_codex(config["codex"], state, clock.wall, self.log,
                                 runtime_config=config, phase_ready=False, clock=clock)
        self.assertEqual(2, usage.call_count)
        self.assertEqual(9.0, first.accounts[0].windows[0].used_percent)
        self.assertEqual(9.0, first.accounts[1].windows[0].used_percent)
        self.assertEqual(now, state["probeLedger"]["codex"][str(homes[0])]["observed_at"])
        self.assertEqual(now, state["probeLedger"]["codex"][str(homes[1])]["observed_at"])
        self.assertEqual(now - 901, state["probeLedger"]["codex"][str(homes[2])]["observed_at"])

    def test_due_claude_homes_also_escape_phase_without_bypassing_backoff(self):
        now = 20_041.5
        homes = [Path(self.tempdir.name) / ("claude-due-%d" % index) for index in (1, 2)]
        for index, home in enumerate(homes, 1):
            home.mkdir()
            credential = home / ".credentials.json"
            credential.write_text(json.dumps({"claudeAiOauth": {
                "accessToken": "fixture-token-%d" % index,
            }}))
            credential.chmod(0o600)
        config = {"claude": {"homes": [str(home) for home in homes]},
                  "probing": {"directMinIntervalSeconds": 900}, "pollSeconds": 60}
        state = self.d.default_state()
        state["claudeTelemetry"] = {
            "at": now - 60, "lastCollectionMode": "telemetry",
            "payload": {"activeAccountNumber": 1, "accounts": [
                {"number": index, "email": "account%d@example.test" % index,
                 "organizationUuid": "org-%d" % index, "usageStatus": "ok"}
                for index in (1, 2)
            ]},
        }
        for index in (1, 2):
            state["probeLedger"]["claude"][str(index)] = {
                "source": "direct", "direct_reason": "success", "reason": "success",
                "observed_at": now - 901,
                "windows": [self.d.dataclasses.asdict(self.d.Window(
                    "sevenDay", 20.0, self.d.WindowKind.WEEKLY, now + 86400,
                ))],
            }
        state["probeLedger"]["claude"]["2"].update(
            reason="http-429", backoff_until_wall=now + 120, backoff_epoch="legacy",
        )
        self.config_root.mkdir(parents=True, exist_ok=True)
        self.d.STATE_PATH.write_text(json.dumps(state))
        mode, slots = self.d.claude_collection_mode(
            config, state, now, clock=FakeSchedulerClock(now, 1000.0),
        )
        self.assertEqual("direct", mode)
        self.assertEqual(("1",), slots)

    def test_freshness_denial_counters_and_coord_episodes(self):
        home = Path(self.tempdir.name) / "claude-visible"
        codex = self.codex_home("codex-visible", "visible").resolve()
        home.mkdir()
        config = {"claude": {"homes": [str(home)]}, "codex": {"homes": [str(codex)]}}
        state = self.d.default_state()
        for provider, slot in (("claude", "1"), ("codex", str(codex))):
            state["probeLedger"][provider][slot] = {
                "source": "direct", "direct_reason": "success", "observed_at": 1000.0,
                "windows": [self.d.dataclasses.asdict(self.d.Window(
                    "sevenDay", 20.0, self.d.WindowKind.WEEKLY, 100000.0,
                ))],
            }
            state["snapshots"][provider] = self.d.snapshot_json(self.d.ProviderSnapshot(
                provider, slot, (self.d.AccountSnapshot(
                    slot, (self.d.Window("sevenDay", 20.0, self.d.WindowKind.WEEKLY,
                                         100000.0),), 1000.0,
                    probe_succeeded_at=1000.0, probe_allowed=True,
                    credential_usable=True, five_hour_not_applicable=provider == "claude",
                ),),
            ))
        self.config_root.mkdir(parents=True, exist_ok=True)
        self.d.CONFIG_PATH.write_text(json.dumps(config))
        self.d.STATE_PATH.write_text(json.dumps(state))
        denied = self.d.direct_probe_budget(
            state, self.d._provider_key("codex", str(codex)), 1901.0,
            config, self.log, phase_ready=False,
            clock=FakeSchedulerClock(1901.0, 100.0),
        )
        self.assertEqual("phase", denied.reason)
        self.assertEqual(1, state["probeCounters"]["scheduler_denials"]["codex"]["phase"])
        state["probeLedger"]["claude"]["1"]["last_denial"] = "interval"
        self.d.STATE_PATH.write_text(json.dumps(state))
        output = io.StringIO()
        with contextlib.redirect_stdout(output), patch.object(self.d.time, "time", return_value=2080.0):
            self.assertEqual(0, self.d.main(["--status"]))
        shown = json.loads(output.getvalue())
        self.assertEqual(1080.0, shown["usageFreshness"]["claude"][str(home)]["ageSeconds"])
        self.assertEqual(1080.0, shown["usageFreshness"]["codex"][str(codex)]["ageSeconds"])
        self.assertEqual("phase", shown["usageFreshness"]["codex"][str(codex)]["lastDenial"])
        self.assertEqual("interval", shown["usageFreshness"]["claude"][str(home)]["lastDenial"])
        self.assertTrue(shown["usageFreshness"]["claude"][str(home)]["eligible"])
        self.assertTrue(shown["usageFreshness"]["codex"][str(codex)]["eligible"])
        self.d.scan_usage_visibility(config, state, 2080.0, self.log)
        self.assertTrue(self.d.direct_probe_budget(
            state, self.d._provider_key("codex", str(codex)), 2080.0,
            config, self.log, phase_ready=True,
            clock=FakeSchedulerClock(2080.0, 200.0),
        ).allowed)
        for provider, slot in (("claude", "1"), ("codex", str(codex))):
            self.d.record_direct_probe(
                state, self.d._provider_key(provider, slot), 2080.0, config,
                "success", self.d._ledger_windows(state["probeLedger"][provider][slot]),
                probe_allowed=True, clock=FakeSchedulerClock(2080.0, 200.0),
            )
        self.d.scan_usage_visibility(config, state, 2140.0, self.log)
        self.assertFalse((self.config_root / "coord.log").exists())
        self.assertFalse(state["usageVisibility"]["blind"])
        refreshed = self.d.usage_freshness(config, state, 2140.0)
        self.assertEqual(60.0, refreshed["claude"][str(home)]["ageSeconds"])
        self.assertEqual(60.0, refreshed["codex"][str(codex)]["ageSeconds"])
        with contextlib.redirect_stdout(output := io.StringIO()), patch.object(
            self.d.time, "time", return_value=2140.0,
        ):
            self.assertEqual(0, self.d.main(["--status"]))
        after_read = json.loads(output.getvalue())["usageFreshness"]
        self.assertTrue(after_read["claude"][str(home)]["eligible"])
        self.assertTrue(after_read["codex"][str(codex)]["eligible"])
        with contextlib.redirect_stdout(output := io.StringIO()), patch.object(
            self.d.time, "time", return_value=1010.0,
        ):
            self.assertEqual(0, self.d.main(["--status"]))
        fresh_status = json.loads(output.getvalue())
        self.assertTrue(fresh_status["usageFreshness"]["claude"][str(home)]["eligible"])
        self.assertTrue(fresh_status["usageFreshness"]["codex"][str(codex)]["eligible"])
        self.d.record_direct_probe(state, self.d._provider_key("claude", "1"),
                                   3000.0, config, "incomplete-response",
                                   clock=FakeSchedulerClock(3000.0, 100.0))
        self.assertEqual(1, state["operationalCounters"]["claude_usage_incomplete"])
        self.assertEqual(1, json.loads(self.d.STATE_PATH.read_text())
                         ["operationalCounters"]["claude_usage_incomplete"])
        self.d.scan_usage_visibility(config, state, 3281.0, self.log)
        self.d.scan_usage_visibility(config, state, 3341.0, self.log)
        coord = (self.config_root / "coord.log").read_text()
        self.assertEqual(1, coord.count("usage stale provider=claude"))
        self.assertEqual(1, coord.count("usage stale provider=codex"))
        self.assertIn("lastDenial=phase", coord)
        self.d.scan_usage_visibility(config, state, 3281.0 + 86400, self.log)
        self.d.scan_usage_visibility(config, state, 3281.0 + 86400 + 60, self.log)
        coord = (self.config_root / "coord.log").read_text()
        self.assertEqual(1, coord.count("usage blind provider=claude"))
        self.assertEqual(1, coord.count("usage blind provider=codex"))
        self.assertEqual("open", state["incidents"][self.d.incident_id(
            "claude", "fleet", "usage-blind")]["status"])
        self.d.scan_usage_visibility(config, state, 3281.0 + 2 * 86400, self.log)
        self.assertEqual(2, (self.config_root / "coord.log").read_text().count(
            "usage blind provider=claude"))

    def test_real_weekly_wall_has_independent_resume_target_and_five_hour_still_blocks(self):
        responses = json.loads(FIXTURE.read_text())["responses"]
        names = [".claude-5.parked-20260906", ".claude", ".claude-12", ".claude-13"]
        now = 1793830000.0  # 2026-11-04; every fixture reset is still ahead
        uuid = "123e4567-e89b-12d3-a456-426614174000"
        homes = []
        for index, name in enumerate(names, 1):
            home = Path(self.tempdir.name) / ("target-%d" % index)
            home.mkdir()
            (home / ".claude.json").write_text('{"hasCompletedOnboarding":true}')
            history = home / "projects" / "fixture" / (uuid + ".jsonl")
            history.parent.mkdir(parents=True)
            history.write_text('{"type":"summary"}\n')
            homes.append(str(home))
        config = {"homes": homes}
        hit = {"home": homes[0], "accountId": "1", "accountDigest": "1" * 64,
               "sessionId": uuid, "wallKind": "usage", "sourceModel": "claude-opus-5-5"}
        for shape in ("weekly", "mixed", "five-hour"):
            with self.subTest(shape=shape):
                accounts = []
                for index, name in enumerate(names, 1):
                    payload = json.loads(json.dumps(responses[name]))
                    if shape == "five-hour" or (shape == "mixed" and index == 3):
                        payload["five_hour"] = {
                            "utilization": 100.0 if index == 1 else 10.0,
                            "resets_at": "2026-11-05T05:00:00Z",
                        }
                    with patch.object(self.d, "provider_call", return_value=self.d.ProviderCallResult(
                        True, "due", json.dumps(payload).encode(),
                    )):
                        windows = self.d._claude_direct_windows("test-token")
                    accounts.append(self.d.AccountSnapshot(
                        str(index), windows, now - 5, probe_succeeded_at=now - 5,
                        valid_observation=True, credential_usable=True,
                        five_hour_not_applicable=not any(
                            w.kind == self.d.WindowKind.FIVE_HOUR for w in windows),
                    ))
                snapshot = self.d.ProviderSnapshot("claude", "1", tuple(accounts))
                state = self.d.default_state()
                state["snapshots"]["claude"] = self.d.snapshot_json(snapshot)
                state["claudeLaneBindings"] = {
                    home: {"digest": str(index) * 64, "accessTokenDigest": "a" * 64,
                           "credentialChangedAt": now - 60}
                    for index, home in enumerate(homes, 1)
                }
                state["claudeLaneVerifiedProfiles"] = {
                    str(index): {"digest": str(index) * 64, "accessTokenDigest": "a" * 64}
                    for index in range(1, 5)
                }
                result = self.d.evaluate(snapshot, self.d.PolicyState(),
                                         self.d.policy_config(config, None, "claude"), now)
                self.assertTrue(result.accounts[1].healthy)
                target = self.d._independent_claude_resume_target(
                    result, config, hit, snapshot, state, now, allow_post_exit_transfer=True,
                )
                self.assertIsNotNone(target)
                self.assertEqual("2", target.account_id)
                if shape == "weekly":
                    later = self.d.dataclasses.replace(
                        accounts[1], observed_at=now + 4,
                        probe_succeeded_at=now + 4,
                    )
                    fresh_snapshot = self.d.dataclasses.replace(
                        snapshot, accounts=(accounts[0], later, *accounts[2:]),
                    )
                    state["snapshots"]["claude"] = self.d.snapshot_json(fresh_snapshot)
                    fresh_result = self.d.evaluate(
                        fresh_snapshot, self.d.PolicyState(),
                        self.d.policy_config(config, None, "claude"), now + 5,
                    )
                    self.assertEqual("2", self.d._independent_claude_resume_target(
                        fresh_result, {**config, "_evaluationWall": now + 5}, hit,
                        fresh_snapshot, state, now,
                        allow_post_exit_transfer=True,
                    ).account_id)
                self.assertEqual(100.0, next(w.used_percent for w in accounts[0].windows
                                             if w.name == "sevenDay"))
