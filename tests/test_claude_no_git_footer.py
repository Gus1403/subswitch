from pathlib import Path
from tests.test_subswitchd_unit import SubswitchdTestCase


class NoGitFooterTests(SubswitchdTestCase):
    def test_installed_no_git_frame_exposes_the_current_wall_and_empty_prompt(self):
        capture = (Path(__file__).parent / 'fixtures/claude-no-git-wall-0910.txt').read_text()
        frame = self.daemon._claude_tui_status_walk(capture.splitlines())
        self.assertTrue(frame.wall_is_current)
        self.assertEqual('❯', frame.prompt.strip())
        self.assertIsNotNone(frame.wall_match)

    def test_branchless_context_chrome_is_closed_to_the_actual_statusline_grammar(self):
        for suffix in ['?', '0.0k/1000.0k', '20.2k/1000.0k (2%)', '20.2k/1000.0k (2%)     /rc failed']:
            with self.subTest(suffix=suffix):
                self.assertIsNotNone(self.daemon.CLAUDE_TUI_FOOTER_RE.fullmatch('  Fable 5.1 | ctx: ' + suffix))
        self.assertIsNone(self.daemon.CLAUDE_TUI_FOOTER_RE.fullmatch('  User instructions | ctx: please continue'))

    def test_a_real_draft_is_preserved_above_branchless_chrome(self):
        capture = (Path(__file__).parent / 'fixtures/claude-no-git-wall-0910.txt').read_text()
        capture = capture.replace('❯\u00a0\n', '❯ keep my unsent draft\n')
        frame = self.daemon._claude_tui_status_walk(capture.splitlines())
        self.assertIn('keep my unsent draft', frame.prompt)

    def test_weekly_date_banner_still_requires_a_helper_and_current_position(self):
        capture = (Path(__file__).parent / 'fixtures/claude-no-git-wall-0910.txt').read_text()
        for altered in [capture.replace('Sep 14,', 'Sep 44,'), capture.replace('12pm', '28pm'), capture.replace('weekly limit', 'weekly advice')]:
            with self.subTest(altered=altered):
                self.assertFalse(self.daemon._claude_tui_status_walk(altered.splitlines()).wall_is_current)
        lines = capture.splitlines()
        self.assertFalse(self.daemon._claude_tui_status_walk([line for line in lines if '/usage-credits' not in line]).wall_is_current)
        lines.insert(16, '● Work continued after the earlier limit.')
        self.assertFalse(self.daemon._claude_tui_status_walk(lines).wall_is_current)

    def test_captured_weekly_reset_date_with_comma_has_exact_deadline(self):
        from datetime import datetime, timezone
        now = datetime(2026, 9, 10, 3, 0, tzinfo=timezone.utc).timestamp()
        expected = datetime(2026, 9, 14, 10, 0, tzinfo=timezone.utc).timestamp()
        self.assertEqual(expected, self.daemon._parse_claude_reset_text('resets Sep 14, 12pm (Europe/Berlin)', now))

    def test_plain_new_task_hint_does_not_hide_current_wall_or_later_reply(self):
        capture = (Path(__file__).parent / 'fixtures/claude-no-git-wall-0910.txt').read_text()
        lines=capture.splitlines()
        lines.insert(29, '                         new task? /clear to save 446.8k tokens')
        self.assertTrue(self.daemon._claude_tui_status_walk(lines).wall_is_current)
        lines[16:16] = ['❯ Continue the task.', '● The requested work is complete.', '  The canary file has been written.']
        frame=self.daemon._claude_tui_status_walk(lines)
        self.assertFalse(frame.wall_is_current)
        self.assertEqual('history:assistant-reply',frame.wall_recognition_reason)
