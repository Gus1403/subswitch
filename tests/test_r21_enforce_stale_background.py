"""Regressions from the 2026-11-14 enforce incident on panes 3117 and 3790."""

from dataclasses import replace
from pathlib import Path
import sys
from unittest.mock import Mock, patch
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "daemon"))
from claude_moves import AccountState, MovePolicy, PaneFacts, decide_claude_pane
from tests import test_claude_mover_golden_1112 as mover_golden
from tests.test_monthly_spend_wall_1108 import DIALOG as SPEND_DIALOG
from tests import test_weekly_wall_moves_1110 as weekly_wall
from tests.test_subswitchd_unit import SubswitchdTestCase


NOW = 1_800_000_000.0
UUID = "123e4567-6745-465b-8014-17b0bf842547"


class EnforceStaleBackground(SubswitchdTestCase):
    def accounts(self):
        return {
            "source": AccountState("source", usable=False, scope="account",
                                   blocked_until=NOW + 6 * 86400),
            "peer": AccountState("peer", usable=True, headroom=70),
        }

    def test_stale_background_manifest_moves_and_keeps_rearm_handoff(self):
        pane = PaneFacts("%3117", "source", status="idle", background_work=False)
        decision = decide_claude_pane(pane, self.accounts(), MovePolicy(NOW))
        self.assertEqual(("move", "evacuate"), (decision.action, decision.reason))
        # Three old Bash launches have no completion row, but the pane has no
        # child process or current running-work indicator. The action boundary
        # still carries them into the handoff.
        stale = [
            {"name": "Bash", "parameters": {"command": command}}
            for command in ("timeout 24h python3 fixture_a.py",
                            "timeout 24h python3 fixture_b.py",
                            "forja note add --title fixture")
        ]
        fixture = mover_golden.MoverGolden("test_exact_mover_trace")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        with patch.object(fixture.daemon, "_claude_rearm_manifest", return_value=stale):
            events = fixture._trace("idle-evacuation")
        self.assertTrue(next(value for kind, value in events if kind == "outcome")
                        .find('"moved": true') >= 0)
        self.assertTrue(any("fixture_a.py" in value and "fixture_b.py" in value
                            for kind, value in events if kind == "state"))

    def test_limit_dialog_with_background_agent_moves_after_escape(self):
        usage = weekly_wall.UsageDialogHidesThePermission.DIALOG.replace(
            "  ⎿ \xa0You've hit", "✻ Waiting for 1 background agent to finish\n  ⎿ \xa0You've hit")
        self.assertIn("Waiting for 1 background agent", usage)
        for dialog, capture in (("usage-limit", usage),
                                ("monthly-spend", SPEND_DIALOG.read_text())):
            with self.subTest(dialog=dialog):
                pane = PaneFacts("%3790", "source", status="idle",
                                 background_work=True, dialog=dialog,
                                 cannot_work=True)
                decision = decide_claude_pane(pane, self.accounts(), MovePolicy(NOW))
                self.assertEqual(("move", "peer"),
                                 (decision.action, decision.target_home))
        not_blocked_by_dialog = replace(pane, cannot_work=False)
        self.assertEqual("background-active", decide_claude_pane(
            not_blocked_by_dialog, self.accounts(), MovePolicy(NOW)).reason)
        other = replace(pane, dialog="other")
        self.assertEqual(("refuse", "unsafe-dialog"),
                         (lambda answer: (answer.action, answer.reason))(
                             decide_claude_pane(other, self.accounts(), MovePolicy(NOW))))

    def test_background_dialog_uses_escape_only_before_same_tick_move(self):
        d = self.daemon
        capture = weekly_wall.UsageDialogHidesThePermission.DIALOG.replace(
            "  ⎿ \xa0You've hit", "✻ Waiting for 1 background agent to finish\n  ⎿ \xa0You've hit")
        wall = d._claude_wall_match(capture)
        self.assertIsNotNone(wall)
        hit = {"pane": "%3790", "pid": "77", "agentPid": "77",
               "agentStartedAt": 900.0, "sessionId": UUID, "home": "source",
               "cwd": "/fixture", "screenCapture": capture,
               "wallStatus": wall.banner, "wallKind": wall.kind}
        actions, resumed = [], []
        original = d._start_claude_inplace_move

        def authorized(argv, *_args, **_kwargs):
            actions.append(argv)
            return (0, "", ""), Mock(reason="")

        def after_escape(*args, **kwargs):
            resumed.append(args[0])
            return original(*args, **kwargs) if len(resumed) == 1 else True

        log = Mock()
        with patch.object(d, "_run_authorized_claude_action", side_effect=authorized), \
             patch.object(d, "_start_claude_inplace_move", side_effect=after_escape), \
             patch.object(d, "_claude_history_transfer_preflight", return_value=True), \
             patch.object(d, "run_command", return_value=(0, weekly_wall.POST_ESC, "")), \
             patch.object(d.time, "sleep"):
            moved = d._start_claude_inplace_move(
                hit, UUID, "peer", {}, d.default_state(), NOW, log, lambda: {})
        self.assertTrue(moved, [call.args for call in log.write.call_args_list])
        self.assertEqual([["tmux", "send-keys", "-t", "%3790", "Escape"]], actions)
        self.assertEqual(2, len(resumed))
        self.assertTrue(resumed[1]["wallPendingTurn"])

    def test_escaped_limit_cutover_accepts_background_only_with_current_wall(self):
        d = self.daemon
        capture = "✻ Waiting for 1 background agent to finish\n" + weekly_wall.IDLE
        readiness = d.ClaudeResumeReadiness(
            prompt_present=True, bare_prompt=True, spinner_absent=False,
            background_pending=True, expected_wall_current=True,
            pane_pid_pinned=True, agent_pid_pinned=True, agent_start_pinned=True,
            no_direct_children=False, target_home_exact=True,
            uuid_holder_in_pane_tree=True, pane_alive=True)
        expected = {"paneId": "%3790", "panePid": "77", "agentPid": "88",
                    "agentStartedAt": 900.0, "home": "source", "sessionId": UUID,
                    "cutoverDraft": "", "limitDialogEscaped": True,
                    "wallLatchCurrent": lambda _capture: True}

        def authorize(fields):
            with patch.object(d, "run_command", side_effect=[
                    (0, "%3790\t77\tclaude\t0\t0\n", ""), (0, capture, "")]), \
                 patch.object(d, "_claude_resume_readiness", return_value=readiness):
                return d._authorize_claude_action(
                    "%3790", None, "stuck-cutover", expected=fields,
                    inventory_source=lambda: {})

        self.assertTrue(authorize(expected).authorized)
        self.assertFalse(authorize(dict(expected, limitDialogEscaped=False)).authorized)
        self.assertFalse(authorize(dict(expected, wallLatchCurrent=lambda _c: False)).authorized)

    def test_gone_pane_is_not_rechecked_after_complete_listing(self):
        d = self.daemon
        state = d.default_state()
        state["claudePanes"]["%4571"] = {"sessionId": "drill-idle-1"}
        reservation = {"status": "inplace-launch-dispatched",
                       "originalPaneId": "%4571", "sessionId": "drill-idle-1",
                       "targetHome": "peer", "reservedAt": NOW - 60,
                       "launchDispatchedAt": NOW - 30}
        state["claudeReplacementReservations"]["drill"] = reservation
        state["claudePaneScan"] = {"at": NOW, "listed": True,
                                   "panes": ["%8"], "capturedPanes": ["%8"]}
        d._retire_missing_claude_panes(state["claudePanes"], {"%8"}, NOW)
        with patch.object(d, "_verify_claude_replacement", return_value=(False, "pending")) as verify, \
             patch.object(d, "_claude_inplace_placeholder", return_value=False), \
             patch.object(d, "_persist_claude_replacement_reservations"):
            d.reconcile_claude_replacement_reservations(
                state, Mock(), NOW, inventory_source=lambda: {})
            d.reconcile_claude_replacement_reservations(
                state, Mock(), NOW + 60, inventory_source=lambda: {})
        verify.assert_not_called()
        self.assertEqual("inplace-pane-gone", reservation["status"])
        self.assertNotIn("%4571", state["claudePanes"])

    def test_failed_listing_preserves_live_pane_and_readiness(self):
        d = self.daemon
        state = d.default_state()
        state["claudePanes"]["%4571"] = {"sessionId": "drill-idle-1"}
        reservation = {"status": "inplace-launch-dispatched",
                       "originalPaneId": "%4571", "sessionId": "drill-idle-1",
                       "targetHome": "peer", "reservedAt": NOW - 60,
                       "launchDispatchedAt": NOW - 30}
        state["claudeReplacementReservations"]["drill"] = reservation
        state["claudePaneScan"] = {"at": NOW, "listed": False,
                                   "panes": [], "capturedPanes": []}
        with patch.object(d, "_verify_claude_replacement", return_value=(False, "pending")) as verify, \
             patch.object(d, "_claude_inplace_placeholder", return_value=False), \
             patch.object(d, "_persist_claude_replacement_reservations"):
            d.reconcile_claude_replacement_reservations(
                state, Mock(), NOW, inventory_source=lambda: {})
        verify.assert_called_once()
        self.assertIn("%4571", state["claudePanes"])
        self.assertEqual("inplace-launch-dispatched", reservation["status"])

    def test_non_wall_enforce_outcome_logs_once_per_change(self):
        d = self.daemon
        state = d.default_state()
        log = Mock()
        entry = {"pane": "%3117", "sessionId": UUID, "home": "source"}
        decision = d.ClaudeMoveDecision("move", "evacuate", "peer", "idle")
        for outcome in ("move-declined", "move-declined", "backoff", "backoff"):
            d._one_decision_log_unmoved(entry, decision, state, log, outcome)
        d._one_decision_log_unmoved(dict(entry, sessionId="new-session"),
                                    decision, state, log, "backoff")
        lines = [call.args[0] for call in log.write.call_args_list]
        self.assertEqual(3, len(lines))
        self.assertIn("decision=move reason=evacuate outcome=move-declined", lines[0])
        self.assertIn("outcome=backoff", lines[1])


if __name__ == "__main__":
    unittest.main()
