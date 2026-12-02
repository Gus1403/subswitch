from tests.test_subswitchd_unit import SubswitchdTestCase

CAPTURE = "  ⎿ \xa0You've reached your Fable limit. Run /usage-credits to continue or switch models with /model.\n\n✻ Crunched for 0s · done 5:39 AM\n\n● How is Claude doing this session? (optional)\n  1: Bad    2: Fine   3: Good   0: Dismiss\n                                                                                ✘ Auto-update failed · Try claude doctor or npm i -g @anthropic-ai/claude-code\n─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────── sanitized-session ─\n❯\xa0\n────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────\n  Fable 5.1 | ctx: 505.6k/1000.0k (51%) | master\n  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents\n"

class UpdaterSurveyBoundaryTests(SubswitchdTestCase):
    def test_exact_native_survey_updater_tail(self):
        self.assertIsNotNone(self.daemon._claude_wall_match(CAPTURE))

    def test_newer_answer_still_prevents_recovery(self):
        frame = CAPTURE.replace("● How is", "● Already answered.\n\n● How is")
        self.assertIsNone(self.daemon._claude_wall_match(frame))
