"""Regression for the Nov 19 429/no-target outage and spend-wall capture."""

from dataclasses import fields, replace
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "daemon"))
import subswitchd as d
from claude_moves import AccountState, MovePolicy, PaneFacts, decide_claude_pane

NOW = 1_800_000_000.0
SOURCE = "/tmp/target429-gmail"
TARGET = "/tmp/target429-admin"
UUID = "123e4567-b68c-4ce8-803c-1ce8a1cf4809"
FIXTURE = Path(__file__).parent / "fixtures/claude-monthly-spend-wall-1119.txt"


def account(*, weekly=3, five=4, age=7200, logged_in=True, wall=False):
    evidence = {"last_read_at": NOW-age, "last_read_weekly": weekly,
                "last_read_five_hour": five, "wall_since_last_read": wall,
                "plan_usable": True}
    supported = {field.name for field in fields(AccountState)}
    return AccountState(TARGET, usable=None, logged_in=logged_in,
                        fable_headroom=100,
                        **{key: value for key, value in evidence.items() if key in supported})


class TargetOnLastRead(unittest.TestCase):
    def test_daemon_replay_binds_last_read_to_target_and_executes(self):
        state = d.default_state()
        digest, token = "a"*64, "b"*64
        state.setdefault("claudeLaneBindings", {})[TARGET] = {
            "digest": digest, "accessTokenDigest": token,
            "email": "owner@example.com", "organizationUuid": "org",
            "credentialChangedAt": NOW-10000}
        state["probeLedger"]["claude"][digest] = {
            "observed_at": NOW-7200, "source": "direct", "direct_reason": "success",
            "accessTokenDigest": token,
            "cache_identity": d._identity_digest("org|owner@example.com"),
            "windows": [
                {"name": "sevenDay", "used_percent": 3, "kind": "weekly",
                 "resets_at": NOW+6*86400},
                {"name": "fiveHour", "used_percent": 4, "kind": "five_hour",
                 "resets_at": NOW+3*3600}]}
        state["planVerdicts"]["claude|2|owner@example.com|"+token] = {"verdict": "usable"}
        config = {"homes": [SOURCE, TARGET]}
        snapshot = d.ProviderSnapshot("claude", "", ())
        entry = {"pane": "%1", "home": SOURCE, "sessionId": UUID,
                 "screenCapture": "❯ ", "quietPrompt": True,
                 "transcriptStuckAt": NOW-1, "wallStatus": "weekly",
                 "agentPid": "77", "model": "claude-opus-5-5"}
        log = Mock()

        def account_state(_s, _p, _c, home, _now, model=""):
            return (d.ClaudeAccountState(False, NOW+6*86400, "account", "api")
                    if home == SOURCE else
                    d.ClaudeAccountState(None, None, "", "no-fresh-usage-read"))

        with patch.object(d, "claude_account_state", side_effect=account_state), \
             patch.object(d, "_claude_fresh_slot_windows", return_value=None), \
             patch.object(d, "_claude_automatic_replacement_home_ready", return_value=(True, "ok")), \
             patch.object(d, "_claude_permission_settings_match", return_value=True), \
             patch.object(d, "_claude_home_login_dead", return_value=False), \
             patch.object(d, "_claude_target_reserved", return_value=False), \
             patch.object(d, "_lifecycle_active_owners", return_value=set()), \
             patch.object(d, "_start_claude_inplace_move", return_value=True) as move:
            decision = d._one_decision_shadow([entry], snapshot, config, state, NOW, log)["%1"]
            moved = d._execute_one_decision_moves(
                [entry], {"%1": decision}, config, snapshot, state, NOW,
                log, lambda: {}, d.time.monotonic())
        self.assertEqual(("move", TARGET), (decision.action, decision.target_home))
        self.assertTrue(decision.target_on_last_read)
        self.assertEqual(["%1->%1@"+TARGET], moved)
        move.assert_called_once()
        self.assertTrue(any("target-on-last-read home="+TARGET in call.args[0]
                            for call in log.write.call_args_list))
        state["claudeReplacementReservations"] = {"failed": {
            "sessionId": UUID, "targetHome": TARGET, "reservedAt": NOW-10,
            "status": "inplace-refused"}}
        with patch.object(d, "claude_account_state", side_effect=account_state), \
             patch.object(d, "_claude_fresh_slot_windows", return_value=None), \
             patch.object(d, "_claude_automatic_replacement_home_ready", return_value=(True, "ok")), \
             patch.object(d, "_claude_permission_settings_match", return_value=True), \
             patch.object(d, "_claude_home_login_dead", return_value=False), \
             patch.object(d, "_claude_target_reserved", return_value=False), \
             patch.object(d, "_lifecycle_active_owners", return_value=set()):
            refused = d._one_decision_shadow([entry], snapshot, config, state, NOW+60)["%1"]
        self.assertEqual(("stay", "no-target"), (refused.action, refused.reason))

    def test_429_replay_and_negative_admission(self):
        source = AccountState(SOURCE, usable=False, scope="account",
                              blocked_until=NOW + 6*86400, headroom=0)
        pane = PaneFacts("%1", SOURCE, status="idle", last_rejected=True,
                         cannot_work=True)
        cases = (
            ("admin last 3/4 percent two hours ago", account(), pane, "move"),
            ("90 percent weekly", account(weekly=90), pane, "stay"),
            ("seven hour read", account(age=7*3600), pane, "stay"),
            ("login dead", account(logged_in=False), pane, "stay"),
            ("later target wall", account(wall=True), pane, "stay"),
            ("failed target", account(), replace(pane, recent_failed_targets=(TARGET,)), "stay"),
        )
        for label, target, facts, expected in cases:
            with self.subTest(label=label):
                decision = decide_claude_pane(facts, {SOURCE: source, TARGET: target},
                                              MovePolicy(NOW))
                self.assertEqual(expected, decision.action)
                self.assertEqual(TARGET if expected == "move" else "", decision.target_home)
                if expected == "move":
                    self.assertTrue(decision.target_on_last_read)

    def test_no_target_pane_minutes_only_while_decision_stays_no_target(self):
        state = d.default_state()
        entry = {"pane": "%1", "home": SOURCE, "sessionId": UUID}
        snapshot = d.ProviderSnapshot("claude", "", ())
        no_target = d.ClaudeMoveDecision("stay", "no-target")
        healthy = d.ClaudeMoveDecision("stay", "healthy")
        with patch.object(d, "adapt_claude_panes", side_effect=[{"%1": no_target},
                                                                {"%1": no_target},
                                                                {"%1": healthy}]):
            for instant in (NOW, NOW+120, NOW+180):
                d._one_decision_shadow([entry], snapshot, {}, state, instant)
        self.assertEqual(3, state["operationalCounters"]["claude_stuck_no_target_minutes_today"])
        self.assertNotIn("oneDecisionNoTargetAt", state["claudePanes"]["%1"])

    def test_real_spend_dialog_is_current_weekly_wall(self):
        capture = FIXTURE.read_text()
        match = d._claude_wall_match(capture)
        self.assertIsNotNone(match)
        self.assertEqual("usage", match.kind)
        self.assertTrue(d._claude_tui_status_walk(capture.splitlines()).wall_is_current)
        self.assertEqual(1795611600.0, d._claude_post_reset_at(match, 1795080000))


    def test_spend_dialog_with_load_error_and_plural_updates_is_dismissable(self):
        # Live 2026-11-19 16:04Z (example-host): the same spend dialog
        # carried "Couldn't load your current spend limit..." and
        # "2 background updates waiting...", so the executor refused it as an
        # unsafe dialog and the pane stayed on the walled home.
        capture = (Path(__file__).parent /
                   "fixtures/claude-monthly-spend-load-error-1119.txt").read_text()
        lines = capture.splitlines()
        self.assertIsNotNone(d._claude_monthly_spend_dialog_start(lines))
        self.assertTrue(d._claude_monthly_spend_dialog_token(capture))
        match = d._claude_wall_match(capture)
        self.assertIsNotNone(match)
        self.assertEqual(1795611600.0, d._claude_post_reset_at(match, 1795080000))


if __name__ == "__main__":
    unittest.main()
