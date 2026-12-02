"""Pre-wall selection and guarded dispatch at the pane decision boundary."""

import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "daemon"))
import subswitchd as d
from tests.test_weekly_wall_moves_1110 import IDLE


NOW = 1_800_000_000.0
UUID = "123e4567-b68c-4ce8-803c-1ce8a1cf4809"


class PrewallMove(unittest.TestCase):
    def setUp(self):
        self.state = d.default_state()
        self.state["claudeLaneBindings"] = {
            "source": {"digest": "a" * 64}, "peer": {"digest": "b" * 64}}
        self.log = Mock()
        self.config = {"homes": ["source", "peer"], "prewall": "on",
                       "thresholds": {"fiveHour": 95, "weekly": 95},
                       "hysteresis": 0.05}
        self.entry = {"pane": "%1", "home": "source", "sessionId": UUID,
                      "session": "program", "model": "claude-opus-5-5",
                      "screenCapture": IDLE, "agentPid": "77", "pid": "77",
                      "quietPrompt": True, "resumeInventory": {
                          "77": {"sessionRecord": {"pid": 77, "status": "idle"}}}}
        self.snapshot = d.ProviderSnapshot("claude", "", tuple())
        self.usage = {"source": 95, "peer": 20}

    def _windows(self, _snapshot, _config, home, _now):
        return {"fivehour": d.Window("fivehour", self.usage[home],
                                     d.WindowKind.FIVE_HOUR, NOW + 7200),
                "sevenday": d.Window("sevenday", 20,
                                     d.WindowKind.WEEKLY, NOW + 7200)}

    def _run(self, entry=None, now=NOW, mode="on"):
        self.config["prewall"] = mode
        entry = entry or self.entry
        with patch.object(d, "resolve_claude_homes", return_value=self.config["homes"]), \
             patch.object(d, "_lifecycle_active_owners", return_value=set()), \
             patch.object(d, "claude_account_state", return_value=d.ClaudeAccountState(
                 True, None, "account", "api")), \
             patch.object(d, "_claude_fresh_slot_windows", side_effect=self._windows), \
             patch.object(d, "_claude_target_reserved", return_value=False), \
             patch.object(d, "_claude_automatic_replacement_home_ready", return_value=(True, "ok")), \
             patch.object(d, "_claude_permission_settings_match", return_value=True), \
             patch.object(d, "_claude_home_login_dead", return_value=False), \
             patch.object(d, "_start_claude_inplace_move", return_value=True) as start:
            decisions = d._one_decision_shadow(
                [entry], self.snapshot, self.config, self.state, now,
                *([self.log] if mode == "shadow" else []))
            if mode == "on":
                moved = d._execute_one_decision_moves(
                    [entry], decisions, self.config, self.snapshot,
                    self.state, now, self.log, lambda: {}, d.time.monotonic())
            else:
                moved = []
        return decisions["%1"], start, moved

    def test_idle_moves_silently_and_waits_for_source_reset_before_return(self):
        decision, start, moved = self._run()
        self.assertEqual(("move", "prewall", "peer"),
                         (decision.action, decision.reason, decision.target_home))
        self.assertEqual(["%1->%1@peer"], moved)
        self.assertTrue(start.call_args.args[0]["rebalance"])
        self.assertEqual(1, self.state["operationalCounters"]["claude_prewall_moves"])
        self.assertEqual(NOW + 7200, self.state["claudePanes"]["%1"][
            "prewallMove"]["sourceResetAt"])
        self.usage = {"source": 20, "peer": 95}
        entry = dict(self.entry, home="peer")
        decision, start, moved = self._run(entry, NOW + 60)
        self.assertEqual("stay", decision.action)
        self.assertEqual([], moved)
        start.assert_not_called()

    def test_peer_at_threshold_or_inside_hysteresis_has_no_headroom(self):
        for peer in (95, 92):
            with self.subTest(peer=peer):
                self.usage["peer"] = peer
                decision, start, moved = self._run()
                self.assertEqual("stay", decision.action)
                self.assertEqual([], moved)
                start.assert_not_called()

    def test_weekly_only_provider_read_can_move_without_five_hour_window(self):
        original = self._windows
        self.usage = {"source": 95, "peer": 20}
        self._windows = lambda snapshot, config, home, now: {
            "sevenday": d.Window("sevenday", self.usage[home],
                                 d.WindowKind.WEEKLY, NOW + 7200)}
        try:
            decision, _, moved = self._run()
            self.assertEqual("prewall", decision.reason)
            self.assertEqual(["%1->%1@peer"], moved)
        finally:
            self._windows = original

    def test_mixed_provider_windows_do_not_hide_weekly_pressure(self):
        original = self._windows
        def mixed(snapshot, config, home, now):
            windows = original(snapshot, config, home, now)
            if home == "source":
                windows.pop("fivehour")
                windows["sevenday"] = d.Window(
                    "sevenday", 96, d.WindowKind.WEEKLY, NOW + 7200)
            return windows
        self._windows = mixed
        try:
            decision, _, moved = self._run()
            self.assertEqual(("move", "prewall", "peer"),
                             (decision.action, decision.reason, decision.target_home))
            self.assertEqual(["%1->%1@peer"], moved)
            self.state = d.default_state()
            self.state["claudeLaneBindings"] = {
                "source": {"digest": "a" * 64}, "peer": {"digest": "b" * 64}}
            def below(snapshot, config, home, now):
                windows = mixed(snapshot, config, home, now)
                if home == "source":
                    windows["sevenday"] = d.Window(
                        "sevenday", 94, d.WindowKind.WEEKLY, NOW + 7200)
                return windows
            self._windows = below
            decision, start, moved = self._run()
            self.assertEqual("stay", decision.action)
            self.assertEqual([], moved)
            start.assert_not_called()
        finally:
            self._windows = original

    def test_busy_turn_waits_for_next_idle_tick_and_background_stays(self):
        busy = dict(self.entry, quietPrompt=False, resumeInventory={
            "77": {"sessionRecord": {"pid": 77, "status": "busy"}}})
        decision, start, moved = self._run(busy)
        self.assertEqual("stay", decision.action)
        self.assertEqual([], moved)
        start.assert_not_called()
        self.assertEqual(1, self.state["operationalCounters"][
            "claude_prewall_skipped_busy"])
        decision, start, moved = self._run(now=NOW + 60)
        self.assertEqual("move", decision.action)
        self.assertEqual(1, len(moved))
        background = dict(self.entry, backgroundWork=True)
        self.state = d.default_state()
        self.state["claudeLaneBindings"] = {
            "source": {"digest": "a" * 64}, "peer": {"digest": "b" * 64}}
        decision, start, moved = self._run(background)
        self.assertEqual("stay", decision.action)
        self.assertEqual([], moved)
        start.assert_not_called()
        draft = dict(self.entry, screenCapture=IDLE.replace(
            "\n❯ \n", "\n❯ unsent customer reply\n"), quietPrompt=False)
        decision, start, moved = self._run(draft)
        self.assertEqual("stay", decision.action)
        self.assertEqual([], moved)
        start.assert_not_called()

    def test_shadow_reports_proposal_without_dispatch(self):
        decision, start, moved = self._run(mode="shadow")
        self.assertEqual("prewall", decision.reason)
        self.assertEqual([], moved)
        start.assert_not_called()
        self.assertTrue(any("one-decision prewall-shadow pane=%1 from=source to=peer pct=95.0" in call.args[0]
                            for call in self.log.write.call_args_list))
        d._execute_one_decision_moves(
            [self.entry], {"%1": decision}, self.config, self.snapshot,
            self.state, NOW, self.log, lambda: {}, d.time.monotonic())
        self.assertEqual(0, self.state["operationalCounters"][
            "one_decision_enforced_failures"])
        self.assertEqual("shadow", d._prewall_mode({"claude": {}}, True))
        self.assertEqual("shadow", d._prewall_mode(
            {"claude": {"prewall": "on", "_resumeMode": "shadow"}}, True))
        self.assertEqual("on", d._prewall_mode(
            {"claude": {"prewall": "on", "_resumeMode": "enforce"}}, True))

    def test_model_scoped_window_triggers_and_requires_peer_margin(self):
        self.entry["model"] = "claude-fable-5-2"
        self.entry["screenCapture"] = IDLE.replace("Opus 5.5", "Fable 5.2")
        self.usage = {"source": 20, "peer": 20}
        original = self._windows
        def scoped(_snapshot, _config, home, _now):
            windows = original(_snapshot, _config, home, _now)
            windows["scoped:fable"] = d.Window(
                "scoped:fable", 95 if home == "source" else self.usage[home],
                d.WindowKind.WEEKLY, NOW + 7200)
            return windows
        self._windows = scoped
        try:
            decision, _, moved = self._run()
            self.assertEqual("prewall", decision.reason)
            self.assertEqual(1, len(moved))
            self.state = d.default_state()
            self.state["claudeLaneBindings"] = {
                "source": {"digest": "a" * 64}, "peer": {"digest": "b" * 64}}
            self.usage["peer"] = 90
            decision, start, moved = self._run()
            self.assertEqual("stay", decision.action)
            self.assertEqual([], moved)
            start.assert_not_called()
        finally:
            self._windows = original

    def test_cached_identity_bound_usage_has_a_ten_minute_prewall_limit(self):
        window = d.Window("sevenDay", 96, d.WindowKind.WEEKLY, NOW + 7200)
        account = d.AccountSnapshot(
            "source", (window,), NOW - 599, valid_observation=False,
            credential_usable=True, reset_evidence_complete=True)
        snapshot = d.ProviderSnapshot("claude", "", (account,))
        self.assertEqual({"sevenday": window}, d._claude_prewall_slot_windows(
            snapshot, self.config, "source", NOW))
        self.assertIsNone(d._claude_prewall_slot_windows(
            snapshot, self.config, "source", NOW + 2))
        unauthenticated = d.ProviderSnapshot("claude", "", (
            d.dataclasses.replace(account, credential_usable=False),))
        self.assertIsNone(d._claude_prewall_slot_windows(
            unauthenticated, self.config, "source", NOW))
        rejected = d.ProviderSnapshot("claude", "", (
            d.dataclasses.replace(account, probe_error="HTTP 401"),))
        self.assertIsNone(d._claude_prewall_slot_windows(
            rejected, self.config, "source", NOW))
        expired = d.ProviderSnapshot("claude", "", (
            d.dataclasses.replace(account, windows=(d.Window(
                "sevenDay", 20, d.WindowKind.WEEKLY, NOW - 1),)),))
        self.assertIsNone(d._claude_prewall_slot_windows(
            expired, self.config, "source", NOW))

    def test_shadow_decides_from_fresh_cached_weekly_shapes(self):
        source = d.AccountSnapshot(
            "source", (d.Window("sevenDay", 96, d.WindowKind.WEEKLY, NOW + 7200),),
            NOW - 300, valid_observation=False, credential_usable=True)
        peer = d.AccountSnapshot(
            "peer", (d.Window("sevenDay", 20, d.WindowKind.WEEKLY, NOW + 7200),),
            NOW - 300, valid_observation=False, credential_usable=True)
        snapshot = d.ProviderSnapshot("claude", "", (source, peer))
        with patch.object(d, "resolve_claude_homes", return_value=self.config["homes"]), \
             patch.object(d, "_lifecycle_active_owners", return_value=set()), \
             patch.object(d, "_claude_target_reserved", return_value=False), \
             patch.object(d, "_claude_automatic_replacement_home_ready", return_value=(True, "ok")), \
             patch.object(d, "_claude_permission_settings_match", return_value=True), \
             patch.object(d, "_claude_home_login_dead", return_value=False):
            decision = d._one_decision_shadow(
                [self.entry], snapshot, dict(self.config, prewall="shadow"),
                self.state, NOW, self.log)["%1"]
            fable_entry = dict(self.entry, model="claude-fable-5-2",
                               screenCapture=IDLE.replace("Opus 5.5", "Fable 5.2"))
            fable_peer = d.dataclasses.replace(peer, windows=(
                peer.windows[0], d.Window("scoped:Fable", 85,
                                          d.WindowKind.WEEKLY, NOW + 7200)))
            fable_snapshot = d.ProviderSnapshot("claude", "", (source, fable_peer))
            fable_decision = d._one_decision_shadow(
                [fable_entry], fable_snapshot, dict(self.config, prewall="shadow"),
                self.state, NOW, Mock())["%1"]
        self.assertEqual(("move", "prewall", "peer"),
                         (decision.action, decision.reason, decision.target_home))
        self.assertTrue(any("one-decision prewall-shadow pane=%1 from=source to=peer pct=96.0"
                            in call.args[0] for call in self.log.write.call_args_list))
        self.assertEqual("stay", fable_decision.action)

    def test_opus_scoped_window_triggers_for_opus_session(self):
        self.usage = {"source": 20, "peer": 20}
        original = self._windows
        def scoped(snapshot, config, home, now):
            windows = original(snapshot, config, home, now)
            windows["scoped:opus"] = d.Window(
                "scoped:opus", 95 if home == "source" else 20,
                d.WindowKind.WEEKLY, NOW + 7200)
            return windows
        self._windows = scoped
        try:
            decision, _, moved = self._run()
            self.assertEqual("prewall", decision.reason)
            self.assertEqual(["%1->%1@peer"], moved)
        finally:
            self._windows = original

    def test_second_prewall_move_avoids_every_unreset_source_account(self):
        self.config["homes"].append("third")
        self.state["claudeLaneBindings"]["third"] = {"digest": "c" * 64}
        self.usage = {"source": 95, "peer": 20, "third": 20}
        decision, _, moved = self._run()
        self.assertEqual("peer", decision.target_home)
        self.assertEqual(1, len(moved))
        self.usage = {"source": 20, "peer": 95, "third": 20}
        decision, _, moved = self._run(dict(self.entry, home="peer"), NOW + 60)
        self.assertEqual("third", decision.target_home)
        self.assertEqual(1, len(moved))
        self.usage = {"source": 20, "peer": 20, "third": 95}
        decision, start, moved = self._run(dict(self.entry, home="third"), NOW + 120)
        self.assertEqual("stay", decision.action)
        self.assertEqual([], moved)
        start.assert_not_called()
        self.assertEqual({"a" * 64, "b" * 64}, set(self.state["claudePanes"]["%1"][
            "prewallBlockedAccounts"]["untilByDigest"]))

    def test_oldest_idle_proposal_orders_before_newer(self):
        older = dict(self.entry, pane="%2")
        younger = dict(self.entry, pane="%1")
        decisions = {pane: d.ClaudeMoveDecision("move", "prewall", "peer", "idle")
                     for pane in ("%1", "%2")}
        panes = {"%1": {"prewallIdleSince": NOW - 60},
                 "%2": {"prewallIdleSince": NOW - 600}}
        ordered = d.order_claude_move_candidates(
            [younger, older], decisions, panes, NOW, number=d.number)
        self.assertEqual(["%2", "%1"], [entry["pane"] for *_, entry, _ in ordered])


if __name__ == "__main__":
    unittest.main()
