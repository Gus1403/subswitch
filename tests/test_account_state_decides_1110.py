"""Redesign row 1: walls are decided from the account's structured state.

The screen is only the fallback when no fresh usage read exists. Every scope is
decided here with a screen whose wording no regex knows.
"""
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "daemon"))
sys.path.insert(0, str(ROOT / "tests"))
import subswitchd as d
import test_weekly_wall_moves_1110 as weekly

UUID, NOW, RESET, RULE, FOOTER = weekly.UUID, weekly.NOW, weekly.RESET, weekly.RULE, weekly.FOOTER
# A rejection Claude might print tomorrow: no signature knows this wording.
UNKNOWN = ("❯ run the nightly report\n"
           "  ⎿  Your plan is resting until later · come back soon\n\n"
           "✻ Worked for 0s · done 8:50 PM\n\n" + RULE + "\n❯ \n" + RULE + "\n" + FOOTER)
FABLE_UNKNOWN = UNKNOWN.replace("Opus 5.5", "Fable 5.2")


def snapshot(five=10.0, week=20.0, fable=10.0, observed=NOW - 60, five_reset=NOW + 4 * 3600,
             week_reset=RESET):
    return d.ProviderSnapshot("claude", "1", (
        d.AccountSnapshot("1", (
            d.Window("fivehour", five, d.WindowKind.FIVE_HOUR, five_reset),
            d.Window("sevenday", week, d.WindowKind.WEEKLY, week_reset),
            d.Window("scoped:fable", fable, d.WindowKind.WEEKLY, RESET)),
            observed_at=observed),
        d.AccountSnapshot("2", (
            d.Window("fivehour", 5.0, d.WindowKind.FIVE_HOUR, NOW + 3600),
            d.Window("sevenday", 20.0, d.WindowKind.WEEKLY, RESET)), observed_at=NOW - 60)))


class AccountStateDecides(weekly.ResumeHarness):
    def config(self):
        return {"homes": [str(self.source), str(self.target)]}

    def pane(self, capture=UNKNOWN, rejected_at=NOW - 120, epoch=NOW - 600, **fields):
        entry = self.hit(screenCapture=capture, accountId="1", agentStartEpoch=epoch,
                         transcriptRejection={"at": rejected_at, "status": "", "kind": "usage"})
        entry.pop("fingerprint", None)
        entry.update(fields)
        return entry

    def decide(self, hits, inventory, snap):
        state = d.default_state()
        state["claudeLaneBindings"] = {str(self.source): {"digest": "s" * 64}}
        kept = d.apply_claude_account_state(hits, inventory, snap, self.config(), state, NOW,
                                            self.log)
        return kept, state

    def test_unknown_wording_is_no_screen_wall(self):
        self.assertIsNone(d._claude_wall_match(UNKNOWN))

    def test_each_scope_is_decided_with_no_recognizable_banner(self):
        cases = (("weekly", snapshot(week=100.0), "usage", RESET, UNKNOWN),
                 ("five-hour", snapshot(five=100.0), "session", NOW + 4 * 3600, UNKNOWN),
                 ("fable model", snapshot(fable=100.0), "fable", RESET, FABLE_UNKNOWN))
        for name, snap, kind, until, capture in cases:
            with self.subTest(name):
                kept, state = self.decide([], [self.pane(capture)], snap)
                self.assertEqual(1, len(kept))
                self.assertTrue(kept[0]["accountStateWall"])
                self.assertEqual(kind, kept[0]["wallKind"])
                self.assertEqual(until, kept[0]["resetsAt"])
                self.assertEqual(NOW - 120, kept[0]["transcriptWallTimestamp"])
                self.assertEqual(kind == "fable", bool(kept[0].get("modelScopedWall")))
                self.assertEqual(1, state["operationalCounters"]["claude_wall_decisions_structured"])
        login = d.default_state()
        login["incidents"][d.incident_id("claude", str(self.source), "token-refresh-login")] = {
            "status": "open", "kind": "token-refresh-login", "subject": str(self.source)}
        account = d.claude_account_state(login, snapshot(), self.config(), str(self.source), NOW)
        self.assertEqual((False, "login", "token"),
                         (account.usable, account.scope, account.evidence))

    def test_rejection_from_an_older_process_or_free_account_is_no_wall(self):
        kept, _ = self.decide([], [self.pane(rejected_at=NOW - 900)], snapshot(week=100.0))
        self.assertEqual([], kept)  # the rejection predates this process
        kept, _ = self.decide([], [self.pane()], snapshot())
        self.assertEqual([], kept)  # the account has headroom

    def test_account_wall_moves_the_idle_pane_with_its_handoff(self):
        kept, decided = self.decide([], [self.pane()], snapshot(week=100.0))
        state = self.walled_state()
        state["providers"]["claude"]["walled"].clear()  # no banner ever latched
        moved, calls = self.resume(kept, state)
        self.assertEqual([("%2457", str(self.target), True)], calls)
        self.assertTrue(self.started[0]["wallPendingTurn"])
        self.assertEqual(RESET, self.started[0]["usageWallResetAt"])

    def test_fable_scope_switches_model_in_the_same_home(self):
        kept, _ = self.decide([], [self.pane(FABLE_UNKNOWN)], snapshot(fable=100.0))
        moved, calls = self.resume(kept, d.default_state(), snapshot=snapshot(fable=100.0))
        self.assertEqual([("%2457", str(self.source), False)], calls)
        self.assertTrue(self.started[0]["modelSwitch"])

    def test_five_hour_near_reset_is_waited_out(self):
        near = snapshot(five=100.0, five_reset=NOW + 20 * 60)
        kept, _ = self.decide([], [self.pane()], near)
        self.assertEqual(1, len(kept))  # still a wall (latch, incident) ...
        moved, calls = self.resume(kept, d.default_state())
        self.assertEqual([], calls)  # ... but not moved: it resets in 20 minutes
        self.assertIsNone(d._claude_usage_weekly_wall_reset(
            near, self.config(), str(self.source), NOW))

    def test_full_five_hour_window_makes_idle_panes_candidates(self):
        far = snapshot(five=100.0, five_reset=NOW + 2 * 3600)
        self.assertEqual(NOW + 2 * 3600, d._claude_usage_weekly_wall_reset(
            far, self.config(), str(self.source), NOW))

    def test_screen_wall_with_headroom_is_dismissed(self):
        screen = self.hit(screenCapture=weekly.POST_MOVE, accountId="1", fingerprint="f1",
                          wallStatus="You've hit your weekly limit", wallKind="usage",
                          scannedAt=NOW - 300, agentStartEpoch=NOW - 200,
                          transcriptRejection={"at": NOW - 400, "status": "", "kind": "usage"})
        kept, state = self.decide([screen], [], snapshot(observed=NOW - 60))
        self.assertEqual([], kept)
        self.assertEqual(1, state["operationalCounters"]["claude_wall_decisions_structured"])
        self.assertTrue(any("dismissed by account state" in line for line in self.logged()))
        # A rejection this process received is kept even when the read shows headroom.
        current = dict(screen, transcriptRejection={"at": NOW - 100, "status": "", "kind": "usage"})
        kept, state = self.decide([current], [], snapshot(observed=NOW - 60))
        self.assertEqual(1, len(kept))
        # A read older than the wall cannot contradict it.
        fresh_wall = dict(screen, scannedAt=NOW - 10, transcriptRejection={})
        kept, state = self.decide([fresh_wall], [], snapshot(observed=NOW - 60))
        self.assertEqual(1, len(kept))
        self.assertEqual(1, state["operationalCounters"]["claude_wall_decisions_screen"])

    def test_stale_read_falls_back_to_the_screen_and_says_why(self):
        screen = self.hit(screenCapture=weekly.POST_MOVE, accountId="1", fingerprint="f2",
                          wallStatus="You've hit your weekly limit", wallKind="usage",
                          scannedAt=NOW - 10)
        kept, state = self.decide([screen], [], snapshot(week=100.0, observed=NOW - 86400))
        self.assertEqual([screen], kept)
        self.assertEqual(1, state["operationalCounters"]["claude_wall_decisions_screen"])
        self.assertTrue(any("screen fallback pane=%2457" in line
                            and "missing=no-fresh-usage-read" in line for line in self.logged()))
        # An unknown screen with a stale read decides nothing.
        kept, _ = self.decide([], [self.pane()], snapshot(week=100.0, observed=NOW - 86400))
        self.assertEqual([], kept)

    def test_api_reset_wins_over_the_banner(self):
        screen = self.hit(screenCapture=weekly.POST_MOVE, accountId="1", fingerprint="f3",
                          wallStatus="You've hit your weekly limit", wallKind="usage",
                          resetsAt=NOW + 999, scannedAt=NOW - 10)
        kept, _ = self.decide([screen], [], snapshot(week=100.0))
        self.assertEqual(RESET, kept[0]["resetsAt"])

    def test_counters_exist_from_default_state(self):
        counters = d.default_state()["operationalCounters"]
        self.assertEqual(0, counters["claude_wall_decisions_structured"])
        self.assertEqual(0, counters["claude_wall_decisions_screen"])


if __name__ == "__main__":
    unittest.main()
