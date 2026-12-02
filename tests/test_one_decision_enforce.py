"""The one decision owns live pane selection; the guarded mover owns execution."""

from dataclasses import replace
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "daemon"))
import subswitchd as d
from claude_moves import AccountState, Decision, MovePolicy, PaneFacts, decide_claude_pane
from tests import test_weekly_wall_moves_1110 as weekly_wall
from tests.test_weekly_wall_moves_1110 import IDLE, NATIVE_WAIT


UUID = "123e4567-b68c-4ce8-803c-1ce8a1cf4809"
NOW = 1_800_000_000.0


class OneDecisionEnforce(unittest.TestCase):
    def setUp(self):
        self.log = Mock()
        self.state = d.default_state()
        self.config = {"homes": ["source", "peer", "other"]}
        self.accounts = {
            "source": AccountState("source", usable=False, scope="account",
                                   blocked_until=NOW + 7200, headroom=0),
            "peer": AccountState("peer", usable=True, scope="account", headroom=60),
            "other": AccountState("other", usable=True, scope="account", headroom=80),
        }
        self.pane = PaneFacts("%1", "source", model="claude-opus-5-5",
                              status="idle")
        self.entry = {"pane": "%1", "home": "source", "sessionId": UUID,
                      "screenCapture": "❯ \n  Opus 5.5", "model": "claude-opus-5-5",
                      "cwd": "/tmp", "agentPid": "77", "pid": "77"}
        self.snapshot = d.ProviderSnapshot("claude", "", tuple())

    def run_decision(self, pane=None, accounts=None, entry=None, *, move=True,
                     source_reset=False):
        decision = decide_claude_pane(pane or self.pane, accounts or self.accounts,
                                      MovePolicy(NOW))
        calls = []

        def primitive(hit, session_id, target, *_args, **kwargs):
            calls.append((hit, session_id, target, kwargs))
            return move(hit, session_id, target) if callable(move) else move

        with patch.object(d, "_start_claude_inplace_move", side_effect=primitive), \
             patch.object(d, "_claude_target_reserved", return_value=False), \
             patch.object(d, "_claude_automatic_replacement_home_ready", return_value=(True, "ok")), \
             patch.object(d, "_claude_permission_settings_match", return_value=True), \
             patch.object(d, "_claude_home_login_dead", return_value=False), \
             patch.object(d, "resolve_claude_homes", side_effect=lambda config: config["homes"]), \
             patch.object(d, "claude_account_state", side_effect=lambda _s, _p, _c, home, _now,
                          model="": d.ClaudeAccountState(
                 home != "source" or ("fable" in (pane or self.pane).model and
                                      model == "claude-opus-5-5"),
                 NOW + 7200 if home == "source" and (source_reset or
                                                     model != "claude-opus-5-5") else None,
                 "account", "api")):
            result = d._execute_one_decision_moves(
                [entry or self.entry], {"%1": decision}, self.config, self.snapshot,
                self.state, NOW, self.log, lambda: {}, d.time.monotonic())
        return decision, calls, result

    def test_stuck_dialog_uses_guarded_primitive(self):
        pane = replace(self.pane, last_rejected=True, dialog="usage-limit")
        entry = dict(self.entry, screenCapture="usage dialog", wallStatus="weekly")
        decision, calls, moved = self.run_decision(pane, entry=entry)
        self.assertEqual(("move", "stuck"), (decision.action, decision.kind))
        self.assertEqual(1, len(calls))
        self.assertEqual("usage dialog", calls[0][0]["screenCapture"])
        self.assertEqual(["%1->%1@other"], moved)

    def test_dialog_carries_structured_reset_into_post_escape_cutover(self):
        pane = replace(self.pane, last_rejected=True, dialog="usage-limit")
        capture = weekly_wall.UsageDialogHidesThePermission.DIALOG
        wall = d._claude_wall_match(capture)
        self.assertIsNotNone(wall)
        entry = dict(self.entry, screenCapture=capture, wallStatus=wall.banner,
                     wallKind=wall.kind)
        _, calls, moved = self.run_decision(
            pane, entry=entry, source_reset=True)
        self.assertEqual(["%1->%1@other"], moved)
        self.assertEqual(NOW + 7200, calls[0][0]["usageWallResetAt"])

    def test_stuck_one_line_draft_stays_untouched(self):
        pane = replace(self.pane, last_rejected=True, draft="draft")
        decision, calls, _ = self.run_decision(pane)
        self.assertEqual(("refuse", "working-or-draft"),
                         (decision.action, decision.reason))
        self.assertEqual([], calls)

    def test_scan_quiet_prompt_proves_idle_when_process_receipt_is_unknown(self):
        entry = dict(self.entry, screenCapture="", agentPid="77", resumeInventory={
            "77": {"sessionRecord": {"pid": 77, "status": "unknown"}}})
        def account(_s, _p, _c, home, *_):
            return d.ClaudeAccountState(home != "source",
                NOW + 7200 if home == "source" else None, "account", "api")
        def windows(_snapshot, _config, home, _now):
            return {"sevenday": d.Window("sevenday", 100 if home == "source" else 20,
                                          d.WindowKind.WEEKLY, NOW + 7200)}
        with patch.object(d, "resolve_claude_homes", return_value=self.config["homes"]), \
             patch.object(d, "_lifecycle_active_owners", return_value=set()), \
             patch.object(d, "claude_account_state", side_effect=account), \
             patch.object(d, "_claude_fresh_slot_windows", side_effect=windows), \
             patch.object(d, "_claude_automatic_replacement_home_ready", return_value=(True, "ok")), \
             patch.object(d, "_claude_permission_settings_match", return_value=True), \
             patch.object(d, "_claude_home_login_dead", return_value=False):
            unknown = d._one_decision_shadow([entry], self.snapshot, self.config,
                                             self.state, NOW)["%1"]
            proved = d._one_decision_shadow([dict(entry, screenCapture=IDLE)],
                                            self.snapshot, self.config, self.state, NOW)["%1"]
        self.assertEqual(("stay", "idle-unproven"), (unknown.action, unknown.reason))
        self.assertEqual(("move", "idle"), (proved.action, proved.kind))

    def test_current_identity_wall_latch_reaches_lifecycle_decision(self):
        source, target = "/tmp/one-decision-source", "/tmp/one-decision-target"
        self.state.setdefault("claudeLaneBindings", {})[source] = {"digest": "a" * 64}
        self.state["providers"]["claude"]["walled"][source] = {
            "accountDigest": "a" * 64, "resetAt": NOW + 7200, "wallKind": "usage"}
        entry = dict(self.entry, home=source, session="customer-a",
                     screenCapture=IDLE, resumeInventory={"77": {
                         "sessionRecord": {"pid": 77, "status": "idle"}}})
        def account(_s, _p, _c, home, *_):
            return d.ClaudeAccountState(True if home == target else None,
                                         None, "account", "api")
        def windows(_snapshot, _config, home, _now):
            return {"sevenday": d.Window("sevenday", 20, d.WindowKind.WEEKLY,
                                          NOW + 7200)} if home == target else {}
        with patch.object(d, "resolve_claude_homes", return_value=[source, target]), \
             patch.object(d, "_lifecycle_active_owners", return_value={"customer-a"}), \
             patch.object(d, "claude_account_state", side_effect=account), \
             patch.object(d, "_claude_fresh_slot_windows", side_effect=windows), \
             patch.object(d, "_claude_automatic_replacement_home_ready", return_value=(True, "ok")), \
             patch.object(d, "_claude_permission_settings_match", return_value=True), \
             patch.object(d, "_claude_home_login_dead", return_value=False):
            move = d._one_decision_shadow([entry], self.snapshot, self.config,
                                          self.state, NOW)["%1"]
            self.state["claudeLaneBindings"][source]["digest"] = "b" * 64
            stay = d._one_decision_shadow([entry], self.snapshot, self.config,
                                          self.state, NOW)["%1"]
        self.assertEqual(("move", "idle", target),
                         (move.action, move.kind, move.target_home))
        self.assertEqual(("stay", "lifecycle-owned"), (stay.action, stay.reason))

    def test_idle_exhausted_without_banner_is_silent_move(self):
        decision, calls, _ = self.run_decision()
        self.assertEqual("idle", decision.kind)
        self.assertTrue(calls[0][0]["rebalance"])
        self.assertFalse(calls[0][0]["unmanagedEvacuation"])
        self.assertNotIn("wallStatus", calls[0][0])

    def test_unmanaged_home_evacuates(self):
        accounts = dict(self.accounts, source=replace(self.accounts["source"], managed=False))
        decision, calls, _ = self.run_decision(accounts=accounts)
        self.assertEqual("evacuate", decision.reason)
        # A managed exhausted source is silent; an unmanaged source carries a handoff.
        self.config["homes"] = ["peer", "other"]
        _, calls, _ = self.run_decision(accounts=accounts)
        self.assertTrue(calls[0][0]["unmanagedEvacuation"])

    def test_login_dead_stuck_uses_evacuation_handoff(self):
        pane = replace(self.pane, last_rejected=True)
        with patch.object(d, "claude_account_state", side_effect=lambda _s, _p, _c, home, *_:
             d.ClaudeAccountState(home != "source", None,
                                  "login" if home == "source" else "account", "api")), \
             patch.object(d, "_start_claude_inplace_move", return_value=True) as start, \
             patch.object(d, "_claude_target_reserved", return_value=False), \
             patch.object(d, "_claude_automatic_replacement_home_ready", return_value=(True, "ok")), \
             patch.object(d, "_claude_permission_settings_match", return_value=True), \
             patch.object(d, "_claude_home_login_dead", return_value=False), \
             patch.object(d, "resolve_claude_homes", return_value=self.config["homes"]):
            decision = decide_claude_pane(pane, self.accounts, MovePolicy(NOW))
            d._execute_one_decision_moves([self.entry], {"%1": decision},
                self.config, self.snapshot, self.state, NOW, self.log,
                lambda: {}, d.time.monotonic())
        self.assertTrue(start.call_args.args[0]["unmanagedEvacuation"])
        self.assertTrue(start.call_args.args[0]["rebalance"])

    def test_model_scoped_switch_stays_on_source_home(self):
        accounts = dict(self.accounts, source=replace(
            self.accounts["source"], scope="model:fable", switch_model_usable=True))
        pane = replace(self.pane, model="claude-fable-5-2", last_rejected=True)
        decision, calls, _ = self.run_decision(pane, accounts)
        self.assertEqual("switch_model", decision.action)
        self.assertEqual("source", calls[0][2])
        self.assertEqual("claude-opus-5-5", calls[0][0]["modelOverride"])

    def test_model_switch_rechecks_same_home_opus_capacity(self):
        accounts = dict(self.accounts, source=replace(
            self.accounts["source"], scope="model:fable", switch_model_usable=True))
        decision = decide_claude_pane(replace(self.pane, model="claude-fable-5-2",
                                               last_rejected=True), accounts, MovePolicy(NOW))
        with patch.object(d, "_start_claude_inplace_move") as start, \
             patch.object(d, "_claude_home_login_dead", return_value=False), \
             patch.object(d, "claude_account_state", return_value=d.ClaudeAccountState(
                 False, NOW + 7200, "model:fable", "api")):
            moved = d._execute_one_decision_moves([self.entry], {"%1": decision},
                self.config, self.snapshot, self.state, NOW, self.log,
                lambda: {}, d.time.monotonic())
        self.assertEqual([], moved)
        start.assert_not_called()
        self.assertEqual(1, self.state["operationalCounters"][
            "one_decision_enforced_failures"])

    def test_lifecycle_owned_idle_stays(self):
        decision, calls, moved = self.run_decision(replace(
            self.pane, lifecycle_owned=True),
            dict(self.accounts, source=replace(self.accounts["source"], managed=False,
                                               usable=None)))
        self.assertEqual(("stay", "lifecycle-owned"), (decision.action, decision.reason))
        self.assertEqual(([], []), (calls, moved))

    def test_busy_pane_refuses_evacuation(self):
        decision, calls, _ = self.run_decision(replace(self.pane, status="busy"))
        self.assertEqual(("refuse", "working-or-draft"),
                         (decision.action, decision.reason))
        self.assertEqual([], calls)

    def test_no_target_stays(self):
        accounts = dict(self.accounts, peer=replace(self.accounts["peer"], usable=False),
                        other=replace(self.accounts["other"], usable=False))
        decision, calls, _ = self.run_decision(accounts=accounts)
        self.assertEqual(("stay", "no-target"), (decision.action, decision.reason))
        self.assertEqual([], calls)

    def test_failed_target_is_avoided_next_tick_then_expires(self):
        first, calls, _ = self.run_decision(replace(self.pane, last_rejected=True), move=False)
        self.assertEqual("other", first.target_home)
        self.assertEqual(1, len(calls))
        self.state["claudeReplacementReservations"]["attempt"] = {
            "sessionId": UUID, "targetHome": "other", "reservedAt": NOW,
            "status": "inplace-fallback-completed", "sourceUntouched": False}
        recent = d._one_decision_recent_failed_targets(self.state, UUID, NOW + 60)
        self.assertEqual(("other",), recent)
        next_pane = replace(self.pane, last_rejected=True, recent_failed_targets=recent)
        second, calls, _ = self.run_decision(next_pane)
        self.assertEqual("peer", second.target_home)
        self.assertEqual("peer", calls[0][2])
        self.assertEqual((), d._one_decision_recent_failed_targets(
            self.state, UUID, NOW + 86400))

    def test_first_turn_history_pending_does_not_back_off_next_scan(self):
        attempts = []

        def first_attempt(_hit, _session_id, target):
            attempts.append(target)
            self.state["claudePanes"]["%1"]["resumeDeferredReason"] = (
                "source-session-history-pending")
            return False

        _, calls, moved = self.run_decision(
            replace(self.pane, last_rejected=True), move=first_attempt)
        self.assertEqual((1, []), (len(calls), moved))
        self.assertNotIn("oneDecisionDecline", self.state["claudePanes"]["%1"])
        _, calls, moved = self.run_decision(
            replace(self.pane, last_rejected=True))
        self.assertEqual((1, ["%1->%1@other"]), (len(calls), moved))


    def test_every_stuck_pane_serves_oldest_then_idle_gets_its_own_deadline(self):
        # r22 (2026-11-17): stuck panes have no per-tick cap; all seven go
        # before the idle pane (was: six, then %1 waited a tick).
        entries = []
        decisions = {}
        for index in range(1, 9):
            pane = f"%{index}"
            session_id = f"96131a44-1180-4b5c-a447-{index:012d}"
            entries.append(dict(self.entry, pane=pane, sessionId=session_id))
            decisions[pane] = Decision("move", "stuck" if index <= 7 else "evacuate",
                                        "other", "stuck" if index <= 7 else "idle")
            self.state["claudePanes"][pane] = {"wallHitAt": NOW - index}
        calls = []
        with patch.object(d, "_start_claude_inplace_move",
                          side_effect=lambda hit, *_a, **_k: calls.append(hit["pane"]) or True), \
             patch.object(d, "_claude_target_reserved", return_value=False), \
             patch.object(d, "_claude_automatic_replacement_home_ready", return_value=(True, "ok")), \
             patch.object(d, "_claude_permission_settings_match", return_value=True), \
             patch.object(d, "_claude_home_login_dead", return_value=False), \
             patch.object(d, "resolve_claude_homes", return_value=self.config["homes"]), \
             patch.object(d, "claude_account_state", side_effect=lambda _s, _p, _c, home, *_:
                 d.ClaudeAccountState(home != "source", NOW + 7200 if home == "source"
                                      else None, "account", "api")), \
             patch.object(d.time, "monotonic", return_value=141.0):
            d._execute_one_decision_moves(entries, decisions, self.config,
                self.snapshot, self.state, NOW, self.log, lambda: {}, 100.0)
        self.assertEqual(["%7", "%6", "%5", "%4", "%3", "%2", "%1", "%8"], calls)

    def test_slow_scan_still_starts_idle_phase_after_stuck_attempts(self):
        entries = [dict(self.entry, pane="%1", wallStatus="usage"),
                   dict(self.entry, pane="%2", sessionId="123e4567-3864-4da3-891d-7621bfc72451")]
        decisions = {"%1": Decision("move", "stuck", "other", "stuck"),
                     "%2": Decision("move", "evacuate", "other", "idle")}
        calls = []
        clock = [145.0]  # scan consumed 45 seconds before the move phase
        def move(hit, *_args, **_kwargs):
            calls.append(hit["pane"])
            clock[0] += 5.0
            return True
        with patch.object(d, "_start_claude_inplace_move", side_effect=move), \
             patch.object(d, "_claude_target_reserved", return_value=False), \
             patch.object(d, "_claude_automatic_replacement_home_ready", return_value=(True, "ok")), \
             patch.object(d, "_claude_permission_settings_match", return_value=True), \
             patch.object(d, "_claude_home_login_dead", return_value=False), \
             patch.object(d, "claude_account_state", return_value=d.ClaudeAccountState(True, None, "account", "api")), \
             patch.object(d.time, "monotonic", side_effect=lambda: clock[0]):
            d._execute_one_decision_moves(entries, decisions, self.config,
                self.snapshot, self.state, NOW, self.log, lambda: {}, 100.0)
        self.assertEqual(["%1", "%2"], calls)

    def test_protected_idle_and_fresh_wall_share_a_target_across_ticks(self):
        """A running shell must not use the wall pane's first-tick chance."""
        shell = IDLE.replace("  ⏵⏵ bypass permissions on (shift+tab to cycle)",
                             "  ⏵⏵ bypass permissions on · 1 shell")
        self.assertTrue(d.claude_footer_background_work(shell, legacy=d))
        old = dict(self.entry, pane="%10", home="old", sessionId=UUID,
                   screenCapture=shell, backgroundWork=True)
        wall = dict(self.entry, pane="%11", home="walled",
                    sessionId="123e4567-6f73-4c3f-8000-ea174bc531ca",
                    screenCapture=NATIVE_WAIT, wallStatus="usage",
                    nativeWait=True, agentStartEpoch=NOW - 100)
        self.config["homes"] = ["old", "walled", "peer"]
        self.state.setdefault("claudeLaneBindings", {})["walled"] = {"digest": "a" * 64}
        self.state["providers"]["claude"]["walled"]["walled"] = {
            "accountDigest": "a" * 64, "wallKind": "usage", "resetAt": NOW + 7200}
        inventory = {"77": {"sessionRecord": {"pid": 77, "status": "idle"}}}
        old["resumeInventory"] = wall["resumeInventory"] = inventory
        moves = []
        def account(_s, _p, _c, home, *_):
            # The wall is fresher than the provider's still-usable read.
            return d.ClaudeAccountState(home != "old", NOW + 7200 if home == "old"
                                        else None, "account", "api")
        def windows(_s, _c, home, _n):
            return {"sevenday": d.Window("sevenday", 20 if home == "peer" else 100,
                                         d.WindowKind.WEEKLY, NOW + 7200)}
        with patch.object(d, "resolve_claude_homes", return_value=self.config["homes"]), \
             patch.object(d, "_lifecycle_active_owners", return_value=set()), \
             patch.object(d, "claude_account_state", side_effect=account), \
             patch.object(d, "_claude_fresh_slot_windows", side_effect=windows), \
             patch.object(d, "_claude_automatic_replacement_home_ready", return_value=(True, "ok")), \
             patch.object(d, "_claude_permission_settings_match", return_value=True), \
             patch.object(d, "_claude_home_login_dead", return_value=False), \
             patch.object(d, "_claude_target_reserved", return_value=False), \
             patch.object(d, "_start_claude_inplace_move",
                          side_effect=lambda hit, *_a, **_k: moves.append(hit["pane"]) or True):
            for tick in range(3):
                at = NOW + tick * 60
                decisions = d._one_decision_shadow([old, wall], self.snapshot,
                                                   self.config, self.state, at)
                self.assertEqual(("stay", "background-active"),
                                 (decisions["%10"].action, decisions["%10"].reason))
                self.assertEqual(("move", "stuck"),
                                 (decisions["%11"].action, decisions["%11"].kind))
                d._execute_one_decision_moves([old, wall], decisions, self.config,
                    self.snapshot, self.state, at, self.log, lambda: {},
                    d.time.monotonic())
            old.update(screenCapture=IDLE, backgroundWork=False)
            decision = d._one_decision_shadow([old], self.snapshot, self.config,
                                              self.state, NOW + 180)["%10"]
            self.assertEqual(("move", "idle"), (decision.action, decision.kind))
            d._execute_one_decision_moves([old], {"%10": decision}, self.config,
                self.snapshot, self.state, NOW + 180, self.log, lambda: {},
                d.time.monotonic())
        self.assertEqual(["%11"] * 3 + ["%10"], moves)
        self.assertEqual(0, self.state["operationalCounters"]["one_decision_enforced_failures"])

    def test_walled_nonmove_decision_logged_once_until_it_changes(self):
        entry = dict(self.entry, wallStatus="usage")
        decisions = [Decision("stay", "no-target"),
                     Decision("stay", "no-target"),
                     Decision("refuse", "background-active")]
        for offset, decision in enumerate(decisions):
            d._execute_one_decision_moves([entry], {"%1": decision}, self.config,
                self.snapshot, self.state, NOW + offset * 60, self.log,
                lambda: {}, d.time.monotonic())
        lines = [call.args[0] for call in self.log.write.call_args_list
                 if "one-decision enforce pane=%1 decision=" in call.args[0]]
        self.assertEqual(2, len(lines))
        self.assertIn("decision=stay reason=no-target", lines[0])
        self.assertIn("decision=refuse reason=background-active", lines[1])

    def test_decline_does_not_consume_other_pane_and_backs_off(self):
        second = dict(self.entry, pane="%2",
                      sessionId="123e4567-6f73-4c3f-8000-ea174bc531ca")
        entries = [self.entry, second]
        decisions = {pane: Decision("move", "stuck", "other", "stuck")
                     for pane in ("%1", "%2")}
        calls = []
        def primitive(hit, *_args, **_kwargs):
            calls.append(hit["pane"])
            return hit["pane"] == "%2"
        with patch.object(d, "_start_claude_inplace_move", side_effect=primitive), \
             patch.object(d, "_claude_target_reserved", return_value=False), \
             patch.object(d, "_claude_automatic_replacement_home_ready", return_value=(True, "ok")), \
             patch.object(d, "_claude_permission_settings_match", return_value=True), \
             patch.object(d, "_claude_home_login_dead", return_value=False), \
             patch.object(d, "resolve_claude_homes", return_value=self.config["homes"]), \
             patch.object(d, "claude_account_state", return_value=d.ClaudeAccountState(
                 True, None, "account", "api")):
            for at in (NOW, NOW + 60, NOW + 121):
                d._execute_one_decision_moves(entries, decisions, self.config,
                    self.snapshot, self.state, at, self.log, lambda: {},
                    d.time.monotonic())
        self.assertEqual(["%1", "%2", "%1", "%2", "%1", "%2"], calls)
        self.assertEqual(3, self.state["operationalCounters"]["one_decision_enforced_failures"])

    def test_six_declines_or_one_exception_do_not_hide_later_stuck_pane(self):
        entries = [dict(self.entry, pane=f"%{index}",
                        sessionId=f"96131a44-1180-4b5c-a447-{index:012d}",
                        wallStatus="usage") for index in range(1, 8)]
        decisions = {entry["pane"]: Decision("move", "stuck", "other", "stuck")
                     for entry in entries}
        for fail_with_exception in (False, True):
            with self.subTest(exception=fail_with_exception):
                state = d.default_state()
                calls = []
                def primitive(hit, *_args, **_kwargs):
                    calls.append(hit["pane"])
                    if fail_with_exception and hit["pane"] == "%1":
                        raise RuntimeError("synthetic decline")
                    return hit["pane"] == "%7"
                with patch.object(d, "_start_claude_inplace_move", side_effect=primitive), \
                     patch.object(d, "_claude_target_reserved", return_value=False), \
                     patch.object(d, "_claude_automatic_replacement_home_ready", return_value=(True, "ok")), \
                     patch.object(d, "_claude_permission_settings_match", return_value=True), \
                     patch.object(d, "_claude_home_login_dead", return_value=False), \
                     patch.object(d, "resolve_claude_homes", return_value=self.config["homes"]), \
                     patch.object(d, "claude_account_state", return_value=d.ClaudeAccountState(
                         True, None, "account", "api")):
                    moved = d._execute_one_decision_moves(entries, decisions, self.config,
                        self.snapshot, state, NOW, self.log, lambda: {},
                        d.time.monotonic())
                self.assertEqual([f"%{index}" for index in range(1, 8)], calls)
                self.assertEqual(["%7->%7@other"], moved)
                self.assertEqual(6, state["operationalCounters"]["one_decision_enforced_failures"])

    def test_decline_and_disposition_survive_state_reload(self):
        entry = dict(self.entry, wallStatus="usage")
        decision = Decision("move", "stuck", "other", "stuck")
        calls = []
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(d, "STATE_PATH", Path(directory) / "state.json"), \
             patch.object(d, "acquire_control_lock", return_value=object()), \
             patch.object(d, "release_control_lock"), \
             patch.object(d, "_start_claude_inplace_move",
                          side_effect=lambda *_a, **_k: calls.append(1) or False), \
             patch.object(d, "_claude_target_reserved", return_value=False), \
             patch.object(d, "_claude_automatic_replacement_home_ready", return_value=(True, "ok")), \
             patch.object(d, "_claude_permission_settings_match", return_value=True), \
             patch.object(d, "_claude_home_login_dead", return_value=False), \
             patch.object(d, "resolve_claude_homes", return_value=self.config["homes"]), \
             patch.object(d, "claude_account_state", return_value=d.ClaudeAccountState(
                 True, None, "account", "api")):
            d._execute_one_decision_moves([entry], {"%1": decision}, self.config,
                self.snapshot, self.state, NOW, self.log, lambda: {}, d.time.monotonic())
            d._persist_one_decision_counters(self.state)
            reloaded = d.merge_state(json.loads(d.STATE_PATH.read_text()))
            d._execute_one_decision_moves([entry], {"%1": decision}, self.config,
                self.snapshot, reloaded, NOW + 60, self.log, lambda: {}, d.time.monotonic())
        self.assertEqual([1, 1], calls)
        self.assertEqual(2, reloaded["operationalCounters"]["one_decision_enforced_failures"])
        dispositions = [call.args[0] for call in self.log.write.call_args_list
                        if "one-decision enforce pane=%1 decision=" in call.args[0]]
        self.assertEqual(1, len(dispositions))
        self.assertIn("outcome=move-declined", dispositions[0])

    def test_missing_identity_decline_is_counted_once_during_backoff(self):
        entry = dict(self.entry, sessionId="unknown", wallStatus="usage")
        decision = Decision("move", "stuck", "other", "stuck")
        for at in (NOW, NOW + 60):
            d._execute_one_decision_moves([entry], {"%1": decision}, self.config,
                self.snapshot, self.state, at, self.log, lambda: {},
                d.time.monotonic())
        self.assertEqual(1, self.state["operationalCounters"]["one_decision_enforced_failures"])
        dispositions = [call.args[0] for call in self.log.write.call_args_list
                        if "one-decision enforce pane=%1 decision=" in call.args[0]]
        self.assertEqual(2, len(dispositions))
        self.assertIn("outcome=missing-identity", dispositions[0])
        self.assertIn("outcome=backoff", dispositions[1])

    def test_decline_does_not_borrow_another_sessions_deferred_reason(self):
        self.state["claudePanes"]["%1"] = {
            "rebalanceDeferredSessionId": "previous-session",
            "rebalanceDeferredReason": "source-argv-unrecoverable",
        }
        decision, calls, moved = self.run_decision(move=False)
        self.assertEqual(("move", 1, []), (decision.action, len(calls), moved))
        lines = [call.args[0] for call in self.log.write.call_args_list
                 if "one-decision enforce pane=%1 decision=" in call.args[0]]
        self.assertEqual(1, len(lines))
        self.assertIn("outcome=move-declined", lines[0])

    def test_failed_launch_verification_restores_source_session(self):
        reservation = {
            "status": "inplace-launch-dispatched", "originalPaneId": "%1",
            "sessionId": UUID, "targetHome": "other", "reservedAt": NOW - 300,
            "launchDispatchedAt": NOW - 200, "launchRetriedAt": NOW - 190,
            "inplaceSourceHit": dict(self.entry), "inplaceFallbackCommand":
                "env CLAUDE_CONFIG_DIR=source claude --resume " + UUID,
            "inplaceCwd": "/tmp", "fallbackAttempts": 0,
        }
        self.state["claudeReplacementReservations"]["attempt"] = reservation
        with patch.object(d, "_verify_claude_replacement", return_value=(False, "target exited")), \
             patch.object(d, "_claude_inplace_placeholder", return_value=False), \
             patch.object(d, "_claude_source_process_exited", return_value=True), \
             patch.object(d, "_live_claude_processes_with_uuid", return_value=[]), \
             patch.object(d, "_claude_launch_binary_ready", return_value=True), \
             patch.object(d, "_persist_claude_replacement_reservations"), \
             patch.object(d, "run_command", side_effect=[
                 (0, "%1\t42\t1", ""), (0, "", "")]) as run:
            d.reconcile_claude_replacement_reservations(
                self.state, self.log, NOW, inventory_source=lambda: {})
        self.assertEqual("inplace-fallback-dispatched", reservation["status"])
        self.assertIn("CLAUDE_CONFIG_DIR=source", str(run.call_args_list[-1].args[0]))
        with patch.object(d, "_claude_inplace_placeholder", return_value=False), \
             patch.object(d, "_live_claude_processes_with_uuid", return_value=["99"]), \
             patch.object(d, "_inventory_claude_process_argv",
                          return_value=(("claude",), "source")), \
             patch.object(d, "_persist_claude_replacement_reservations"):
            d.reconcile_claude_replacement_reservations(
                self.state, self.log, NOW + 1, inventory_source=lambda: {})
        self.assertEqual("inplace-fallback-completed", reservation["status"])
        self.assertEqual(("other",), d._one_decision_recent_failed_targets(
            self.state, UUID, NOW + 1))


if __name__ == "__main__":
    unittest.main()
