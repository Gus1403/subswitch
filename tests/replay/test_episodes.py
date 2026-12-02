"""Scrubbed Nov 14–18 stuck-shape replay through decision and guarded cutover.

Evidence map: docs/r23-stuck-episodes-20261118.md and the wall-miss filenames
beside each case. Only interface fragments are retained; account labels replace
identities and the transcript contains synthetic rows.
"""

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "daemon"))
import subswitchd as d
from tests.fixture_claude_launcher import assume_claude_launcher

NOW = 1_800_000_000.0
RESET = NOW + 6 * 86400
UUID = "123e4567-b68c-4ce8-803c-1ce8a1cf4809"
RULE = "─" * 100
FOOTER = "  Opus 5.5 | ctx: 20.0k/1000.0k (2%)\n  ⏵⏵ bypass permissions on · 7 shells, 2 monitors · ↓ to manage\n"
BANNER = "  ⎿  You've hit your weekly limit · resets Nov 23, 11am (Europe/Berlin)\n     /usage-credits to finish what you’re working on.\n"
PROMPT = RULE + "\n❯ \n" + RULE + "\n" + FOOTER
QUIET_PROMPT = PROMPT.replace(" · 7 shells, 2 monitors · ↓ to manage", " (shift+tab to cycle)")
WAIT = ("❯ /rate-limit-options\n"
        "  ⎿  Claude Code will continue automatically at Nov 23, 11am. Keep this "
        "session open; it may still pause for permission prompts. Press esc to cancel\n"
        "     the wait.\n\n" + RULE + "\n❯ \n" + RULE + "\n"
        "  ⚠ Usage limit reached · limit resets Nov 23, 11am\n"
        "    Continuing automatically at Nov 23, 11am · esc to cancel · /usage-credits\n"
        "    to continue now\n" + FOOTER)
CANCELLED = "  Automatic continue cancelled · /rate-limit-options to re-arm\n" + PROMPT
FEEDBACK = ("╭" + "─" * 60 + "╮\n│ ✻ Bug report drafted              │\n"
            "│ 1 to review · 2 to send · 0 to dismiss · +3 more queued │\n"
            "╰" + "─" * 60 + "╯\n")
USAGE_DIALOG = (BANNER + "\n   What do you want to do?\n\n"
                "   ❯ 1. Stop and wait for limit to reset\n"
                "     2. Wait here, then continue automatically at Nov 23, 11am\n"
                "     3. Switch to usage credits\n\n"
                "   Enter to confirm · Esc to cancel\n")
SPEND_DIALOG = ("  ⎿  You've hit your monthly spend limit · your weekly limit "
                "resets Nov 23, 11am (Europe/Berlin)\n\n"
                "   What do you want to do?                  Usage credit balance: $3.18\n\n"
                "   ❯ Adjust monthly spend limit: $1.02    ← or → to adjust\n"
                "     Wait for limit to reset                Resets Nov 23, 11am\n\n"
                "   Enter to confirm · Esc to cancel\n")


class Replay(unittest.TestCase):
    def setUp(self):
        assume_claude_launcher(self, d)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.source, self.peer = root / "source-account", root / "peer-account"
        self.source.mkdir(); self.peer.mkdir()
        self.transcript = self.source / "projects" / "-work" / (UUID + ".jsonl")
        self.transcript.parent.mkdir(parents=True)
        self.transcript.write_text(json.dumps({"type": "assistant", "sessionId": UUID,
            "isApiErrorMessage": True, "message": {"model": "<synthetic>",
            "content": [{"type": "text", "text": "You've hit your weekly limit"}]}}) + "\n")
        self.root, self.state, self.log = root, d.default_state(), Mock()
        self.state.setdefault("claudeLaneBindings", {})[str(self.source)] = {"digest": "a" * 64}
        self.state["providers"]["claude"]["walled"][str(self.source)] = {
            "accountDigest": "a" * 64, "wallKind": "usage", "resetAt": RESET}
        self.config = {"homes": [str(self.source), str(self.peer)]}
        self.snapshot = d.ProviderSnapshot("claude", "", tuple())
        self.peer_usable = True
        self.peer_login_dead = False
        self.source_usable = False
        self.launch_failures = 0
        self.actions = []
        self.claim_kwargs = []
        self.info = (["/usr/bin/claude", "--resume", UUID, "--model", "claude-opus-5-5",
                      "--permission-mode", "bypassPermissions"], str(self.source))

    def entry(self, capture, *, index=0, **overrides):
        wall = d._claude_wall_match(capture)
        entry = {"pane": "%%%d" % index, "pid": "70", "agentPid": "77",
            "claudePid": "77", "agentStartedAt": 900.0,
            "sessionId": UUID if index == 0 else "96131a44-1180-4b5c-a447-%012d" % index,
            "home": str(self.source), "cwd": str(self.root),
            "jsonlPath": str(self.transcript), "session": "fixture-session",
            "window": "work", "windowId": "@1", "model": "claude-opus-5-5",
            "screenCapture": capture, "wallStatus": wall.banner if wall else "",
            "wallKind": wall.kind if wall else "", "resetsAt": RESET,
            "nativeWait": d._claude_usage_limit_waiting(capture),
            "transcriptStuckAt": NOW - 90,
            "backgroundWork": d.claude_footer_background_work(capture, legacy=d),
            "resumeInventory": {"77": {"sessionRecord": {"pid": 77, "status": "idle"}}}}
        entry.update(overrides)
        return entry

    def tick(self, entries, tick=0, *, after_escape=None):
        """One real adapter/executor pass with fake accounts and tmux responses."""
        now = NOW + tick * 30
        self.actions.clear()
        reservations = []
        def account(_state, _snapshot, _config, home, *_):
            source = home == str(self.source)
            return d.ClaudeAccountState(self.source_usable if source else self.peer_usable,
                RESET if source and not self.source_usable else None,
                "login" if not source and self.peer_login_dead else "account", "api", now - 5)
        def windows(_snapshot, _config, home, _now):
            return {"sevenday": d.Window("sevenday", 100 if home == str(self.source) else 20,
                                         d.WindowKind.WEEKLY, RESET)}
        def authorized(argv, _pane, _wall, kind, **kwargs):
            self.actions.append((list(argv), kind))
            before = kwargs.get("before_dispatch")
            if before and before(Mock(capture=entries[0]["screenCapture"])):
                return None, Mock(reason="refused", capture=entries[0]["screenCapture"])
            return (0, "", ""), Mock(reason="", capture=entries[0]["screenCapture"])
        def claim(*_args, **_kwargs):
            self.claim_kwargs.append(dict(_kwargs))
            record = {"attemptId": "%032d" % (tick + len(reservations)),
                      "sessionId": UUID, "originalPaneId": entries[0]["pane"],
                      "fingerprint": "fixture-wall"}
            reservations.append(record)
            return record, ""
        def finish(*_args, **_kwargs):
            if self.launch_failures:
                self.launch_failures -= 1
                return False
            return True
        with patch.object(d, "resolve_claude_homes", return_value=self.config["homes"]), \
             patch.object(d, "_lifecycle_active_owners", return_value=set()), \
             patch.object(d, "claude_account_state", side_effect=account), \
             patch.object(d, "_claude_fresh_slot_windows", side_effect=windows), \
             patch.object(d, "_claude_target_reserved", return_value=False), \
             patch.object(d, "_claude_automatic_replacement_home_ready", return_value=(True, "ok")), \
             patch.object(d, "_claude_permission_settings_match", return_value=True), \
             patch.object(d, "_claude_home_login_dead",
                          side_effect=lambda _state, home: home == str(self.peer)
                          and self.peer_login_dead), \
             patch.object(d, "_inventory_claude_process_argv", return_value=self.info), \
             patch.object(d, "_claim_claude_resume", side_effect=claim), \
             patch.object(d, "_persist_claude_replacement_reservations"), \
             patch.object(d, "_run_authorized_claude_action", side_effect=authorized), \
             patch.object(d, "_finish_claude_inplace_move", side_effect=finish), \
             patch.object(d, "_claude_source_process_exited", return_value=True), \
             patch.object(d, "_claude_rearm_manifest", return_value=[]), \
             patch.object(d, "run_command", return_value=(0, after_escape or entries[0]["screenCapture"], "")), \
             patch.object(d.time, "sleep"):
            decisions = d._one_decision_shadow(entries, self.snapshot, self.config,
                                               self.state, now, self.log)
            moved = d._execute_one_decision_moves(entries, decisions, self.config,
                self.snapshot, self.state, now, self.log, lambda: {}, 0)
        return decisions, moved, reservations

    def assert_dispatched(self, capture, *, after_escape=None, **fields):
        entry = self.entry(capture, **fields)
        for tick in range(2):
            decisions, moved, _ = self.tick([entry], tick, after_escape=after_escape)
            self.assertNotEqual("idle", decisions["%0"].kind)
            self.assertNotEqual("idle", decisions["%0"].reason)
            if moved:
                self.assertEqual("move", decisions["%0"].action)
                return decisions, moved
        self.fail("stuck pane stayed undispatched: %s" % decisions["%0"])

    def test_native_wait_shells(self):
        """wall-misses/20261116T043500Z-15.txt; report L #31."""
        self.assert_dispatched(BANNER + WAIT)

    def test_dialog_escape_bare_prompt_with_shells(self):
        """wall-misses/20261118T203449Z-0.txt; report B #74–77."""
        self.assertIsNotNone(d._claude_usage_limit_dialog_match(USAGE_DIALOG))
        self.assert_dispatched(USAGE_DIALOG, after_escape=PROMPT)
        self.assertIn("wall-usage-dialog-dismiss", [kind for _, kind in self.actions])

    def test_cancelled_wait(self):
        """wall-misses/20261117T142200Z-4893.txt; report D #59–68."""
        self.assert_dispatched(CANCELLED)

    def test_feedback_above_empty_prompt(self):
        """r22 %5 feedback panel; tests/test_r22_walled_background.py."""
        self.assert_dispatched(FEEDBACK + PROMPT)
        self.assertFalse(any("send-keys" in argv for argv, _ in self.actions))

    def test_binary_gap_then_return(self):
        """subswitchd.log:2973,2988,2992,3004; report B #74–77."""
        with patch.object(d, "_claude_launch_binary_ready", side_effect=[False, True]) as ready:
            self.assert_dispatched(BANNER + QUIET_PROMPT)
        self.assertEqual(2, ready.call_count)

    def test_target_launch_dies_once(self):
        """subswitchd.log:2256,2303 Nov 18 target-launch-died episodes."""
        self.launch_failures = 1
        self.assert_dispatched(BANNER + QUIET_PROMPT)
        self.assertEqual(0, self.launch_failures)

    def test_login_dead_then_usable(self):
        """subswitchd.log.1:27729–27733,41127–41129; report L #31–34,52–55."""
        self.peer_usable = False
        self.peer_login_dead = True
        first, moved, _ = self.tick([self.entry(CANCELLED)], 0)
        self.assertEqual(("stay", "no-target"),
                         (first["%0"].action, first["%0"].reason))
        self.assertEqual([], moved)
        self.peer_usable = True
        self.peer_login_dead = False
        decisions, moved, _ = self.tick([self.entry(CANCELLED)], 1)
        self.assertEqual("stuck", decisions["%0"].kind)
        self.assertTrue(moved)

    def test_no_target_then_target_appears(self):
        """subswitchd.log.1:4108,4842; report Q #6,9,15."""
        self.peer_usable = False
        first, moved, _ = self.tick([self.entry(BANNER + PROMPT)], 0)
        self.assertEqual(("stay", "no-target"),
                         (first["%0"].action, first["%0"].reason))
        self.assertEqual([], moved)
        self.peer_usable = True
        decisions, moved, _ = self.tick([self.entry(BANNER + PROMPT)], 1)
        self.assertEqual("stuck", decisions["%0"].kind)
        self.assertTrue(moved)

    def test_forty_stuck_slow_tick(self):
        """subswitchd.log.1:4108,4890; report D #5,7–18."""
        entries = [self.entry(BANNER + QUIET_PROMPT, index=n) for n in range(40)]
        # The fake guarded mover records dispatch without invoking 40 process exits.
        with patch.object(d, "_start_claude_inplace_move", return_value=True) as move, \
             patch.object(d.time, "monotonic", return_value=1000.0):
            decisions, moved, _ = self.tick(entries, 0)
        self.assertEqual(40, len(moved), decisions)
        self.assertEqual(40, move.call_count)

    def test_idle_evacuation_claims_normal_priority(self):
        entry = self.entry(QUIET_PROMPT, transcriptStuckAt=None,
                           wallStatus="", wallKind="")
        decisions, moved, _ = self.tick([entry])
        self.assertEqual(("move", "idle"),
                         (decisions["%0"].action, decisions["%0"].kind))
        self.assertTrue(moved)
        self.assertEqual([False], [claim["urgent_wall"] for claim in self.claim_kwargs])

    def test_stale_transcript_background_launches(self):
        """subswitchd.log.1:3017–3019,3091; report B #74–77."""
        self.assert_dispatched(PROMPT, backgroundWork=True)

    def test_monthly_spend_dialog(self):
        """wall-misses/20261118T203449Z-5225.txt; report B #74–77."""
        self.assertIsNotNone(d._claude_monthly_spend_dialog_start(SPEND_DIALOG.splitlines()))
        self.assert_dispatched(SPEND_DIALOG, after_escape=PROMPT)
        self.assertIn("wall-spend-dialog-dismiss", [kind for _, kind in self.actions])

    def test_safety_spinner_dialog_and_draft(self):
        """r20–r23 screen guards: active spinner, unrelated modal, typed editor."""
        cases = (
            ("spinner", "✽ Proofing… (30s · thinking with high effort)\n" + PROMPT,
             "working-or-draft"),
            ("unrelated dialog", PROMPT + "  Confirm deletion · esc to cancel\n",
             "unsafe-dialog"),
            ("typed draft", PROMPT.replace("❯ \n", "❯ keep my typed draft\n"),
             "working-or-draft"),
        )
        for name, capture, reason in cases:
            with self.subTest(name=name):
                decisions, moved, _ = self.tick([self.entry(capture)], 0)
                self.assertEqual([], moved)
                self.assertEqual(("refuse", reason),
                                 (decisions["%0"].action, decisions["%0"].reason))
                self.assertEqual([], self.actions)


if __name__ == "__main__":
    unittest.main()
