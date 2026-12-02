"""Claude shows the limit menu with no "You've hit ..." banner (live, 22-25 Nov 2026).

Read as an unknown dialog, two panes sat on it for two days (unsafe-dialog), one
of them a customer session whose wakes all failed.
"""

from pathlib import Path

from tests.test_subswitchd_unit import SubswitchdTestCase

MENU = (Path(__file__).resolve().parent / "fixtures"
        / "claude-limit-menu-no-banner-1125.txt").read_text()


class LimitMenuNoBannerTests(SubswitchdTestCase):
    def test_bannerless_menu_is_the_limit_dialog_with_its_choices(self):
        match = self.d._claude_usage_limit_dialog_match(MENU)
        self.assertIsNotNone(match)
        self.assertTrue(match.kind.startswith("usage-limit-dialog"))
        self.assertEqual({"stop": "1", "wait": "2", "usage-credits": "3"},
                         self.d.claude_usage_limit_dialog_options(MENU))

    def test_other_menus_are_not_limit_dialogs(self):
        other = MENU.replace("Stop and wait for limit to reset", "Keep editing")
        other = other.replace("Wait here, then continue automatically shortly", "Discard")
        self.assertIsNone(self.d._claude_usage_limit_dialog_match(other))

    def test_menu_must_be_the_current_screen(self):
        self.assertIsNone(self.d._claude_usage_limit_dialog_match(MENU + "\n❯ hola\n"))


if __name__ == "__main__":
    import unittest
    unittest.main()
