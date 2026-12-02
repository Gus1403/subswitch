"""The installed plan-mode footer must not hide a real Fable wall."""
from pathlib import Path
from unittest.mock import patch
from tests.test_subswitchd_unit import SubswitchdTestCase

class PlanWallTests(SubswitchdTestCase):
    def capture(self):
        return (Path(__file__).parent / 'fixtures/claude-fable-plan-wall-0911.txt').read_text()

    def test_real_plan_mode_current_fable_wall_and_empty_prompt(self):
        frame=self.daemon._claude_tui_status_walk(self.capture().splitlines())
        self.assertTrue(frame.wall_is_current)
        self.assertEqual('fable',frame.wall_match.kind)
        self.assertEqual('❯',frame.prompt.strip())

    def test_goal_footer_retains_current_wall_but_not_busy_or_history(self):
        """A goal is an obligation, not proof that the quota wall is stale."""
        capture=(
            "  ⎿  You've hit your Fable 5 limit · resets 9:20pm (Europe/Berlin)\n"
            "     /usage-credits to finish what you're working on.\n"
            "                         new task? /clear to save 10k tokens · ◎ /goal active (11h)\n"
            "────────────────────────\n❯\u00a0\n────────────────────────\n"
            "  Fable 5 | ctx: 10/100 (10%) | master\n"
            "  ⏸ manual mode on · ← for agents\n")
        frame=self.daemon._claude_tui_status_walk(capture.splitlines())
        self.assertTrue(frame.wall_is_current)
        self.assertTrue(frame.background_pending)
        self.assertEqual('fable', frame.wall_match.kind)
        draft=capture.replace('❯\u00a0', '❯ retain this draft')
        draft_frame=self.daemon._claude_tui_status_walk(draft.splitlines())
        self.assertIn('retain this draft', draft_frame.prompt)
        self.assertIsNone(self.daemon.PANE_IDLE_PROMPT_RE.fullmatch(draft_frame.prompt))

        newer_output=capture.replace("                         new task?", "● Task completed.\n                         new task?")
        self.assertFalse(self.daemon._claude_tui_status_walk(newer_output.splitlines()).wall_is_current)

        busy=capture.replace("                         new task?", "✻ Thinking…\n                         new task?")
        self.assertFalse(self.daemon._claude_tui_status_walk(busy.splitlines()).wall_is_current)
        stale=capture.replace(
            "                         new task?", "❯ continue\n● The original task completed.\n                         new task?",
        )
        self.assertFalse(self.daemon._claude_tui_status_walk(stale.splitlines()).wall_is_current)

    def test_plan_footer_does_not_erase_a_draft(self):
        capture=self.capture().replace('❯\u00a0\n','❯ keep this draft\n  and this continuation\n')
        frame=self.daemon._claude_tui_status_walk(capture.splitlines())
        self.assertIn('keep this draft',frame.prompt)
        self.assertIsNone(self.daemon.PANE_IDLE_PROMPT_RE.fullmatch(frame.prompt))

    def test_unknown_plan_status_cannot_become_trusted_chrome(self):
        capture=self.capture().replace('⏸ plan mode on','⏸ plan mode waiting for approval')
        frame=self.daemon._claude_tui_status_walk(capture.splitlines())
        self.assertFalse(frame.wall_is_current)

    def test_explicit_cli_session_id_is_exact_live_ownership(self):
        uid='123e4567-4790-4195-89fd-6b5857bc8c8b'
        for args in [['--session-id',uid],['--session-id='+uid],['-r',uid],['--resume',uid]]:
            with self.subTest(args=args):
                self.assertEqual(uid,self.daemon._claude_resume_uuid(['claude']+args))
        self.assertIsNone(self.daemon._claude_resume_uuid([
            'claude','--resume',uid,'--session-id','123e4567-e89b-12d3-a456-426614174000']))

    def test_only_current_footer_selects_model_and_permissions(self):
        d=self.daemon
        history="● Fable 5.1 and bypass permissions on were mentioned earlier.\n❯\n"
        self.assertIsNone(d._claude_footer_model(history))
        self.assertIsNone(d._claude_footer_permission_mode(history))
        self.assertEqual('plan', d._claude_footer_permission_mode(history+self.capture()))
        self.assertEqual('claude-fable-5-1', d._claude_footer_model(self.capture()))

    def test_current_footer_distinguishes_fable_5_and_5_1(self):
        fable5=self.capture().replace('Fable 5.1 | ctx:', 'Fable 5 | ctx:')
        self.assertEqual('claude-fable-5', self.daemon._claude_footer_model(fable5))
        self.assertEqual('claude-fable-5-1', self.daemon._claude_footer_model(self.capture()))

    def test_current_footer_overrides_stale_launch_model_and_permission(self):
        d=self.daemon; uid='123e4567-4790-4195-89fd-6b5857bc8c8b'
        info=(['claude','--resume',uid,'--model','claude-opus-5',
               '--dangerously-skip-permissions','--effort','high'], '/source')
        args=d._claude_recovery_argv(info,uid,self.capture(),'/source','/target')
        self.assertIn('claude-fable-5-1',args)
        self.assertNotIn('claude-opus-5',args)
        self.assertNotIn('--dangerously-skip-permissions',args)
        self.assertEqual('plan',args[args.index('--permission-mode')+1])
        self.assertIn('high',args)
        self.assertIsNone(d._claude_recovery_argv(None,uid,self.capture(),'/source','/target'))

    def test_attached_uuid_options_replay_the_same_conversation(self):
        uid='123e4567-4790-4195-89fd-6b5857bc8c8b'
        for flag in ('--session-id=', '--resume=', '-r='):
            args=self.daemon._claude_recovery_argv((['claude',flag+uid,
                '--model','claude-fable-5-1','--permission-mode','plan'],'/source'),
                uid,self.capture(),'/source','/target')
            self.assertIsNotNone(args)
            self.assertEqual(['claude','--settings','{"effortLevel":"high"}',
                              '--resume',uid],args[:5])

    def test_current_default_and_accept_edits_do_not_replay_old_bypass(self):
        uid='123e4567-4790-4195-89fd-6b5857bc8c8b'
        info=(['claude','--resume',uid,'--model','claude-fable-5-1','--dangerously-skip-permissions'],'/source')
        for line,mode in [('', 'default'),('  ⏵⏵ accept edits on (shift+tab to cycle)\n','acceptEdits')]:
            cap=self.capture().replace('  ⏸ plan mode on (shift+tab to cycle) · ← for agents\n',line)
            args=self.daemon._claude_recovery_argv(info,uid,cap,'/source','/target')
            self.assertNotIn('--dangerously-skip-permissions',args)
            self.assertEqual(mode,args[args.index('--permission-mode')+1])
        unknown=self.capture().replace('Fable 5.1 | ctx:','Unknown model | ctx:')
        self.assertIsNone(self.daemon._claude_recovery_argv(info,uid,unknown,'/source','/target'))

    def test_variadic_restriction_is_never_discarded_as_original_prompt(self):
        uid='123e4567-4790-4195-89fd-6b5857bc8c8b'
        for flag in ('--disallowedTools','--allowedTools','--add-dir','--mcp-config'):
            args=['claude','--model','claude-fable-5-1',flag,'first','second']
            self.assertIsNone(self.daemon._linux_allocation_resume_argv((args,'/source'),uid,allow_trailing_prompt=True))
        args=['claude','--disallowedTools','Bash','--model','claude-fable-5-1','original prompt']
        replay=self.daemon._linux_allocation_resume_argv((args,'/source'),uid,allow_trailing_prompt=True)
        self.assertIn('Bash',replay);self.assertNotIn('original prompt',replay)

    def test_missing_current_footer_never_replays_stale_permission_mode(self):
        uid='123e4567-4790-4195-89fd-6b5857bc8c8b'
        for mode in [['--dangerously-skip-permissions'], ['--permission-mode','plan']]:
            info=(['claude','--resume',uid,'--model','claude-fable-5-1']+mode,'/source')
            self.assertIsNone(self.daemon._claude_recovery_argv(
                info,uid,'Choose usage option\nenter to confirm · esc to cancel\n','/source','/target'))

    def test_mode_badge_does_not_override_different_home_permission_rules(self):
        uid='123e4567-4790-4195-89fd-6b5857bc8c8b'
        info=(['claude','--resume',uid,'--model','claude-fable-5-1'],'/source')
        with patch.object(self.daemon,'_claude_permission_settings_match',return_value=False):
            self.assertIsNone(self.daemon._claude_recovery_argv(info,uid,self.capture(),'/source','/target'))
