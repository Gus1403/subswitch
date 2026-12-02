from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "daemon"))
import subswitchd as d

UUID = "123e4567-6745-465b-8014-17b0bf842547"


def capture(footer):
    return "\n".join(("─" * 40, "❯ ", "─" * 40,
                      "  ⚠ Usage limit reached · continuing automatically at Oct 2",
                      footer, "  ⏵⏵ bypass permissions on", ""))


class SonnetFooterModel(unittest.TestCase):
    def test_sonnet_footers_map_to_their_models(self):
        self.assertEqual("claude-sonnet-5-5", d._claude_footer_model(
            capture("  Sonnet 5.5 | ctx: 12.0k/200.0k (6%) | master")))
        self.assertEqual("claude-sonnet-5-5", d._claude_footer_model(
            capture("  Sonnet 5.5 (1M context) | ctx: 1k/1000k (0%) | main | 5h 3% · 7d 20%")))
        self.assertEqual("claude-sonnet-5", d._claude_footer_model(
            capture("  Sonnet 5 | ctx: 1k/200k (0%) | main")))
        self.assertFalse(d._claude_footer_model_unrecognized(
            capture("  Sonnet 5.5 | ctx: 12.0k/200.0k (6%) | master")))

    def test_walled_sonnet_session_keeps_its_model_on_recovery(self):
        cap = capture("  Sonnet 5.5 | ctx: 12.0k/200.0k (6%) | master")
        for argv in (["/usr/bin/claude", "--model", "claude-sonnet-5-5",
                      "--permission-mode", "bypassPermissions", "--resume", UUID],
                     ["/usr/bin/claude", "--resume", UUID]):
            for default in (True, False):
                args = d._claude_recovery_argv(
                    (argv, "/tmp/src"), UUID, cap, "/tmp/src", "/tmp/dst",
                    allow_bare_resume_picker=True, default_model_if_unknown=default)
                self.assertIsNotNone(args)
                self.assertEqual("claude-sonnet-5-5", args[args.index("--model") + 1])
                self.assertIn(UUID, args)

    def test_unknown_family_still_refuses(self):
        self.assertTrue(d._claude_footer_model_unrecognized(
            capture("  Mystery 9 | ctx: 1k/200k (0%) | main")))


if __name__ == "__main__":
    unittest.main()
