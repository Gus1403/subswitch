#!/usr/bin/env python3
"""Regression coverage for the live weekly-limit choice dialog."""

from datetime import datetime, timezone
from unittest.mock import patch

from tests.test_subswitchd_unit import SubswitchdTestCase


class WeeklyUsageLimitDialogTests(SubswitchdTestCase):
    NOW = datetime(2026, 9, 14, 12, 0, tzinfo=timezone.utc).timestamp()
    HOME = "/claude/weekly"
    PANE = "%weekly"

    CURRENT_DIALOG = """\
  You've hit your weekly limit · resets Sep 17, 4pm (Europe/Berlin)
  What do you want to do?

  ❯ 1. Stop and wait for limit to reset
    2. Wait here, then continue automatically at Sep 17, 4pm
    3. Switch to usage credits

  Enter to confirm · Esc to cancel
"""

    def _scan(self, capture, state):
        listing = (
            "%s\t77\tclaude\t400\tweekly\twindow\t/work\t@1\t"
            "forge-shell weekly\n" % self.PANE
        )

        def command(arguments, **_kwargs):
            if arguments[0:2] == ["tmux", "list-panes"]:
                return 0, listing, ""
            if arguments[0:2] == ["tmux", "capture-pane"]:
                return 0, capture, ""
            raise AssertionError(arguments)

        with patch.object(self.daemon, "run_command", side_effect=command), \
                patch.object(self.daemon, "_pane_claude_info", return_value={
                    "home": self.HOME, "pids": ["77"], "claudePid": "77",
                }), patch.object(self.daemon, "claude_live_uuid", return_value=("", None)):
            return self.daemon.scan_claude_panes(
                state, self.NOW, self.log, config={"homes": [self.HOME]},
            )

    def _snapshot(self):
        return self.daemon.ProviderSnapshot("claude", "1", (
            self.daemon.AccountSnapshot("1", (
                self.daemon.Window(
                    "fiveHour", 10.0, self.daemon.WindowKind.FIVE_HOUR,
                    self.NOW + 4 * 60 * 60,
                ),
                self.daemon.Window(
                    "sevenDay", 10.0, self.daemon.WindowKind.WEEKLY,
                    self.NOW + 6 * 24 * 60 * 60,
                ),
            ), self.NOW),
        ))

    def test_current_weekly_dialog_is_actionable_with_a_weekly_latch(self):
        wall = self.daemon._claude_usage_limit_dialog_match(self.CURRENT_DIALOG)

        self.assertIsNotNone(wall)
        self.assertEqual("usage-limit-dialog-usage", wall.kind)
        reset_at = self.daemon._claude_post_reset_at(wall, self.NOW)
        self.assertIsNotNone(reset_at)
        self.assertGreater(reset_at, self.NOW + 5 * 60 * 60)
        self.assertTrue(self.daemon._claude_reset_is_plausible(
            wall.kind, self.NOW, reset_at,
        ))
        self.assertEqual("2", self.daemon.claude_dialog_option_for_candidate(
            {"dialogOptions": self.daemon.claude_usage_limit_dialog_options(
                self.CURRENT_DIALOG,
            )}, self.daemon.default_state(),
        ))
        self.assertNotEqual("3", self.daemon.claude_dialog_option_for_candidate(
            {"dialogOptions": self.daemon.claude_usage_limit_dialog_options(
                self.CURRENT_DIALOG,
            )}, self.daemon.default_state(),
        ))

        state = self.daemon.default_state()
        hits = self._scan(self.CURRENT_DIALOG, state)
        self.assertEqual("usage-limit-dialog-usage", hits[0]["wallKind"])
        self.daemon.apply_claude_wall_hits(
            self._snapshot(), hits, {"homes": [self.HOME]}, state, self.NOW,
        )
        self.assertEqual(reset_at, state["providers"]["claude"]["walled"][
            self.HOME
        ]["resetAt"])

    def test_weekly_dialog_can_use_matching_fresh_api_reset(self):
        account = self.daemon.AccountSnapshot("1", (
            self.daemon.Window("sevenDay", 100.0, self.daemon.WindowKind.WEEKLY,
                               self.NOW + 3 * 86400),
        ), self.NOW + 1)
        self.assertEqual(self.NOW + 3 * 86400,
            self.daemon._matching_claude_wall_api_reset(
                account, "usage-limit-dialog-usage", self.NOW))

    def test_physically_wrapped_weekly_banner_uses_shared_wrap_grammar(self):
        capture = self.CURRENT_DIALOG.replace(
            "  You've hit your weekly limit · resets Sep 17, 4pm (Europe/Berlin)",
            "  ⎿ You've hit your weekly limit · resets Sep 17, 4pm\n       (Europe/Berlin)",
        )
        wall = self.daemon._claude_usage_limit_dialog_match(capture)
        self.assertIsNotNone(wall)
        self.assertEqual('usage-limit-dialog-usage', wall.kind)
        self.assertEqual(
            self.daemon._claude_post_reset_at(
                self.daemon._claude_usage_limit_dialog_match(self.CURRENT_DIALOG), self.NOW),
            self.daemon._claude_post_reset_at(wall, self.NOW),
        )

    def test_current_modal_banner_wins_over_a_historical_dialog_banner(self):
        historical = self.CURRENT_DIALOG.replace(
            "weekly limit · resets Sep 17, 4pm", "session limit · resets 4pm",
        )
        wall = self.daemon._claude_usage_limit_dialog_match(
            historical + "\n● Continuing with the next task.\n\n" + self.CURRENT_DIALOG,
        )

        self.assertIsNotNone(wall)
        self.assertEqual("usage-limit-dialog-usage", wall.kind)

    def test_weekly_dialog_counts_in_the_existing_weekly_bucket(self):
        state = self.daemon.default_state()
        self.daemon._increment_claude_wall_hit_counters(
            state, "usage-limit-dialog-usage",
        )

        self.assertEqual(1, state["operationalCounters"]["claude_wall_hits"])
        self.assertEqual(1, state["operationalCounters"]["claude_wall_hits_usage"])

    def test_historical_weekly_dialog_followed_by_new_work_is_not_actionable(self):
        capture = self.CURRENT_DIALOG + "\n● Continuing with the next task.\n❯ new draft\n"

        self.assertIsNone(self.daemon._claude_usage_limit_dialog_match(capture))
        self.assertIsNone(self.daemon._claude_wall_match(capture))


if __name__ == "__main__":
    import unittest
    unittest.main()
