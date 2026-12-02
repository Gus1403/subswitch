"""Standalone goal chrome is a protected state, never recovery progress."""
from pathlib import Path
from tests import test_visibility_final_0910 as grammar_fixture
from tests.test_subswitchd_unit import SubswitchdTestCase

FIXTURE = Path(__file__).parent / "fixtures/claude-standalone-goal-wall-0910.txt"
UPDATE_GOAL_FIXTURE = Path(__file__).parent / (
    "fixtures/claude-update-installed-goal-wall-0911.txt"
)

class StandaloneGoalTests(SubswitchdTestCase):
    _scan = grammar_fixture.RemoteControlWallGrammarTests._scan

    def test_update_notice_joined_to_final_goal_footer_blocks_nested_wall(self):
        capture = UPDATE_GOAL_FIXTURE.read_text()
        frame = self.daemon._claude_tui_status_walk(capture.splitlines())
        self.assertTrue(frame.background_pending)
        self.assertFalse(frame.wall_is_current)
        self.assertEqual("blocked:goal-active", frame.wall_recognition_reason)
        self.assertIsNone(self.daemon._claude_wall_match(capture))
        self.assertIsNone(self.daemon._claude_nudge_progress_reason(frame))

        state, hits, inventory = self._scan(capture)
        self.assertEqual([], hits)
        self.assertEqual(1, len(inventory))
        self.assertFalse(inventory[0].get("postResetNudge", False))
        self.assertEqual(1, state["operationalCounters"]["wall_panes_recognized"])
        self.assertFalse(state.get("wallMissCaptures"))

    def test_joined_update_goal_preserves_unsent_draft(self):
        capture = UPDATE_GOAL_FIXTURE.read_text().replace(
            "❯\u00a0", "❯ preserve the active goal draft",
        )
        frame = self.daemon._claude_tui_status_walk(capture.splitlines())
        self.assertIn("preserve the active goal draft", frame.prompt)
        self.assertTrue(frame.background_pending)
        self.assertEqual("blocked:goal-active", frame.wall_recognition_reason)
        self.assertIsNone(self.daemon._claude_wall_match(capture))

    def test_joined_update_goal_requires_complete_footer_grammar(self):
        capture = UPDATE_GOAL_FIXTURE.read_text().replace(
            "/goal active (23h)", "/goal active (23h) unknown",
        )
        frame = self.daemon._claude_tui_status_walk(capture.splitlines())
        self.assertTrue(frame.background_pending)  # Expanded agent panel owns work.
        self.assertTrue(frame.wall_is_current)
        self.assertEqual("current", frame.wall_recognition_reason)

    def test_joined_update_goal_blocks_each_closed_monitor_label(self):
        capture = UPDATE_GOAL_FIXTURE.read_text()
        for label in (
            '● Monitor "routingdlg review round 3" stream ended',
            '● Monitor event: "routingdlg review round 3"',
        ):
            with self.subTest(label=label):
                variant = capture.replace(capture.splitlines()[0], label, 1)
                frame = self.daemon._claude_tui_status_walk(variant.splitlines())
                self.assertTrue(frame.background_pending)
                self.assertFalse(frame.wall_is_current)
                self.assertEqual("blocked:goal-active", frame.wall_recognition_reason)
                self.assertIsNone(self.daemon._claude_wall_match(variant))

    def test_captured_goal_is_recognized_without_wall_action_or_progress(self):
        capture = FIXTURE.read_text()
        frame = self.daemon._claude_tui_status_walk(capture.splitlines())
        self.assertEqual("blocked:goal-active", frame.wall_recognition_reason)
        self.assertTrue(frame.background_pending)
        self.assertFalse(frame.wall_is_current)
        self.assertIsNone(self.daemon._claude_wall_match(capture))
        self.assertIsNone(self.daemon._claude_nudge_progress_reason(frame))
        state, hits, inventory = self._scan(capture)
        self.assertEqual([], hits)
        self.assertEqual(1, len(inventory))
        self.assertFalse(inventory[0].get("postResetNudge", False))
        self.assertFalse(state.get("wallMissCaptures"))

    def test_goal_preserves_unsent_draft(self):
        capture = FIXTURE.read_text().replace("❯\u00a0", "❯ preserve my draft")
        frame = self.daemon._claude_tui_status_walk(capture.splitlines())
        self.assertIn("preserve my draft", frame.prompt)
        self.assertTrue(frame.background_pending)
        self.assertIsNone(self.daemon._claude_wall_match(capture))

    def test_goal_near_match_remains_unknown(self):
        capture = FIXTURE.read_text().replace("/goal active (6h)", "/goal active (6h) unknown")
        frame = self.daemon._claude_tui_status_walk(capture.splitlines())
        self.assertIsNone(frame.wall_recognition_reason)

    def test_goal_requires_final_footer_position(self):
        capture = FIXTURE.read_text().replace("◎ /goal active (6h)", "◎ /goal active (6h)\nunknown product row")
        frame = self.daemon._claude_tui_status_walk(capture.splitlines())
        self.assertIsNone(frame.wall_recognition_reason)

    def test_monitor_label_cannot_change_parent_wall_classification(self):
        capture = FIXTURE.read_text()
        capture = capture[capture.index("  ⎿"):]
        capture = "\n".join(row for row in capture.splitlines() if "◎ /goal" not in row)
        for title in ("nested-agent exit marker", "parent wall watch"):
            frame = self.daemon._claude_tui_status_walk((f'● Monitor event: "{title}"\n' + capture).splitlines())
            self.assertTrue(frame.wall_is_current)
            self.assertEqual("current", frame.wall_recognition_reason)

    def test_wrapped_draft_preserves_background_ownership(self):
        capture = FIXTURE.read_text().replace("❯\u00a0", "❯ keep this draft\n  and this continuation")
        frame = self.daemon._claude_tui_status_walk(capture.splitlines())
        self.assertIn("and this continuation", frame.prompt)
        self.assertTrue(frame.background_pending)
        self.assertEqual("blocked:goal-active", frame.wall_recognition_reason)
        self.assertIsNone(self.daemon._claude_wall_match(capture))

    def test_goal_without_wall_does_not_increment_wall_recognition(self):
        capture = FIXTURE.read_text()
        capture = capture[capture.index("✻ Cooked"):]
        frame = self.daemon._claude_tui_status_walk(capture.splitlines())
        self.assertTrue(frame.background_pending)
        self.assertIsNone(frame.wall_match)
        self.assertIsNone(frame.wall_recognition_reason)
        state, hits, _ = self._scan(capture)
        self.assertEqual([], hits)
        self.assertEqual(0, state["operationalCounters"]["wall_panes_recognized"])

    def test_goal_does_not_suppress_incomplete_wall_evidence(self):
        capture = FIXTURE.read_text()
        capture = "\n".join(row for row in capture.splitlines() if "/usage-credits" not in row)
        frame = self.daemon._claude_tui_status_walk(capture.splitlines())
        self.assertTrue(frame.background_pending)
        self.assertIsNone(frame.wall_recognition_reason)
        state, hits, _ = self._scan(capture)
        self.assertEqual([], hits)
        self.assertTrue(state.get("wallMissCaptures"))
