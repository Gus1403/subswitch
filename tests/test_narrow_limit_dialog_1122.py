"""A 40-column pane wraps the limit dialog's choices (live capture, 2026-11-22)."""

from tests.test_subswitchd_unit import SubswitchdTestCase


DIALOG = """\
❯ responde solo: hola
  ⎿  You've hit your weekly limit ·
     resets Nov 28, 12pm (Europe/Berlin)


▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔
  What do you want to do?

  ❯ 1. Stop and wait for limit to
       reset
    2. Wait here, then continue
       automatically at Nov 28, 12pm
    3. Switch to usage credits

  Enter to confirm · Esc to cancel
"""


class NarrowLimitDialogTests(SubswitchdTestCase):
    def test_wrapped_choices_keep_their_numbers(self):
        self.assertEqual({"stop": "1", "wait": "2", "usage-credits": "3"},
                         self.d.claude_usage_limit_dialog_options(DIALOG))

    def test_wrapped_dialog_is_the_current_limit_dialog(self):
        match = self.d._claude_usage_limit_dialog_match(DIALOG)
        self.assertIsNotNone(match)
        self.assertTrue(match.kind.startswith("usage-limit-dialog"))

    def test_wrapped_toggle_never_becomes_wait(self):
        toggled = DIALOG.replace("Wait here, then continue\n       automatically at Nov 28, 12pm",
                                 "Don't continue\n       automatically")
        options = self.d.claude_usage_limit_dialog_options(toggled)
        self.assertEqual("2", options.get("cancel-auto"))
        self.assertNotIn("wait", options)

    def test_text_outside_the_choice_column_is_not_joined(self):
        loose = DIALOG.replace("       automatically at", "  automatically at")
        self.assertNotIn("wait", self.d.claude_usage_limit_dialog_options(loose))


if __name__ == "__main__":
    import unittest
    unittest.main()
