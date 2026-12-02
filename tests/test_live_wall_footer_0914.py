"""Normalized live terminal regressions for the 2026-09-14 recovery handoff."""
from pathlib import Path

from tests.test_subswitchd_unit import SubswitchdTestCase


FIXTURES = Path(__file__).with_name("fixtures")


class LiveWallFooter0914Tests(SubswitchdTestCase):
    def test_seo_social_current_wall_is_parser_recognized(self):
        """The observed %1229 no-action result is not a footer-parser miss."""

        capture = (FIXTURES / "claude-live-wall-footer-0914-1229.txt").read_text(
            encoding="utf-8"
        )
        frame = self.daemon._claude_tui_status_walk(capture.splitlines())

        self.assertTrue(frame.wall_is_current)
        self.assertEqual("current", frame.wall_recognition_reason)
        self.assertFalse(frame.background_pending)
        self.assertEqual("❯", frame.prompt.strip())
        self.assertIsNotNone(self.daemon._claude_wall_match(capture))

    def test_inbox_new_task_goal_footer_blocks_recovery_without_promoting_wall(self):
        """A final closed goal footer owns background work even without a wall helper."""

        capture = (FIXTURES / "claude-live-wall-footer-0914-1225.txt").read_text(
            encoding="utf-8"
        )
        frame = self.daemon._claude_tui_status_walk(capture.splitlines())

        self.assertTrue(frame.background_pending)
        self.assertFalse(frame.wall_is_current)
        self.assertIsNone(frame.wall_recognition_reason)
        self.assertEqual("❯", frame.prompt.strip())
        self.assertIsNone(self.daemon._claude_wall_match(capture))
        self.assertIsNone(self.daemon._claude_nudge_progress_reason(frame))

    def test_inbox_goal_suffix_requires_the_closed_final_footer(self):
        capture = (FIXTURES / "claude-live-wall-footer-0914-1225.txt").read_text(
            encoding="utf-8"
        ).replace("/goal active (11h)", "/goal active (11h) stale")

        frame = self.daemon._claude_tui_status_walk(capture.splitlines())

        self.assertFalse(frame.background_pending)
        self.assertIsNone(frame.wall_recognition_reason)
