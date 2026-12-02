"""Claude Code 2.1.3xx adds "· clau.de/wrap-up" to the native wait banner (live, 2026-11-23).

Read as an unknown Esc dialog, every walled pane was refused as unsafe-dialog and never moved.
"""

from pathlib import Path

from tests.test_subswitchd_unit import SubswitchdTestCase

FIXTURES = Path(__file__).resolve().parent / "fixtures"


class NativeWaitWrapUpTests(SubswitchdTestCase):
    def capture(self, name):
        return (FIXTURES / name).read_text()

    def test_wide_and_narrow_banners_are_native_waits(self):
        for name in ("claude-native-wait-wrapup-1123.txt",
                     "claude-native-wait-wrapup-narrow-1123.txt"):
            with self.subTest(name=name):
                match = self.d._claude_native_wait_match(self.capture(name))
                self.assertIsNotNone(match)
                self.assertNotIn("wrap-up", match.banner)
                self.assertIn("Continuing automatically at 3:20am", match.banner)

    def test_different_reset_and_continue_times_stay_unrecognized(self):
        text = self.capture("claude-native-wait-wrapup-1123.txt").replace(
            "Continuing automatically at 3:20am", "Continuing automatically at 4:20am")
        self.assertIsNone(self.d._claude_native_wait_match(text))


if __name__ == "__main__":
    import unittest
    unittest.main()
