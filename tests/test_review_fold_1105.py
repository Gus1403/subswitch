"""Regressions for the November 5 freshness and concurrent-state review."""

import copy
import contextlib
import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tests.test_subswitchd_unit import FakeSchedulerClock, SubswitchdTestCase


class ReviewFoldTests(SubswitchdTestCase):
    def test_pane_rebase_preserves_concurrent_resume_attempt_and_dedupe(self):
        baseline = self.d.default_state()
        baseline["claudePanes"]["%7"] = {
            "lastCaptureAt": 1000.0, "lastCaptureDigest": "a", "sessionId": "session-7",
            "tickRemoved": True, "diskRemoved": True,
        }
        tick = copy.deepcopy(baseline)
        tick["claudePanes"]["%7"].update(lastCaptureAt=1060.0, lastCaptureDigest="b")
        tick["claudePanes"]["%7"].pop("tickRemoved")
        disk = copy.deepcopy(baseline)
        resume = disk["claudePanes"]["%7"]
        resume.pop("diskRemoved")
        self.d._record_resume_attempt(resume, "session-7", "fp", 1030.0)
        resume["lastResumeAt"] = 1030.0

        self.d.rebase_tick_state(tick, baseline, disk)
        pane = tick["claudePanes"]["%7"]
        self.assertEqual((1060.0, "b"),
                         (pane["lastCaptureAt"], pane["lastCaptureDigest"]))
        self.assertEqual((1030.0, "fp"),
                         (pane["lastResumeAt"], pane["resumeAttemptFingerprint"]))
        self.assertNotIn("tickRemoved", pane)
        self.assertNotIn("diskRemoved", pane)
        self.assertEqual((False, "attempt-within-5m"),
                         self.d._resume_attempt_allowed(pane, "session-7", "fp", 1060.0))

    def test_due_read_skips_disabled_fallback_and_tokenless_slot(self):
        state = self.d.default_state()
        state["claudeTelemetry"] = {
            "at": 1000.0, "lastCollectionMode": "telemetry",
            "payload": {"activeAccountNumber": 1, "accounts": [
                {"number": 1, "usageStatus": "missing"}]},
        }
        home = self.config_root / "one"
        home.mkdir(parents=True, mode=0o700)
        credential = home / ".credentials.json"
        credential.write_text(json.dumps({"claudeAiOauth": {
            "accessToken": "fixture-token", "expiresAt": 3000.0}}))
        credential.chmod(0o600)
        config = {"claude": {"homes": [str(home)], "directFallback": False}}
        with patch.object(self.d, "direct_probe_budget",
                          return_value=SimpleNamespace(allowed=True)) as budget:
            self.assertEqual(("telemetry", ()),
                             self.d.claude_collection_mode(config, state, 1001.0))
            budget.assert_not_called()
            config["claude"]["directFallback"] = True
            credential.unlink()
            self.assertEqual(("telemetry", ()),
                             self.d.claude_collection_mode(config, state, 1001.0))
            budget.assert_not_called()

    def test_wall_reset_expires_at_evaluation_clock(self):
        state = self.d.default_state()
        home = "/fixture/walled"
        state["providers"]["claude"]["walled"][home] = {
            "accountId": "1", "wallKind": "session", "observedAt": 900.0,
            "resetAt": 1003.0,
        }
        empty = self.d.ProviderSnapshot("claude", "", ())
        self.d._reconcile_claude_wall_latches(
            empty, state, 1000.0, self.log, evaluation_wall=1005.0)
        self.assertNotIn(home, state["providers"]["claude"]["walled"])

    def test_coord_line_uses_evaluation_clock_for_new_observation(self):
        source = str(self.config_root / "source")
        target = str(self.config_root / "target")
        windows = (
            self.d.Window("fiveHour", 10, self.d.WindowKind.FIVE_HOUR, 5000.0),
            self.d.Window("sevenDay", 10, self.d.WindowKind.WEEKLY, 90000.0),
        )
        snapshot = self.d.ProviderSnapshot("claude", "1", (
            self.d.AccountSnapshot("1", windows, observed_at=400.0,
                                   probe_succeeded_at=400.0,
                                   valid_observation=True, credential_usable=True),
            self.d.AccountSnapshot("2", windows, observed_at=1020.0,
                                   probe_succeeded_at=1020.0,
                                   valid_observation=True, credential_usable=True),
        ))
        state = self.d.default_state()
        state["providers"]["claude"]["walled"][source] = {"accountId": "1"}
        state["claudePanes"]["%7"] = {
            "wallRecognitionReason": "current", "messageFingerprint": "fp",
            "wallFingerprint": "fp", "wallAgentPid": "77",
            "wallAgentStartedAt": 1.0, "wallHitAt": 300.0,
        }
        pane = {"provider": "claude", "pane": "%7", "session": "fixture",
                "sessionId": "session-7", "home": source, "fingerprint": "fp",
                "wallStatus": "Usage limit reached", "agentPid": "77",
                "agentStartedAt": 1.0}
        config = {"claude": {"homes": [source, target]},
                  "watcher": {"coordLog": str(self.config_root / "coord.log")}}
        self.config_root.mkdir(parents=True, exist_ok=True)
        self.d.evaluate_stuck_panes(
            config, state, [pane], 1000.0, self.log, False,
            snapshots={"claude": snapshot}, evaluation_wall=1040.0)
        self.assertIn("usable: " + target,
                      (self.config_root / "coord.log").read_text())

    def test_omitted_token_slot_remains_missing_in_every_snapshot(self):
        home1 = self.config_root / "one"
        home2 = self.config_root / "two"
        for home in (home1, home2):
            home.mkdir(parents=True, mode=0o700)
        credential = home2 / ".credentials.json"
        credential.write_text(json.dumps({"claudeAiOauth": {
            "accessToken": "fixture-token", "expiresAt": 3000.0}}))
        credential.chmod(0o600)
        payload = {"activeAccountNumber": 1,
                   "accounts": [{"number": 1, "usageStatus": "missing"}]}
        state = self.d.default_state()
        config = {"homes": [str(home1), str(home2)],
                  "directFallback": False, "planGuard": False,
                  "identityGuard": False}
        with patch.object(self.d, "_run_claude_roster",
                          return_value=(0, json.dumps(payload), "")):
            first = self.d.collect_claude(config, 1000.0, self.log, state,
                                          telemetry=True)
            second = self.d.collect_claude(config, 1060.0, self.log, state,
                                           telemetry=False, probe_slots=["1"])
        for snapshot in (first, second):
            missing = next(account for account in snapshot.accounts
                           if account.account_id == "2")
            self.assertEqual("usageStatus=missing", missing.error)
        state["claudeInvisible"]["2"] = {"since": 900.0}
        incident = self.d.incident_id("claude", "2", "account-unusable")
        state["incidents"][incident] = {
            "provider": "claude", "subject": "2", "kind": "account-unusable",
            "status": "open", "updatedAt": 900.0,
        }
        self.d.scan_invisible_claude_accounts(
            config, state, second, 1060.0, self.log, False)
        self.assertEqual({"since": 900.0}, state["claudeInvisible"]["2"])
        self.assertEqual("open", state["incidents"][incident]["status"])

    def _collecting_tick(self, on_collect, after_final_write=None):
        from tests.test_subswitchd_unit import FakeSchedulerClock
        state = self.d.default_state()
        state["claudePanes"]["%1"] = {"step": "old"}
        self.config_root.mkdir(parents=True, exist_ok=True)
        self.d.STATE_PATH.write_text(json.dumps(state))
        config = {"enforce": False, "notify": False,
                  "claude": {"enabled": True, "homes": [], "identityGuard": False},
                  "codex": {"enabled": False}}
        snapshot = self.d.ProviderSnapshot("claude", "", ())

        def collect(*_args, **_kwargs):
            on_collect(state)
            return snapshot

        def after_nudges(*_args, **_kwargs):
            if after_final_write is not None:
                after_final_write(state)
            return []

        with patch.object(self.d, "scan_claude_panes", return_value=[]), \
                patch.object(self.d, "collect_claude", side_effect=collect), \
                patch.object(self.d, "reconcile_claude_lane_registry"), \
                patch.object(self.d, "execute_reserved_claude_nudges", side_effect=after_nudges):
            self.d.tick(config, state, True, self.log,
                        clock=FakeSchedulerClock(1000),
                        inventory_source=self.inventory_source)
        return self.d.load_json(self.d.STATE_PATH, {})

    def test_early_identity_survives_mid_tick_lane_write(self):
        def collect(state):
            state["claudeIdentities"]["1"] = {"email": "tick@example.test"}
            disk = self.d.load_json(self.d.STATE_PATH, {})
            disk["claudePanes"]["%1"] = {"step": "resume"}
            self.d.atomic_write(self.d.STATE_PATH, json.dumps(disk))
            self.d._persist_claude_lane_state(state)

        result = self._collecting_tick(collect)
        self.assertEqual("tick@example.test", result["claudeIdentities"]["1"]["email"])
        self.assertEqual("resume", result["claudePanes"]["%1"]["step"])

    def test_resume_after_final_write_keeps_newer_pane(self):
        def after_final(state):
            disk = self.d.load_json(self.d.STATE_PATH, {})
            disk["claudePanes"]["%1"] = {"step": "resume-after-final"}
            self.d.atomic_write(self.d.STATE_PATH, json.dumps(disk))
            self.d._persist_claude_lane_state(state)

        result = self._collecting_tick(lambda _state: None, after_final)
        self.assertEqual("resume-after-final", result["claudePanes"]["%1"]["step"])

    def test_state_rebase_keeps_newer_disk_entries_and_tick_changes(self):
        baseline = self.d.default_state()
        baseline["claudePanes"] = {"%1": {"step": "old"}}
        baseline["claudeSubscriptionUnusable"] = {"1": {"firstShadowAt": 1}}
        baseline["usageVisibility"] = {"homes": {"claude": {"/a": {"lastSuccessAt": 1}}}}
        baseline["claudeIdentities"]["9"] = {"email": "removed@example.test"}
        tick = copy.deepcopy(baseline)
        tick["claudePanes"]["%2"] = {"step": "tick"}
        tick["claudeIdentities"]["1"] = {"email": "tick@example.test"}
        tick["claudeIdentities"].pop("9")
        tick["usageVisibility"]["homes"]["claude"]["/b"] = {"lastSuccessAt": 2}
        disk = copy.deepcopy(baseline)
        disk["claudePanes"]["%1"] = {"step": "resume"}
        disk["claudeSubscriptionUnusable"]["1"] = {"firstShadowAt": 3}
        disk["usageVisibility"]["homes"]["claude"]["/a"] = {"lastSuccessAt": 3}
        disk["claudeIdentities"]["9"] = {"email": "disk@example.test"}
        self.d.rebase_tick_state(tick, baseline, disk)
        self.assertEqual({"step": "resume"}, tick["claudePanes"]["%1"])
        self.assertEqual({"step": "tick"}, tick["claudePanes"]["%2"])
        self.assertEqual(3, tick["claudeSubscriptionUnusable"]["1"]["firstShadowAt"])
        self.assertEqual({"email": "tick@example.test"}, tick["claudeIdentities"]["1"])
        self.assertNotIn("9", tick["claudeIdentities"])
        self.assertEqual(3, tick["usageVisibility"]["homes"]["claude"]["/a"]["lastSuccessAt"])
        self.assertEqual(2, tick["usageVisibility"]["homes"]["claude"]["/b"]["lastSuccessAt"])

    def test_post_tick_start_read_is_current_at_evaluation_wall(self):
        from tests.test_subswitchd_unit import FakeSchedulerClock
        clock = FakeSchedulerClock(1000)
        account = self.d.AccountSnapshot("1", (
            self.d.Window("fiveHour", 10, self.d.WindowKind.FIVE_HOUR, 5000),
            self.d.Window("sevenDay", 10, self.d.WindowKind.WEEKLY, 90000),
            self.d.Window("scoped:Fable", 10, self.d.WindowKind.WEEKLY, 90000),
        ), observed_at=1004, probe_succeeded_at=1004,
            valid_observation=True, credential_usable=True)
        peer = self.d.AccountSnapshot("2", account.windows, observed_at=900,
                                      probe_succeeded_at=900,
                                      valid_observation=True, credential_usable=True)
        snapshot = self.d.ProviderSnapshot("claude", "1", (account, peer))
        state = self.d.default_state()
        state["claudeIdentities"].update({
            "1": {"org": "org", "email": "a@test"},
            "2": {"org": "org", "email": "b@test"},
        })
        self.config_root.mkdir(parents=True, exist_ok=True)
        self.d.STATE_PATH.write_text(json.dumps(state))
        config = {"enforce": False, "notify": False,
                  "claude": {"enabled": True, "homes": [], "identityGuard": False},
                  "codex": {"enabled": False}}
        real_evaluate = self.d.evaluate
        evaluated_at = []
        episode_at = []

        def collect(*_args, **_kwargs):
            clock.advance(5)
            return snapshot

        def evaluate(*args):
            evaluated_at.append(args[-2])
            episode_at.append(args[-1])
            return real_evaluate(*args)

        with patch.object(self.d, "scan_claude_panes", return_value=[]), \
                patch.object(self.d, "collect_claude", side_effect=collect), \
                patch.object(self.d, "reconcile_claude_lane_registry"), \
                patch.object(self.d, "evaluate", side_effect=evaluate):
            self.d.tick(config, state, True, self.log, clock=clock,
                        inventory_source=self.inventory_source)
        self.assertEqual([1005.0], evaluated_at)
        self.assertEqual([1000.0], episode_at)

    def test_completion_time_is_accepted_by_landing_proof(self):
        account = self.d.AccountSnapshot("1", (
            self.d.Window("fiveHour", 10, self.d.WindowKind.FIVE_HOUR, 5000),
            self.d.Window("sevenDay", 10, self.d.WindowKind.WEEKLY, 90000),
        ), observed_at=1004, probe_succeeded_at=1004,
            valid_observation=True, credential_usable=True)
        snapshot = self.d.ProviderSnapshot("claude", "1", (account,))
        state = self.d.default_state()
        state["snapshots"]["claude"] = self.d.snapshot_json(snapshot)
        accepted, reason, _ = self.d._claude_landing_fable_headroom(
            snapshot, state, {"_evaluationWall": 1005}, "1", 1000,
            require_fable=False,
        )
        self.assertTrue(accepted, reason)

    def test_policy_episode_stamp_keeps_tick_start(self):
        def account(slot, used):
            return self.d.AccountSnapshot(slot, (
                self.d.Window("fiveHour", used, self.d.WindowKind.FIVE_HOUR, 5000),
                self.d.Window("sevenDay", used, self.d.WindowKind.WEEKLY, 90000),
                self.d.Window("scoped:Fable", used, self.d.WindowKind.WEEKLY, 90000),
            ), observed_at=1004, probe_succeeded_at=1004,
                valid_observation=True, credential_usable=True)

        snapshot = self.d.ProviderSnapshot("claude", "1", (
            account("1", 99), account("2", 10),
        ))
        result = self.d.evaluate(snapshot, self.d.PolicyState(),
                                 self.d.PolicyConfig(), 1005, 1000)
        self.assertEqual(1000, result.next_state.last_switch_at["claude"])

    def test_claude_direct_read_records_request_start(self):
        state = self.d.default_state()
        key = self.d.ProviderSlotKey("claude", "1")
        entry = state["probeLedger"]["claude"].setdefault("1", {})
        entry["last_direct_probe_at"] = 1000.0
        self.d.record_direct_probe(state, key, 1000.0, {}, "success", windows=(),
                                   clock=FakeSchedulerClock(1004.0, 1004.0))
        self.assertEqual(1000.0, state["probeLedger"]["claude"]["1"]["direct_observation_started_at"])

    def test_status_shows_live_wall_without_reset(self):
        home = Path(self.tempdir.name) / "claude-home"
        home.mkdir()
        codex_home = Path(self.tempdir.name) / "codex-home"
        codex_home.mkdir()
        config = {"claude": {"homes": [str(home)]},
                  "codex": {"homes": [str(codex_home)]}}
        state = self.d.default_state()
        state["providers"]["claude"]["exhausted"]["1"] = {
            "accountId": "1", "reason": "provider-wall", "wallKind": "fable",
            "observedAt": 1000.0, "resetAt": None, "home": str(home),
        }
        state["providers"]["codex"]["exhausted"][str(codex_home)] = {
            "reason": "usage", "resetAt": None,
        }
        self.assertTrue(self.d.usage_freshness(config, state, 1001)["claude"][str(home)]["walled"])
        self.assertIsNone(self.d.usage_freshness(config, state, 1001)["claude"][str(home)]["walledUntil"])
        self.assertTrue(self.d.usage_freshness(config, state, 1001)["codex"][str(codex_home)]["walled"])
        self.assertIsNone(self.d.usage_freshness(config, state, 1001)["codex"][str(codex_home)]["walledUntil"])
        exhausted_latch = state["providers"]["claude"]["exhausted"].pop("1")
        state["providers"]["claude"]["walled"][str(home)] = exhausted_latch
        self.assertTrue(self.d.usage_freshness(config, state, 1001)["claude"][str(home)]["walled"])
        state["providers"]["claude"]["exhausted"]["1"] = exhausted_latch
        self.config_root.mkdir(parents=True, exist_ok=True)
        self.d.CONFIG_PATH.write_text(json.dumps(config))
        self.d.STATE_PATH.write_text(json.dumps(state))
        with contextlib.redirect_stdout(output := io.StringIO()), patch.object(
            self.d.time, "time", return_value=1001.0,
        ):
            self.assertEqual(0, self.d.main(["--status"]))
        rows = json.loads(output.getvalue())["usageFreshness"]
        self.assertFalse(rows["claude"][str(home)]["eligible"])
        self.assertFalse(rows["codex"][str(codex_home)]["eligible"])
        self.assertTrue(rows["claude"][str(home)]["walled"])
        self.assertTrue(rows["codex"][str(codex_home)]["walled"])
