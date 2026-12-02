"""Sanitized native-width regressions from panes 3247, 3244, and 2413."""

from pathlib import Path

from tests.test_subswitchd_unit import SubswitchdTestCase


SEPARATOR = "────────────────────────────────────────────────────────────────"
FOOTER = (
    "  Fable 5.1 | ctx: 111.2k/1000.0k (11%) | sanitized\n"
    "  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents\n"
)
FABLE_WALL = (
    "  ⎿  You've reached your Fable limit. Run\n"
    "     /usage-credits to continue or switch models with\n"
    "     /model.\n"
)
WEEKLY_WALL = (
    "  ⎿  Error during compaction: You've hit your weekly limit · "
    "resets Sep 23, 3pm (Europe/Berlin)\n"
)


def _final_frame(*rows):
    return "\n".join(rows) + "\n" + FOOTER


# The original captures contain unrelated user/work text.  These retain their
# exact native detector frames and widths while replacing that text.
PANE_3247 = FABLE_WALL + _final_frame(
    "✻ Baked for 8m 10s · done 5:28 AM",
    "  ✘ Auto-update failed · Try claude doctor or npm …",
    SEPARATOR + " seo-geo-social-media ─",
    "❯\u00a0",
    SEPARATOR,
)

PANE_3244 = (
    "❯ /compact\n"
    + WEEKLY_WALL
    + _final_frame(
        "● How is Claude doing this session? (optional)",
        "  1: Bad    2: Fine   3: Good   0: Dismiss",
        "✘ Auto-update failed · Try claude doctor or npm i -g "
        "@anthropic-ai/claude-code",
        SEPARATOR + " customers-orchestrator ─",
        "❯\u00a0",
        SEPARATOR,
    )
)

CUADRA_GOAL_WALL = (Path(__file__).parent / "fixtures" /
                    "claude-sample-workspace-goal-wall-0922.txt").read_text()
CUADRA_GOAL_PAUSED = (
    "● Goal paused · the request was rate limited · send a message to retry"
)
CUADRA_GOAL_UPDATER = (
    "✘ Auto-update failed · Try claude doctor or npm i -g "
    "@anthropic-ai/claude-code◎ /goal active (6d)"
)


class ClaudeChromeWidth0922Tests(SubswitchdTestCase):
    def test_billing_installed_update_after_feedback_survey_is_final_chrome(self):
        capture = (
            "  ⎿  You've hit your weekly limit · resets 3pm (Europe/Berlin)\n"
            "     /usage-credits to finish what you’re working on.\n\n"
            "✻ Cogitated for 1s · done 5:19 PM\n\n"
            "● How is Claude doing this session? (optional)\n"
            "  1: Bad    2: Fine   3: Good   0: Dismiss\n"
            "                                                               ✔ Update installed · Restart to apply\n"
            + SEPARATOR + " sample-project ─\n❯\u00a0\n" + SEPARATOR + "\n" + FOOTER
        )
        self.assertIsNotNone(self.daemon._claude_wall_match(capture))
        for suffix in (" unexpected text", "\n● A later answer completed."):
            self.assertIsNone(self.daemon._claude_wall_match(
                capture.replace("Restart to apply", "Restart to apply" + suffix)))
        draft = capture.replace("❯\u00a0", "❯ unsent user text")
        readiness = self.daemon._claude_resume_readiness(draft, "", False, None, "", {})
        self.assertFalse(readiness.ready)
        self.assertFalse(readiness.bare_prompt)

    def test_pane_2413_goal_paused_updater_composition_is_current_but_protected(self):
        """The actual sanitized 2413 tail recognizes its wall without restart authority."""

        self.assertEqual(55, len(CUADRA_GOAL_WALL.splitlines()))
        walked = self.daemon._claude_tui_status_walk(CUADRA_GOAL_WALL.splitlines())
        match = self.daemon._claude_wall_match(CUADRA_GOAL_WALL)

        self.assertTrue(walked.wall_is_current)
        self.assertIsNotNone(match)
        self.assertEqual("fable", match.kind)
        self.assertTrue(walked.background_pending)
        # A goal-active footer preserves the existing restart guard even when
        # the wall is recognized. The actual readiness owner consumes the
        # same walker result before every destructive replacement predicate.
        protected = self.daemon._claude_resume_readiness(
            CUADRA_GOAL_WALL, "", False, None, "", {},
            expected_wall=match.banner,
        )
        self.assertTrue(protected.expected_wall_current)
        self.assertTrue(protected.background_pending)
        self.assertFalse(protected.idle)
        self.assertFalse(protected.ready)

    def test_pane_2413_composition_refuses_non_native_or_live_work(self):
        cases = {
            "newer-answer": CUADRA_GOAL_WALL.replace(
                CUADRA_GOAL_UPDATER,
                "● A newer assistant answer was rendered.\n" + CUADRA_GOAL_UPDATER,
            ),
            "draft": CUADRA_GOAL_WALL.replace("❯\u00a0", "❯ preserve unsent draft"),
            "livechild": CUADRA_GOAL_WALL.replace(
                CUADRA_GOAL_UPDATER,
                "* Waiting for 1 background agent to finish\n" + CUADRA_GOAL_UPDATER,
            ),
            "nested-agent": CUADRA_GOAL_WALL.replace(
                "  ⎿  Sanitized quota output", "● Agent \"nested\" failed:",
            ),
            "running-work-notice": CUADRA_GOAL_WALL.replace(
                CUADRA_GOAL_PAUSED,
                "● Goal check-in: background work still running",
            ),
            "later-background-result": CUADRA_GOAL_WALL.replace(
                CUADRA_GOAL_PAUSED,
                '● Background command "shell" completed (exit code 0)',
            ),
            "unknown-text": CUADRA_GOAL_WALL.replace(
                CUADRA_GOAL_PAUSED,
                "● Future product status: unknown rate-limit rendering",
            ),
        }
        for name, capture in cases.items():
            with self.subTest(name=name):
                walked = self.daemon._claude_tui_status_walk(capture.splitlines())
                self.assertFalse(walked.wall_is_current)
                self.assertIsNone(self.daemon._claude_wall_match(capture))

    def test_quota_paused_notice_wraps_as_one_closed_native_block(self):
        for wrapped in (
            "● Goal paused · the request was rate limited ·\n  send a message to retry",
            "● Goal paused · the request was rate\n  limited · send a message to retry",
        ):
            with self.subTest(wrapped=wrapped):
                capture = CUADRA_GOAL_WALL.replace(CUADRA_GOAL_PAUSED, wrapped)
                walked = self.daemon._claude_tui_status_walk(capture.splitlines())
                self.assertTrue(walked.wall_is_current)
                self.assertTrue(walked.background_pending)
                self.assertIsNotNone(self.daemon._claude_wall_match(capture))
                self.assertIsNone(self.daemon._claude_wall_match(capture.replace(
                    wrapped, wrapped + " arbitrary additional content",
                )))

    def test_synthetic_goal_joined_compact_retains_restart_protection(self):
        capture = PANE_3244.replace(
            "@anthropic-ai/claude-code", "@anthropic-ai/claude-code◎ /goal active (6d)",
        )
        self.assertIsNotNone(self.daemon._claude_failed_compact_match(capture))
        readiness = self.daemon._claude_resume_readiness(
            capture, "", False, None, "", {},
        )
        self.assertTrue(readiness.background_pending)
        self.assertFalse(readiness.idle)
        self.assertFalse(readiness.ready)
        self.assertIsNone(self.daemon._claude_failed_compact_match(
            capture.replace("❯\u00a0", "❯ preserve draft"),
        ))

    def test_pane_3247_narrow_native_updater_frame_is_current(self):
        """Pane 3247 clips the verified notice immediately after ``npm``."""

        widths = (
            "✘ Auto-update failed · Try claude doctor or npm …",
            "✘ Auto-update failed · Try claude doctor or npm i -g …",
            "✘ Auto-update failed · Try claude doctor or npm i -g @anthropic…",
            "✘ Auto-update failed · Try claude doctor or npm i -g "
            "@anthropic-ai/claude-…",
        )
        for updater in widths:
            with self.subTest(updater=updater):
                capture = PANE_3247.replace(
                    "✘ Auto-update failed · Try claude doctor or npm …", updater,
                )
                walked = self.daemon._claude_tui_status_walk(capture.splitlines())
                self.assertTrue(walked.wall_is_current)
                self.assertIsNotNone(self.daemon._claude_wall_match(capture))

    def test_pane_3244_feedback_survey_stays_inside_final_compact_frame(self):
        """Pane 3244 has the full updater plus Claude's bounded survey chrome."""

        self.assertIsNotNone(self.daemon._claude_failed_compact_match(PANE_3244))
        self.assertIsNotNone(self.daemon._claude_wall_match(PANE_3244))

    def test_clipped_updater_never_promotes_quote_progress_or_draft(self):
        for name, capture in {
            "quoted": PANE_3247.replace(
                "  ✘ Auto-update failed", "quoted: ✘ Auto-update failed",
            ),
            "unknown-suffix": PANE_3247.replace(
                "npm …", "npm arbitrary…",
            ),
            "newer-progress": PANE_3247.replace(
                "  ✘ Auto-update failed", "● The original request completed.\n"
                "  ✘ Auto-update failed",
            ),
            "draft": PANE_3247.replace("❯\u00a0", "❯ preserve unsent draft"),
        }.items():
            with self.subTest(name=name):
                walked = self.daemon._claude_tui_status_walk(capture.splitlines())
                self.assertFalse(walked.wall_is_current)
                self.assertIsNone(self.daemon._claude_wall_match(capture))

    def test_compact_does_not_discard_post_error_work_notices(self):
        survey = "● How is Claude doing this session? (optional)\n  1: Bad    2: Fine   3: Good   0: Dismiss"
        for notice in ["● Goal check-in: background work still running", '● Background command "job" completed (exit code 0)']:
            with self.subTest(notice=notice):
                self.assertIsNone(self.daemon._claude_failed_compact_match(PANE_3244.replace(survey, notice)))

    def test_compact_survey_does_not_relax_owned_draft_or_background_guards(self):
        draft = PANE_3244.replace("❯\u00a0", "❯ preserve unsent draft")
        background = PANE_3247.replace(
            FOOTER, FOOTER + "  ◯ persistent monitor: 1 background agent\n",
        )

        self.assertIsNone(self.daemon._claude_failed_compact_match(draft))
        self.assertIsNone(self.daemon._claude_wall_match(draft))
        walked = self.daemon._claude_tui_status_walk(background.splitlines())
        self.assertTrue(walked.background_pending)
