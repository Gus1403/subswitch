"""Regressions from the 2026-11-17 weekly wall on .claude-13 (r22).

Four panes (%4699, %4893, %5, %8) sat on the native wait for a Nov 23 reset
with 1-3 background shells. The one decision kept them `background-active`
after .claude-3 became usable; after Esc the wait's scrollback read as an
unsafe dialog; %5 also showed the non-modal feedback panel; the stuck panes
drained six per tick; and the king got its own stuck line every minute.
"""

from dataclasses import replace
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "daemon"))
import subswitchd as d
from claude_moves import AccountState, Decision, MovePolicy, PaneFacts, decide_claude_pane
from tests.fixture_claude_launcher import assume_claude_launcher
from tests.test_weekly_wall_moves_1110 import FOOTER, IDLE, NATIVE_WAIT, RULE


NOW = 1_800_000_000.0
FAR_RESET = NOW + 6 * 86400  # "limit resets Nov 23": days away
NEAR_RESET = NOW + 600
UUID = "123e4567-b189-4abb-8c0b-6fe748d1d958"
DIGEST = "c" * 64
PERMISSION = "  ⏵⏵ bypass permissions on (shift+tab to cycle)\n"
SHELLS = "  ⏵⏵ bypass permissions on · 3 shells · ← for agents\n"

# The native wait (live %3332 shape) with the footer's background badge.
WAIT_SHELLS = NATIVE_WAIT.replace(PERMISSION, SHELLS)
_WAIT_ROWS = ("  ⚠ Usage limit reached · limit resets Nov 14, 12pm\n"
              "    Continuing automatically at Nov 14, 12pm · esc to cancel · /usage-credits\n"
              "    to continue now\n")
assert _WAIT_ROWS in WAIT_SHELLS
# After Esc: the wait text is gone, the footer names the cancellation, and the
# /rate-limit-options reply ("Press esc to cancel the wait.") stays in scrollback.
CANCELLED = NATIVE_WAIT.replace(
    _WAIT_ROWS, "  Automatic continue cancelled · /rate-limit-options to re-arm\n")
CANCELLED_SHELLS = CANCELLED.replace(PERMISSION, SHELLS)
# Claude Code's non-modal feedback panel (live 2026-09-16 shape, %5's
# "+3 more queued" row) above the usable empty prompt.
FEEDBACK = (
    "╭" + "─" * 70 + "╮\n"
    "│ ✻ Bug report drafted: Background tasks killed as \"low on memory\"     │\n"
    "│ │ - What happened: Seven background Bash tasks were killed twice…    │\n"
    "│ 1 to review · 2 to send · 0 to dismiss · +3 more queued              │\n"
    "╰" + "─" * 70 + "╯\n\n")


def with_feedback(capture):
    editor = RULE + "\n❯ \n"
    index = capture.rindex(editor)
    return capture[:index] + FEEDBACK + capture[index:]


class Adapter(unittest.TestCase):
    """The scan's entry through the real one-decision adapter."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.source = str(Path(self.tmp.name) / "claude-13")
        self.peer = str(Path(self.tmp.name) / "claude-3")
        self.config = {"homes": [self.source, self.peer]}
        self.snapshot = d.ProviderSnapshot("claude", "", tuple())

    def entry(self, capture, *, reset=FAR_RESET, **fields):
        wall = d._claude_wall_match(capture)
        entry = {"pane": "%4699", "home": self.source, "sessionId": UUID,
                 "screenCapture": capture, "model": "claude-opus-5-5",
                 "cwd": "/work", "agentPid": "77", "pid": "70",
                 "agentStartEpoch": NOW - 3600, "session": "prog-example",
                 "backgroundWork": d.claude_footer_background_work(capture, legacy=d),
                 "resumeInventory": {"77": {"sessionRecord": {"pid": 77, "status": "idle"}}}}
        if wall is not None:
            entry.update(wallStatus=wall.banner, wallKind=wall.kind, resetsAt=reset,
                         nativeWait=d._claude_usage_limit_waiting(capture))
        entry.update(fields)
        return entry

    def decide(self, entry, *, latch_reset=FAR_RESET, source_read=None):
        state = d.default_state()
        state["claudeLaneBindings"] = {self.source: {"digest": DIGEST}}
        if latch_reset is not None:
            state["providers"]["claude"]["walled"][self.source] = {
                "accountDigest": DIGEST, "wallKind": "usage", "resetAt": latch_reset}

        def account(_s, _p, _c, home, *_):
            if home == self.source:
                # 13:46Z: "wall decided by screen fallback ... no-fresh-usage-read".
                return source_read or d.ClaudeAccountState(None, None, "", "no-fresh-usage-read")
            return d.ClaudeAccountState(True, None, "account", "api")

        def windows(_s, _c, home, _n):
            return {"sevenday": d.Window("sevenday", 100 if home == self.source else 20,
                                         d.WindowKind.WEEKLY, FAR_RESET)}
        with patch.object(d, "resolve_claude_homes", return_value=self.config["homes"]), \
             patch.object(d, "_lifecycle_active_owners", return_value=set()), \
             patch.object(d, "claude_account_state", side_effect=account), \
             patch.object(d, "_claude_fresh_slot_windows", side_effect=windows), \
             patch.object(d, "_claude_automatic_replacement_home_ready", return_value=(True, "ok")), \
             patch.object(d, "_claude_permission_settings_match", return_value=True), \
             patch.object(d, "_claude_home_login_dead", return_value=False), \
             patch.object(d, "_claude_target_reserved", return_value=False):
            return d._one_decision_shadow([entry], self.snapshot, self.config, state, NOW)["%4699"]

    # 1. Walled panes move with their background work.
    def test_native_wait_with_shells_and_far_reset_moves(self):
        self.assertTrue(d._claude_usage_limit_waiting(WAIT_SHELLS))
        self.assertTrue(d.claude_footer_background_work(WAIT_SHELLS, legacy=d))
        decision = self.decide(self.entry(WAIT_SHELLS))
        self.assertEqual(("move", "stuck", self.peer),
                         (decision.action, decision.kind, decision.target_home))
        self.assertTrue(decision.handoff)
        self.assertTrue(getattr(decision, "stop_background", False))

    def test_wall_reset_read_from_the_screen_when_no_latch(self):
        decision = self.decide(self.entry(WAIT_SHELLS), latch_reset=None)
        self.assertEqual(("move", "stuck"), (decision.action, decision.kind))

    def test_wall_resetting_within_thirty_minutes_keeps_its_background(self):
        decision = self.decide(self.entry(WAIT_SHELLS, reset=NEAR_RESET),
                               latch_reset=NEAR_RESET)
        self.assertEqual(("stay", "background-active"), (decision.action, decision.reason))

    def test_pane_not_at_a_wall_keeps_background_protection(self):
        shell_idle = IDLE.replace(PERMISSION, SHELLS)
        decision = self.decide(self.entry(shell_idle))
        self.assertEqual(("stay", "background-active"), (decision.action, decision.reason))

    # 2. The feedback panel is not a dialog.
    def test_feedback_panel_above_empty_prompt_is_not_a_dialog(self):
        for name, capture in (("wait", with_feedback(WAIT_SHELLS)),
                              ("cancelled", with_feedback(CANCELLED_SHELLS)),
                              ("idle", with_feedback(IDLE))):
            with self.subTest(screen=name):
                self.assertIn("+3 more queued", capture)
                decision = self.decide(self.entry(capture))
                self.assertNotEqual("unsafe-dialog", decision.reason)
                self.assertEqual("move", decision.action)

    # 3. The Esc-cancelled wait on an exhausted account is walled.
    def test_cancelled_wait_on_exhausted_account_is_walled(self):
        self.assertIsNone(d._claude_wall_match(CANCELLED))
        self.assertTrue(d._claude_cancelled_wait_current(CANCELLED))
        for name, capture in (("quiet", CANCELLED), ("shells", CANCELLED_SHELLS)):
            with self.subTest(screen=name):
                decision = self.decide(self.entry(capture))
                self.assertEqual(("move", "stuck"), (decision.action, decision.kind))
                self.assertEqual(name == "shells",
                                 getattr(decision, "stop_background", False))

    def test_cancelled_wait_on_usable_account_is_not_walled(self):
        decision = self.decide(self.entry(CANCELLED_SHELLS), latch_reset=None,
                               source_read=d.ClaudeAccountState(True, None, "account", "api"))
        self.assertEqual(("stay", "background-active"), (decision.action, decision.reason))

    def test_cancel_notice_under_a_later_turn_is_history(self):
        later = CANCELLED.replace(
            "  Automatic continue cancelled · /rate-limit-options to re-arm\n", "").replace(
            RULE + "\n❯ \n" + RULE,
            "● Automatic continue cancelled · /rate-limit-options to re-arm\n\n"
            "❯ continue\n\n● Working on it.\n\n" + RULE + "\n❯ \n" + RULE)
        self.assertFalse(d._claude_cancelled_wait_current(later))


class Policy(unittest.TestCase):
    def accounts(self, reset=FAR_RESET):
        return {"source": AccountState("source", usable=False, scope="account",
                                       blocked_until=reset, headroom=0),
                "peer": AccountState("peer", usable=True, scope="account", headroom=70)}

    def test_wall_wait_with_background_moves_and_stops_it(self):
        pane = PaneFacts("%8", "source", status="idle", background_work=True,
                         cannot_work=True, wall_wait=True)
        decision = decide_claude_pane(pane, self.accounts(), MovePolicy(NOW))
        self.assertEqual(("move", "peer", True),
                         (decision.action, decision.target_home, decision.stop_background))
        near = decide_claude_pane(pane, self.accounts(NEAR_RESET), MovePolicy(NOW))
        self.assertEqual(("stay", "background-active"), (near.action, near.reason))
        unknown = decide_claude_pane(pane, self.accounts(None), MovePolicy(NOW))
        self.assertEqual(("stay", "background-active"), (unknown.action, unknown.reason))
        not_walled = replace(pane, wall_wait=False)
        self.assertEqual("background-active", decide_claude_pane(
            not_walled, self.accounts(), MovePolicy(NOW)).reason)


class Mover(unittest.TestCase):
    """The executor and the guarded mover for a walled pane with shells."""

    def setUp(self):
        assume_claude_launcher(self, d)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.source, self.target = root / "source", root / "target"
        self.source.mkdir()
        self.target.mkdir()
        self.transcript = self.source / "projects" / "-work" / (UUID + ".jsonl")
        self.transcript.parent.mkdir(parents=True)
        self.transcript.write_text('{"sessionId":"' + UUID + '","type":"user"}\n')
        self.root = root
        self.info = (["/usr/bin/claude", "--resume", UUID, "--model", "claude-opus-5-5",
                      "--permission-mode", "bypassPermissions"], str(self.source))

    def hit(self, capture):
        wall = d._claude_wall_match(capture)
        return {"pane": "%8", "pid": "70", "agentPid": "77", "claudePid": "77",
                "agentStartedAt": 900.0, "sessionId": UUID, "home": str(self.source),
                "cwd": str(self.root), "jsonlPath": str(self.transcript),
                "session": "prog-example", "window": "work", "windowId": "@1",
                "screenCapture": capture, "wallStatus": wall.banner if wall else "",
                "fingerprint": "wall-1"}

    def execute(self, capture, decision):
        """Run the enforce executor through the real mover; return its cutover."""
        entry = self.hit(capture)
        reservation = {"attemptId": "a" * 32, "sessionId": UUID,
                       "originalPaneId": "%8", "fingerprint": "wall-1"}
        actions = []

        def authorized(argv, _pane, _wall, kind, **kwargs):
            actions.append((list(argv), kind))
            before = kwargs.get("before_dispatch")
            if before and before(Mock(capture=capture)):
                return None, Mock(reason="refused", capture=capture)
            return (0, "", ""), Mock(reason="", capture=capture)

        manifest = [{"name": "Bash", "parameters": {"command": "tail -F build.log"}}]
        state = d.default_state()
        with patch.object(d, "_claim_claude_resume", return_value=(reservation, "")), \
             patch.object(d, "_persist_claude_replacement_reservations"), \
             patch.object(d, "_run_authorized_claude_action", side_effect=authorized), \
             patch.object(d, "_finish_claude_inplace_move", return_value=True), \
             patch.object(d, "_claude_source_process_exited", return_value=True), \
             patch.object(d, "_inventory_claude_process_argv", return_value=self.info), \
             patch.object(d, "_claude_rearm_manifest", return_value=manifest), \
             patch.object(d, "run_command", return_value=(0, capture, "")), \
             patch.object(d, "_claude_target_reserved", return_value=False), \
             patch.object(d, "_claude_automatic_replacement_home_ready", return_value=(True, "ok")), \
             patch.object(d, "_claude_permission_settings_match", return_value=True), \
             patch.object(d, "_claude_home_login_dead", return_value=False), \
             patch.object(d, "resolve_claude_homes",
                          return_value=[str(self.source), str(self.target)]), \
             patch.object(d, "claude_account_state", side_effect=lambda _s, _p, _c, home, *_:
                          d.ClaudeAccountState(home != str(self.source),
                                               FAR_RESET if home == str(self.source) else None,
                                               "account", "api")), \
             patch.object(d.time, "sleep"):
            moved = d._execute_one_decision_moves(
                [entry], {"%8": decision}, {"homes": [str(self.source), str(self.target)]},
                d.ProviderSnapshot("claude", "", tuple()), state, NOW, Mock(),
                lambda: {}, d.time.monotonic())
        return moved, actions, reservation

    def test_walled_pane_with_shells_cuts_over_on_the_wall_and_lists_its_work(self):
        decision = Decision("move", "stuck", str(self.target), "stuck", handoff=True,
                            stop_background=True)
        for name, capture in (("native-wait", WAIT_SHELLS),
                              ("cancelled", CANCELLED_SHELLS),
                              ("feedback", with_feedback(CANCELLED_SHELLS))):
            with self.subTest(screen=name):
                moved, actions, reservation = self.execute(capture, decision)
                self.assertEqual(["%8->%8@" + str(self.target)], moved)
                # The wall, not idleness, authorizes it: no background-absent.
                self.assertEqual(["wall-fallback-cutover"], [kind for _, kind in actions])
                handoff = reservation["handoffMessage"]
                self.assertIn("Background shells, monitors, and subagents", handoff)
                self.assertIn("tail -F build.log", handoff)
                self.assertIn("Continue the pending or failed turn", handoff)
                # Never a digit keypress (the feedback panel's 1/2/0).
                for argv, _ in actions:
                    self.assertNotIn("send-keys", argv)


class StuckBudget(unittest.TestCase):
    def test_every_stuck_pane_goes_this_tick_and_idle_keeps_its_budget(self):
        state = d.default_state()
        entries, decisions = [], {}
        for index in range(1, 18):  # 17 stuck panes at 14:08Z
            pane = "%%%d" % (100 + index)
            entries.append({"pane": pane, "home": "source", "cwd": "/work",
                            "sessionId": "96131a44-1180-4b5c-a447-%012d" % index,
                            "wallStatus": "usage", "screenCapture": ""})
            decisions[pane] = Decision("move", "stuck", "peer", "stuck", handoff=True)
            state["claudePanes"][pane] = {"wallHitAt": NOW - index}
        for index in range(1, 9):
            pane = "%%%d" % (200 + index)
            entries.append({"pane": pane, "home": "source", "cwd": "/work",
                            "sessionId": "96131a44-1180-4b5c-a447-%012d" % (100 + index),
                            "screenCapture": ""})
            decisions[pane] = Decision("move", "evacuate", "peer", "idle")
        calls = []
        with patch.object(d, "_start_claude_inplace_move",
                          side_effect=lambda hit, *_a, **_k: calls.append(hit["pane"]) or True), \
             patch.object(d, "_claude_target_reserved", return_value=False), \
             patch.object(d, "_claude_automatic_replacement_home_ready", return_value=(True, "ok")), \
             patch.object(d, "_claude_permission_settings_match", return_value=True), \
             patch.object(d, "_claude_home_login_dead", return_value=False), \
             patch.object(d, "resolve_claude_homes", return_value=["source", "peer"]), \
             patch.object(d, "claude_account_state", side_effect=lambda _s, _p, _c, home, *_:
                          d.ClaudeAccountState(home != "source", FAR_RESET if home == "source"
                                               else None, "account", "api")), \
             patch.object(d.time, "monotonic", return_value=141.0):
            d._execute_one_decision_moves(entries, decisions, {"homes": ["source", "peer"]},
                                          d.ProviderSnapshot("claude", "", tuple()), state,
                                          NOW, Mock(), lambda: {}, 100.0)
        stuck = ["%%%d" % (100 + index) for index in range(17, 0, -1)]  # oldest first
        self.assertEqual(stuck, calls[:17])
        self.assertEqual(d.CLAUDE_IDLE_MOVES_PER_TICK, len(calls) - 17)
        self.assertTrue(all(pane.startswith("%2") for pane in calls[17:]))


class CoordinatorAlert(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.feed = Path(self.tmp.name) / "coord.log"
        env = patch.dict(os.environ, {"SUBSWITCH_COORD_LOG": str(self.feed)})
        env.start()
        self.addCleanup(env.stop)
        self.config = {"watcher": {"coordLog": str(self.feed)},
                       "claude": {"homes": ["/fixture/claude-13"]}, "codex": {"homes": []}}

    def pane(self, tick, capture=WAIT_SHELLS, inventory=None):
        wall = d._claude_wall_match(capture)
        pane = {"provider": "claude", "pane": "%0", "pid": "500",
                "session": "speedrun-application", "sessionId": UUID,
                "home": "/fixture/claude-13", "agentPid": "501", "agentStartedAt": 1.0,
                "screenCapture": capture,
                # The per-capture fingerprint changes every scan.
                "fingerprint": "wall-%d" % tick, "wallStatus": wall.banner if wall else ""}
        if inventory is not None:
            pane["resumeInventory"] = inventory
        return pane

    def run_ticks(self, minutes, inventory=None, state=None):
        state = state if state is not None else d.default_state()
        state["claudePanes"]["%0"] = {"resumeDeferredReason": "no-target"}
        log = Mock()
        for minute in minutes:
            capture = WAIT_SHELLS if minute < 40 else IDLE
            d.evaluate_stuck_panes(self.config, state, [self.pane(minute, capture, inventory)],
                                   1000.0 + minute * 60, log, False)
        return state, (self.feed.read_text().splitlines() if self.feed.exists() else [])

    def test_one_line_when_the_incident_opens_and_one_when_it_resolves(self):
        state, lines = self.run_ticks(range(0, 45))
        stuck = [line for line in lines if " stuck speedrun-application %0 " in line]
        resolved = [line for line in lines if " resolved speedrun-application %0 " in line]
        self.assertEqual(1, len(stuck), lines)
        self.assertIn("walled 10m", stuck[0])
        self.assertEqual(1, len(resolved), lines)
        self.assertEqual(2, len(lines))
        self.assertEqual(1, state["operationalCounters"]["coord_stuck_lines_written"])

    def test_alert_is_never_delivered_into_the_stuck_pane_itself(self):
        inventory = {
            "500": {"argv": ["bash"], "parent": "1"},
            "501": {"argv": ["claude", "--resume", UUID], "parent": "500"},
            # The session's own Monitor tails the coordinator feed.
            "502": {"argv": ["bash", "-c", "tail -n0 -F %s | LC_ALL=C /usr/bin/grep -a COORD"
                             % self.feed], "parent": "501"},
        }
        _, lines = self.run_ticks(range(0, 45), inventory=inventory)
        self.assertEqual([], lines)


if __name__ == "__main__":
    unittest.main()
