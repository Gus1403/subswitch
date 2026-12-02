"""Read-only observation lifecycle regressions from durable recovery review."""
import sys
import tempfile
import json
import unittest
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'daemon'))
import subswitchd
from health import assess


def setUpModule():
    # Never the live ~/.config/subswitch: these tests persist and lock through the path globals.
    import tempfile
    from unittest.mock import patch
    global _ISOLATED_CONFIG, _ISOLATED_PATCHES
    _ISOLATED_CONFIG = tempfile.TemporaryDirectory()
    _ISOLATED_PATCHES = [patch.object(subswitchd, name, value)
                         for name, value in subswitchd.subswitch_paths(_ISOLATED_CONFIG.name).items()]
    for isolated in _ISOLATED_PATCHES:
        isolated.start()


def tearDownModule():
    for isolated in reversed(_ISOLATED_PATCHES):
        isolated.stop()
    _ISOLATED_CONFIG.cleanup()


def native_codex_capture(text):
    return text.replace('› Ask Codex to do anything',
                        '\x1b[1m›\x1b[0m \x1b[2mAsk Codex to do anything\x1b[0m')


class QuotaObservationLifecycleTests(unittest.TestCase):
    def test_codex_empty_editor_with_title_is_idle_but_draft_is_not(self):
        log = type('Log', (), {'write': lambda *a: None})()
        for text, ready in [('› Ask Codex to do anything\n\n  A session title', True),
                            ('› My unsent request\n\n  A session title', False),
                            ('›\n  unfinished multiline draft\n\n  A session title', False)]:
            self.assertEqual(ready, subswitchd._codex_pane_resume_ready({'pane': '%1', 'agentPid': '1', 'screenCapture': text, 'screenCaptureStyled': native_codex_capture(text)}, {}, subswitchd.default_state(), 1000, log, {'1': {'argv': ['codex']}}))

    def test_codex_native_idle_footer_ignores_historical_busy_prose(self):
        """Only the terminal prompt region can describe the current editor."""

        log = type('Log', (), {'write': lambda *a: None})()
        capture = (
            '• The earlier tool is running no longer; its result was saved.\n'
            '› Ask Codex to do anything\n\n'
            '  Check account status\n'
        )
        self.assertTrue(subswitchd._codex_pane_resume_ready(
            {'pane': '%1', 'agentPid': '1', 'agentStartedAt': 10,
             'screenCapture': capture, 'screenCaptureStyled': native_codex_capture(capture)}, {}, subswitchd.default_state(), 1000,
            log, {'1': {'argv': ['codex'], 'start_time': 10}},
        ))

    def test_queued_input_mention_in_prose_is_not_a_native_queue(self):
        log = type('Log', (), {'write': lambda *a: None})()
        capture = '• Earlier we discussed queued follow-up inputs.\n› Ask Codex to do anything\n\n  session-title\n'
        self.assertTrue(subswitchd._codex_pane_resume_ready(
            {'pane': '%1', 'agentPid': '1', 'screenCapture': capture,
             'screenCaptureStyled': native_codex_capture(capture)},
            {}, subswitchd.default_state(), 1000, log, {'1': {'argv': ['codex']}},
        ))

    def test_codex_live_status_above_empty_composer_remains_busy(self):
        log = type('Log', (), {'write': lambda *a: None})()
        for prompt in ('›', '› Ask Codex to do anything'):
            capture = '• Working (12s • esc to interrupt)\n\n' + prompt + '\n\n  session-title\n'
            self.assertFalse(subswitchd._codex_pane_resume_ready(
                {'pane': '%1', 'agentPid': '1', 'screenCapture': capture, 'screenCaptureStyled': native_codex_capture(capture)},
                {}, subswitchd.default_state(), 1000, log,
                {'1': {'argv': ['codex']}},
            ))

    def test_literal_placeholder_draft_is_not_the_dim_native_placeholder(self):
        log = type('Log', (), {'write': lambda *a: None})()
        capture = '› Ask Codex to do anything\n\n  My unsent second paragraph\n'
        styled = '\x1b[1m›\x1b[0m Ask Codex to do anything\n\n  My unsent second paragraph\n'
        self.assertFalse(subswitchd._codex_pane_resume_ready(
            {'pane': '%1', 'agentPid': '1', 'screenCapture': capture,
             'screenCaptureStyled': styled}, {}, subswitchd.default_state(), 1000,
            log, {'1': {'argv': ['codex']}},
        ))

    def test_indented_quoted_codex_composer_is_not_idle_authority(self):
        log = type('Log', (), {'write': lambda *a: None})()
        self.assertFalse(subswitchd._codex_pane_resume_ready(
            {'pane': '%1', 'agentPid': '1', 'screenCapture':
             '  › Ask Codex to do anything\n  quoted transcript continuation\n'},
            {}, subswitchd.default_state(), 1000, log, {'1': {'argv': ['codex']}},
        ))

    def test_codex_idle_editor_above_unused_terminal_rows(self):
        log = type('Log', (), {'write': lambda *a: None})()
        capture = '› Ask Codex to do anything\n\n  canary-session\n' + '\n' * 40
        self.assertTrue(subswitchd._codex_pane_resume_ready(
            {'pane': '%1', 'agentPid': '1', 'screenCapture': capture, 'screenCaptureStyled': native_codex_capture(capture)},
            {}, subswitchd.default_state(), 1000, log, {'1': {'argv': ['codex']}},
        ))

    def test_codex_stable_runtime_identity_does_not_prove_service_idle(self):
        """An app-server can execute inference in-process without descendants."""

        log = type('Log', (), {'write': lambda *a: None})()
        hit = {
            'pane': '%1', 'agentPid': '1', 'agentStartedAt': 10,
            'screenCapture': '› Ask Codex to do anything\n\n  Check account status\n',
        }
        hit['screenCaptureStyled'] = native_codex_capture(hit['screenCapture'])
        service = {
            '1': {'argv': ['codex'], 'start_time': 10},
            '2': {'parent': '1', 'argv': ['codex', 'app-server'],
                  'executable': '/usr/bin/codex', 'start_time': 20},
        }
        pane_state = {}
        self.assertFalse(subswitchd._codex_pane_resume_ready(
            hit, pane_state, subswitchd.default_state(), 1000, log, service,
        ))
        self.assertFalse(subswitchd._codex_pane_resume_ready(
            hit, pane_state, subswitchd.default_state(), 1001, log, service,
        ))

        changed_identity = {
            **service,
            '2': {**service['2'], 'start_time': 21},
        }
        self.assertFalse(subswitchd._codex_pane_resume_ready(
            hit, pane_state, subswitchd.default_state(), 1002, log,
            changed_identity,
        ))

    def test_codex_exact_idle_code_mode_host_does_not_block_resume_readiness(self):
        """Only the installed runtime sibling may persist below an idle Codex TUI."""

        log = type('Log', (), {'write': lambda *a: None})()
        codex = '/opt/codex/vendor/bin/codex'
        runtime = '/opt/codex/vendor/bin/codex-code-mode-host'
        capture = '› Ask Codex to do anything\n\n  session-title\n'
        inventory = {
            '1': {'argv': [codex, 'resume', 'uuid'], 'executable': codex,
                  'start_time': 10},
            '2': {'parent': '1', 'argv': [runtime], 'executable': runtime,
                  'start_time': 11},
        }
        for marker in ('\x1b[1m', '\x1b[0;1m'):
            with self.subTest(marker=marker):
                hit = {
                    'pane': '%1', 'agentPid': '1', 'agentStartedAt': 10,
                    'screenCapture': capture,
                    'screenCaptureStyled': capture.replace(
                        '› Ask Codex to do anything',
                        marker + '›\x1b[0m \x1b[2mAsk Codex to do anything\x1b[0m',
                    ),
                }
                self.assertTrue(subswitchd._codex_pane_resume_ready(
                    hit, {}, subswitchd.default_state(), 1000, log, inventory,
                ))

        for name, changed in {
            'wrong-executable': {
                '2': {'parent': '1', 'argv': ['/tmp/codex-code-mode-host'],
                      'executable': '/tmp/codex-code-mode-host'},
            },
            'runtime-with-tool-child': {
                '3': {'parent': '2', 'argv': ['/usr/bin/python3', 'tool.py'],
                      'executable': '/usr/bin/python3'},
            },
        }.items():
            with self.subTest(name=name):
                protected = {**inventory, **changed}
                self.assertFalse(subswitchd._codex_pane_resume_ready(
                    hit, {}, subswitchd.default_state(), 1000, log, protected,
                ))
        self.assertFalse(subswitchd._codex_pane_resume_ready(
            {**hit, 'screenCapture': '• Working (12s • esc to interrupt)\n\n' + capture},
            {}, subswitchd.default_state(), 1000, log, inventory,
        ))
        self.assertFalse(subswitchd._codex_pane_resume_ready(
            {**hit, 'screenCapture': '›\n  unfinished multiline draft\n'},
            {}, subswitchd.default_state(), 1000, log, inventory,
        ))

    def test_codex_quota_screen_resolves_runtime_pid_then_idle_readiness(self):
        """The exact quota capture must reach the installed idle runtime rule."""

        log = type('Log', (), {'write': lambda *a: None})()
        codex = '/opt/codex/vendor/bin/codex'
        runtime = '/opt/codex/vendor/bin/codex-code-mode-host'
        plain = 'ERROR: ' + subswitchd.USAGE_LIMIT_TEXT + (
            '\n\n› Ask Codex to do anything\n\n  session-title\n'
        )
        inventory = {
            '1': {'argv': [codex, 'resume', 'uuid'], 'executable': codex,
                  'start_time': 10},
            '2': {'parent': '1', 'argv': [runtime], 'executable': runtime,
                  'start_time': 11},
        }
        with patch.object(subswitchd, 'run_command', side_effect=[
                (0, '%1\tcodex\t1\t0\tsession\n', ''),
                (0, native_codex_capture(plain), ''),
            ]), patch.object(subswitchd, 'pane_codex_session', return_value='uuid'):
            hits = subswitchd.scan_codex_panes(
                subswitchd.default_state(), 1000, log,
                inventory_source=lambda: inventory,
            )
        self.assertEqual(1, len(hits))
        self.assertEqual('1', hits[0]['agentPid'])
        self.assertTrue(subswitchd._codex_pane_resume_ready(
            hits[0], {}, subswitchd.default_state(), 1000, log, inventory,
        ))

    def test_codex_live_tool_unknown_child_and_draft_remain_busy(self):
        log = type('Log', (), {'write': lambda *a: None})()
        base = {
            'pane': '%1', 'agentPid': '1', 'agentStartedAt': 10,
            'screenCapture': '› Ask Codex to do anything\n\n  Check account status\n',
        }
        base['screenCaptureStyled'] = native_codex_capture(base['screenCapture'])
        cases = {
            'live-tool': {
                '1': {'argv': ['codex'], 'start_time': 10},
                '2': {'parent': '1', 'argv': ['node', 'build.js'],
                      'executable': '/usr/bin/node', 'start_time': 20},
            },
            'unknown-child': {
                '1': {'argv': ['codex'], 'start_time': 10},
                '2': {'parent': '1', 'argv': ['node', '/tmp/context-mcp/server.js'],
                      'executable': '/usr/bin/node', 'start_time': 20},
            },
        }
        for name, inventory in cases.items():
            with self.subTest(name=name):
                self.assertFalse(subswitchd._codex_pane_resume_ready(
                    base, {}, subswitchd.default_state(), 1000, log, inventory,
                ))
        self.assertFalse(subswitchd._codex_pane_resume_ready(
            {**base, 'screenCapture': '› Preserve this unsent draft\n\n  Check account status\n'},
            {}, subswitchd.default_state(), 1000, log, {
                '1': {'argv': ['codex'], 'start_time': 10},
            },
        ))

    def test_fresh_capture_retains_style_from_same_observation(self):
        log = type('Log', (), {'write': lambda *a: None})()
        styled = native_codex_capture('› Ask Codex to do anything\n\n  session-title\n')
        with patch.object(subswitchd, 'run_command', return_value=(0, styled, '')) as command:
            self.assertTrue(subswitchd._fresh_codex_pane_resume_ready(
                {'pane': '%1', 'agentPid': '1'}, {}, subswitchd.default_state(),
                1000, log, lambda: {'1': {'argv': ['codex']}},
            ))
        self.assertIn('-e', command.call_args.args[0])

    def test_styled_scan_keeps_plain_quota_fingerprint(self):
        log = type('Log', (), {'write': lambda *a: None})()
        plain = "ERROR: You've hit your usage limit\n\n› Ask Codex to do anything\n\n  session-title\n"
        styled = native_codex_capture(plain)
        with patch.object(subswitchd, 'run_command', side_effect=[
                (0, '%1\tcodex\t1\t0\tsession\n', ''), (0, styled, '')]), \
                patch.object(subswitchd, 'pane_codex_session', return_value='uuid'):
            hits = subswitchd.scan_codex_panes(
                subswitchd.default_state(), 1000, log,
                inventory_source=lambda: {'1': {'argv': ['codex']}},
            )
        self.assertEqual(1, len(hits))
        self.assertEqual(plain, hits[0]['screenCapture'])
        self.assertEqual(styled, hits[0]['screenCaptureStyled'])

    def test_actual_codex_quota_banner_is_current_but_not_after_new_work(self):
        banner = "■ You've hit your usage limit. Visit https://chatgpt.com/codex/settings/usage to purchase\nmore credits or try again at Sep 16th, 2026 12:59 AM."
        self.assertIsNotNone(subswitchd.pane_message_offset(banner + '\n\n› Ask Codex to do anything\n\n  Session title', 10))
        self.assertIsNone(subswitchd.pane_message_offset(banner + '\n\n• New work completed\n\n› Ask Codex to do anything', 10))

    def test_codex_reset_offer_does_not_hide_current_quota_wall(self):
        banner = "■ You've hit your usage limit. Visit https://chatgpt.com/codex/settings/usage to purchase more credits or try again at Sep 19th, 2026 10:40 AM."
        helper = "• You have 2 usage limit resets available. Run /usage to use one."
        expected = subswitchd.pane_message_offset(banner + '\n\n› \n', 0)
        for offer in (helper, helper.replace(' Run', '\n  Run')):
            self.assertEqual(expected, subswitchd.pane_message_offset(banner + '\n\n' + offer + '\n\n› \n', 0))
        for later in ('• New work completed', '• The tool says: ' + helper, '› explain this quota banner', '• Ready'):
            self.assertIsNone(subswitchd.pane_message_offset(banner + '\n\n' + later + '\n\n' + helper + '\n\n› \n', 0))

    def test_session_identity_uses_held_file_in_actual_home(self):
        uuid = '123e4567-e89b-12d3-a456-426614174000'
        home = '/tmp/codex-secondary'
        path = home + '/sessions/2026/09/11/rollout-2026-09-11T06-00-00-' + uuid + '.jsonl'
        inventory = {'900': {'argv': ['codex'], 'executable': '/bin/codex', 'environment': ['CODEX_HOME=' + home],
                            'open_paths': [path], 'age_seconds': 50}}
        self.assertEqual(uuid, subswitchd.pane_codex_session('900', 1000, inventory))
        inventory['900']['open_paths'] = []
        self.assertIsNone(subswitchd.pane_codex_session('900', 1000, inventory))

    def test_disappeared_unconfirmed_resume_remains_visible_to_health(self):
        state = subswitchd.default_state()
        state['updatedAt'] = 1000
        state['panes']['%1'] = {'resumeObservation': {'status': 'dispatched', 'dispatchedAt': 500, 'sessionId': 'uuid'}}
        with patch.object(subswitchd, 'run_command', return_value=(1, '', 'no server running')):
            subswitchd.scan_codex_panes(state, 1000, type('Log', (), {'write': lambda *a: None})())
        self.assertIn('%1', state['panes'])
        self.assertTrue(any(issue['key'] == 'codex-resume:%1' and issue['kind'] == 'continuation-unconfirmed'
                            for issue in assess(state, None, 1000, 1000)))

    def test_reused_pane_cannot_retain_previous_process_wait_when_capture_fails(self):
        state = subswitchd.default_state()
        state['claudeQuotaWaits'] = {'%1': {'agentPid': 'old', 'home': '/tmp/old', 'observedAt': 1}}
        line = '%1\t900\tclaude\t0\twork\t0\t/tmp\t@1\tclaude\t$1\n'
        with patch.object(subswitchd, 'run_command', side_effect=[(0, line, ''), (1, '', 'capture failed')]), \
             patch.object(subswitchd, '_pane_claude_info', return_value={'home': '/tmp/new', 'claudePid': '900'}), \
             patch.object(subswitchd, '_claude_process_birth', return_value=900.0), \
             patch.object(subswitchd, 'claude_live_uuid', return_value=('', '')):
            subswitchd.scan_claude_panes(state, 1000, type('Log', (), {'write': lambda *a: None})(), inventory_source=lambda: {})
        self.assertNotIn('%1', state['claudeQuotaWaits'])

    def test_resume_is_credited_only_for_new_work_in_exact_conversation(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'rollout.jsonl'
            path.write_text(json.dumps({'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant'}}) + '\n')
            state = subswitchd.default_state()
            pane = {'resumeObservation': {'status': 'dispatched', 'sessionId': 'uuid', 'targetHome': tmp,
                    'transcriptPath': str(path), 'offset': path.stat().st_size,
                    'sourceAgentPid': '1', 'sourceAgentStartedAt': 1, 'dispatchedAt': 1000}}
            hit = {'pane': '%1', 'sessionId': 'uuid', 'home': tmp, 'transcriptPath': str(path), 'agentPid': '2', 'agentStartedAt': 2}
            log = type('Log', (), {'write': lambda *a: None})()
            subswitchd._confirm_codex_resume_progress(hit, pane, state, 1001, log)
            self.assertEqual('dispatched', pane['resumeObservation']['status'])
            with path.open('a') as stream:
                stream.write(json.dumps({'type': 'response_item', 'payload': {'type': 'custom_tool_call_output'}}) + '\n')
            subswitchd._confirm_codex_resume_progress(dict(hit, sessionId='other'), pane, state, 1002, log)
            self.assertEqual('dispatched', pane['resumeObservation']['status'])
            subswitchd._confirm_codex_resume_progress(hit, pane, state, 1002, log)
            self.assertEqual('confirmed', pane['resumeObservation']['status'])
            self.assertEqual(1, state['operationalCounters']['panes_resumed'])
            subswitchd._confirm_codex_resume_progress(hit, pane, state, 1003, log)
            self.assertEqual(1, state['operationalCounters']['panes_resumed'])

    def test_real_wait_footer_with_credit_helper_is_current(self):
        screen = '  ⚠ Usage limit reached · continuing automatically at 8:30am · esc to cancel\n  ⚠ /usage-credits to continue now\n  Fable 5.1 | ctx: 431.8k/1000.0k (43%) | master\n  ⏵⏵ bypass permissions on · 1 shell, 2 monitors · ← for agents'
        self.assertTrue(subswitchd._claude_usage_limit_waiting(screen))

    def test_node_claude_and_sibling_worker_cannot_donate_pane_to_codex(self):
        for nested in (True, False):
            inventory = {'900': {'argv': ['bash'], 'executable': '/bin/bash'},
                         '901': {'argv': ['node', '/opt/@anthropic-ai/claude-code/cli.js' if nested else 'worker.js'], 'executable': '/usr/bin/node', 'parent': '900'},
                         '902': {'argv': ['codex', 'exec'], 'executable': '/bin/codex', 'parent': '901' if nested else '900'}}
            with patch.object(subswitchd, 'run_command', return_value=(0, '%1\tnode\t900\t0\twork\n', '')) as command:
                hits = subswitchd.scan_codex_panes(subswitchd.default_state(), 1000, type('Log', (), {'write': lambda *a: None})(), inventory_source=lambda: inventory)
            self.assertEqual([], hits)
            self.assertEqual(1, command.call_count)

    def test_darwin_codex_inventory_retains_its_actual_home(self):
        ps = '900 501 1 10 codex codex resume test-session'
        def command(argv, **kwargs):
            if argv[:2] == ['ps', 'eww']:
                return 0, 'codex resume test-session CODEX_HOME=/tmp/codex-secondary', ''
            return 0, '', ''
        with patch.object(subswitchd, 'run_command', side_effect=command):
            inventory = subswitchd._darwin_claude_inventory(Path('/tmp/bin'), 999, 501, ps, include_resume_evidence=True)
        self.assertIn('CODEX_HOME=/tmp/codex-secondary', inventory['900']['environment'])
        self.assertEqual(str(Path('/tmp/codex-secondary').resolve()), subswitchd._pane_codex_home('900', inventory))

    def test_own_resume_wrapper_is_not_another_session_holder(self):
        uuid = '123e4567-e89b-12d3-a456-426614174000'
        wrapper = {'argv': ['node', '/opt/@openai/codex/bin/codex.js', 'resume', uuid],
                   'executable': '/usr/bin/node', 'parent': '1', 'open_paths': []}
        inventory = {'902': wrapper, '903': {'argv': ['codex', 'resume', uuid],
                      'executable': '/bin/codex', 'parent': '902', 'open_paths': []}}
        self.assertEqual((None, True), subswitchd._codex_rollout_peer({'agentPid': '903'}, uuid, inventory))
        inventory['904'] = dict(wrapper)
        peer, known = subswitchd._codex_rollout_peer({'agentPid': '903'}, uuid, inventory)
        self.assertTrue(known)
        self.assertIn('pid=904', peer)

    def test_wait_from_history_or_cancelled_wait_is_not_current(self):
        wait = "● Usage limit reached · continuing automatically at 8:30am · esc or type to cancel"
        self.assertTrue(subswitchd._claude_usage_limit_waiting(wait))
        self.assertFalse(subswitchd._claude_usage_limit_waiting(wait + "\n● Automatic continue cancelled\n❯"))
        self.assertFalse(subswitchd._claude_usage_limit_waiting(wait + "\nDone working\n❯"))

    def test_claude_foreground_with_codex_exec_child_is_not_codex_pane(self):
        inventory = {'900': {'argv': ['claude'], 'executable': '/bin/claude'},
                     '901': {'argv': ['codex', 'exec'], 'executable': '/bin/codex', 'parent': '900'}}
        with patch.object(subswitchd, 'run_command', return_value=(0, '%1\tclaude\t900\t0\twork\n', '')) as command:
            hits = subswitchd.scan_codex_panes(subswitchd.default_state(), 1000, type('Log', (), {'write': lambda *a: None})(), inventory_source=lambda: inventory)
        self.assertEqual([], hits)
        self.assertEqual(1, command.call_count)

    def test_absent_server_clears_wait_but_connectivity_failure_preserves_uncertainty(self):
        for error, retained in [('no server running', False), ('failed to connect', True)]:
            with self.subTest(error=error):
                state = {'claudeQuotaWaits': {'%1': {'observedAt': 1}}}
                with patch.object(subswitchd, 'run_command', return_value=(1, '', error)):
                    subswitchd.scan_claude_panes(state, 2, type('Log', (), {'write': lambda *a: None})())
                self.assertEqual(retained, bool(state.get('claudeQuotaWaits')))

class RecoveryCompletionTests(unittest.TestCase):
    def setUp(self):
        self.log = type('Log', (), {'write': lambda *a: None})()

    def test_slow_exit_keeps_pending_and_never_sends_second_interrupt(self):
        state = subswitchd.default_state()
        hit = {'pane': '%1', 'sessionId': 'uuid', 'fingerprint': 'wall', 'agentPid': '10'}
        state['panes']['%1'] = {'resumeObservation': {'status': 'source-exit-pending', 'sessionId': 'uuid', 'sourceAgentPid': '10', 'startedAt': 100}}
        with patch.object(subswitchd, 'run_command') as command:
            moved = subswitchd.resume_panes([hit], '/target', {'_resumeMode': 'enforce'}, state, 101, True, True, self.log, inventory_source=lambda: {'10': {'argv': ['codex']}})
        self.assertEqual([], moved)
        command.assert_not_called()
        self.assertEqual('source-exit-pending', state['panes']['%1']['resumeObservation']['status'])

    def test_no_forced_respawn_of_returned_shell(self):
        state = subswitchd.default_state()
        hit = {'pane': '%1', 'sessionId': 'uuid', 'fingerprint': 'wall', 'agentPid': '10'}
        state['panes']['%1'] = {'resumeObservation': {'status': 'source-exit-pending', 'sessionId': 'uuid', 'sourceAgentPid': '10'}}
        with patch.object(subswitchd, 'run_command', return_value=(0, '%1\t20\t0', '')) as command, \
             patch.object(subswitchd, '_codex_rollout_peer', return_value=(None, True)), \
             patch.object(subswitchd, '_direct_process_birth', return_value=('absent', None)):
            self.assertFalse(subswitchd._finish_codex_resume(hit, '/target', {}, state, 100, self.log, None, lambda: {}))
        self.assertEqual(1, command.call_count)
        self.assertEqual('display-message', command.call_args.args[0][1])

    def test_pending_intent_survives_dead_pane_scan_and_retries(self):
        state = subswitchd.default_state()
        hit = {'pane': '%1', 'sessionId': 'uuid', 'fingerprint': 'wall', 'agentPid': '10'}
        state['panes']['%1'] = {'resumeObservation': {'status': 'source-exit-pending', 'sessionId': 'uuid', 'sourceHit': hit}}
        with patch.object(subswitchd, 'run_command', return_value=(0, '%1\tbash\t10\t0\twork\n', '')):
            hits = subswitchd.scan_codex_panes(state, 100, self.log)
        self.assertEqual([{**hit, 'savedAttemptPending': True}], hits)

    def test_codex_failed_or_empty_completion_does_not_confirm_recovery(self):
        for payload in (
            {'type': 'task_complete', 'last_agent_message': None,
             'error': {'codex_error_info': 'usage_limit_exceeded',
                       'message': "You've hit your usage limit."}},
            {'type': 'task_complete', 'last_agent_message': None},
            {'type': 'task_complete', 'last_agent_message': 'old text',
             'error': {'codex_error_info': 'other'}},
        ):
            with self.subTest(payload=payload), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / 'rollout.jsonl'
                path.write_text(json.dumps({'type': 'event_msg', 'payload': payload}) + '\n')
                state = subswitchd.default_state()
                pane = {'resumeObservation': {'status': 'dispatched', 'offset': 0,
                        'transcriptPath': str(path)}}
                subswitchd._confirm_codex_resume_progress(
                    {'pane': '%1', 'processExited': True}, pane, state, 100, self.log)
                self.assertEqual('dispatched', pane['resumeObservation']['status'])
                self.assertEqual(0, state.get('operationalCounters', {}).get('panes_resumed', 0))

    def test_successful_completion_with_answer_confirms_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'rollout.jsonl'
            path.write_text(json.dumps({'type': 'event_msg', 'payload': {
                'type': 'task_complete', 'last_agent_message': 'Task result',
                'error': None}}) + '\n')
            state = subswitchd.default_state()
            pane = {'resumeObservation': {'status': 'dispatched', 'offset': 0,
                    'sessionId': 'session-1', 'targetHome': str(Path(tmp)),
                    'sourceAgentPid': 'old', 'sourceAgentStartedAt': 1,
                    'transcriptPath': str(path)}}
            subswitchd._confirm_codex_resume_progress(
                {'pane': '%1', 'sessionId': 'session-1', 'home': str(Path(tmp)),
                 'transcriptPath': str(path), 'agentPid': 'new',
                 'agentStartedAt': 2, 'processExited': False},
                pane, state, 100, self.log)
            self.assertEqual('confirmed', pane['resumeObservation']['status'])
            self.assertEqual(1, state['operationalCounters']['panes_resumed'])

    def test_exited_process_cannot_confirm_saved_dispatch_without_live_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'rollout.jsonl'
            path.write_text(json.dumps({'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant'}}) + '\n')
            state = subswitchd.default_state()
            pane = {'resumeObservation': {'status': 'dispatched', 'offset': 0, 'transcriptPath': str(path)}}
            subswitchd._confirm_codex_resume_progress({'pane': '%1', 'processExited': True}, pane, state, 100, self.log)
            self.assertEqual('dispatched', pane['resumeObservation']['status'])
            self.assertEqual(0, state['operationalCounters']['panes_resumed'])

    def test_resume_preserves_explicit_permissions_without_persisting_secret_configs(self):
        args = ['codex', '-m', 'gpt-5.6-terra', '-a', 'never', '-s', 'read-only', '-c', 'model_reasoning_effort="high"', '-c', 'secret="not-a-real-secret"', 'resume', 'uuid', 'prompt']
        self.assertEqual(['-m', 'gpt-5.6-terra', '-a', 'never', '-s', 'read-only', '-c', 'model_reasoning_effort="high"'], subswitchd._codex_resume_launch_args(args))


class StructuredCodexWallReceiptTests(unittest.TestCase):
    UUID = '123e4567-e89b-12d3-a456-426614174000'

    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.home = Path(self.tempdir.name) / 'codex-source'
        self.path = self.home / 'sessions/2026/09/21' / (
            'rollout-2026-09-21T02-09-12-' + self.UUID + '.jsonl'
        )
        self.path.parent.mkdir(parents=True)
        self.log = type('Log', (), {'write': lambda *a: None})()
        self.birth_epoch = patch.object(subswitchd, '_proc_start_epoch', return_value=900)
        self.birth_epoch.start()
        self.addCleanup(self.birth_epoch.stop)

    @staticmethod
    def _wall():
        return {'timestamp': '1970-01-01T00:16:30Z', 'type': 'event_msg', 'payload': {
            'type': 'task_complete', 'last_agent_message': None,
            'error': {'codex_error_info': 'usage_limit_exceeded'},
        }}

    def _inventory(self, *, path=None, home=None, birth=10):
        return {'900': {
            'argv': ['codex'], 'executable': '/usr/bin/codex', 'start_time': birth,
            'environment': ['CODEX_HOME=' + str(home or self.home)],
            'open_paths': [str(path or self.path)],
        }}

    def _scan(self, records, inventory=None):
        self.path.write_text(''.join(json.dumps(record) + '\n' for record in records))
        capture = native_codex_capture('› Ask Codex to do anything\n\n  session-title\n')
        with patch.object(subswitchd, 'run_command', side_effect=[
                (0, '%1\tcodex\t900\t0\tsession\n', ''), (0, capture, ''),
        ]):
            return subswitchd.scan_codex_panes(
                subswitchd.default_state(), 1000, self.log,
                inventory_source=lambda: inventory or self._inventory(),
            )

    def test_receipt_must_be_timestamped_after_current_process_start(self):
        for stamp in (None, 'bad', '1970-01-01T00:14:59Z', '1970-01-01T00:15:00.500Z', '1970-01-01T00:16:41Z'):
            with self.subTest(stamp=stamp):
                wall = dict(self._wall(), timestamp=stamp)
                self.assertEqual([], self._scan([wall]))

    def test_exact_structured_usage_error_discovers_an_idle_wall(self):
        hits = self._scan([self._wall()])
        self.assertEqual(1, len(hits))
        self.assertEqual(self.UUID, hits[0]['sessionId'])
        self.assertEqual('structured-task-complete', hits[0]['fingerprintProvenance'])
        self.assertEqual(1, len(self._scan([self._wall(), {
            'type': 'event_msg', 'payload': {'type': 'token_count'},
        }])))

    def test_only_latest_structured_lifecycle_event_can_authorize_wall(self):
        quoted = {'type': 'event_msg', 'payload': {
            'type': 'user_message', 'content': json.dumps(self._wall()),
        }}
        later_events = {
            'quoted-user-content': quoted,
            'task-start': {'type': 'event_msg', 'payload': {'type': 'task_started'}},
            'successful-completion': {'type': 'event_msg', 'payload': {
                'type': 'task_complete', 'last_agent_message': 'done', 'error': None,
            }},
            'other-error': {'type': 'event_msg', 'payload': {
                'type': 'task_complete', 'last_agent_message': None,
                'error': {'codex_error_info': 'other'},
            }},
            'tool-progress': {'type': 'response_item', 'payload': {
                'type': 'custom_tool_call_output',
            }},
            'custom-call': {'type': 'response_item', 'payload': {'type': 'custom_tool_call'}},
            'reasoning': {'type': 'response_item', 'payload': {'type': 'reasoning'}},
            'late-item-completed': {'type': 'event_msg', 'payload': {
                'type': 'item_completed', 'item': {'type': 'command_execution', 'status': 'completed'},
            }},
            'new-turn-context': {'type': 'turn_context', 'payload': {'model': 'gpt-6-astra'}},
            'unfamiliar-event': {'type': 'event_msg', 'payload': {'type': 'future_progress_event'}},
            'other-native-error': {'type': 'event_msg', 'payload': {'type': 'error'}},
            'aborted': {'type': 'event_msg', 'payload': {'type': 'task_aborted'}},
        }
        for name, later in later_events.items():
            with self.subTest(name=name):
                self.assertEqual([], self._scan([self._wall(), later]))

    def test_malformed_tail_never_reuses_an_older_structured_wall(self):
        for name, tail in {
            'malformed': '{"type":',
            'truncated': json.dumps(self._wall()),
        }.items():
            with self.subTest(name=name):
                self.path.write_text(json.dumps(self._wall()) + '\n' + tail)
                capture = native_codex_capture('› Ask Codex to do anything\n\n  session-title\n')
                with patch.object(subswitchd, 'run_command', side_effect=[
                        (0, '%1\tcodex\t900\t0\tsession\n', ''), (0, capture, ''),
                ]):
                    self.assertEqual([], subswitchd.scan_codex_panes(
                        subswitchd.default_state(), 1000, self.log,
                        inventory_source=self._inventory,
                    ))

    def test_revalidation_rejects_recycled_pid_wrong_home_or_unheld_path(self):
        hit = self._scan([self._wall()])[0]
        for name, inventory in {
            'pid-recycled': self._inventory(birth=11),
            'wrong-home': self._inventory(home=Path(self.tempdir.name) / 'other-home'),
            'not-open': {'900': {**self._inventory()['900'], 'open_paths': []}},
        }.items():
            with self.subTest(name=name):
                self.assertIsNone(subswitchd._codex_structured_wall_receipt(hit, inventory, 1000))
        self.assertIsNone(subswitchd._codex_structured_wall_receipt(
            {**hit, 'sessionId': '00000000-0000-0000-0000-000000000000'},
            self._inventory(), 1000,
        ))

    def test_idle_dedicated_pane_reaches_existing_resume_path(self):
        self.path.write_text(json.dumps(self._wall()) + '\n')
        state = subswitchd.default_state()
        receipt_log = subswitchd.Log(Path(self.tempdir.name) / 'receipt.log')
        capture = native_codex_capture('› Ask Codex to do anything\n\n  session-title\n')
        inventory = self._inventory()

        def command(arguments, **_kwargs):
            if arguments == subswitchd.tmux_argv_scan_codex_panes():
                return 0, '%1\tcodex\t900\t0\tsession\n', ''
            if arguments[:2] == ['tmux', 'capture-pane']:
                return 0, capture, ''
            if arguments == subswitchd.tmux_argv_orphan_pane_identity('%1'):
                return 0, '%1\t900', ''
            return 0, '', ''

        with patch.object(subswitchd, 'run_command', side_effect=command), \
             patch.object(subswitchd, '_finish_codex_resume', return_value=True) as finish:
            hits = subswitchd.scan_codex_panes(
                state, 1000, receipt_log, inventory_source=lambda: inventory,
            )
            moved = subswitchd.resume_panes(
                hits, str(Path(self.tempdir.name) / 'codex-target'),
                {'_resumeMode': 'enforce', 'watcher': {'autoResume': True}},
                state, 1000, True, True, receipt_log,
                inventory_source=lambda: inventory,
            )
        self.assertEqual(['%1->%1@' + str(Path(self.tempdir.name) / 'codex-target')], moved)
        finish.assert_called_once()
        self.assertEqual(1, state['operationalCounters']['codex_wall_dispatched'])
        receipts = state['codexWallReceipts']
        self.assertEqual(1, len(receipts))
        self.assertEqual('dispatched', next(iter(receipts.values()))['outcome'])
        log_text = receipt_log.path.read_text()
        self.assertEqual(1, log_text.count('CODEX WALL OUTCOME pane=%1'))
        self.assertIn('session=' + self.UUID, log_text)

    def test_no_target_has_one_receipt_across_ticks(self):
        state = subswitchd.default_state()
        receipt_log = subswitchd.Log(Path(self.tempdir.name) / 'receipt.log')
        hit = {'pane': '%7', 'sessionId': self.UUID, 'fingerprint': 'wall-7',
               'home': str(self.home)}
        for now in (1000, 1060):
            self.assertEqual([], subswitchd.resume_panes(
                [hit], None, {'_resumeMode': 'enforce',
                              'watcher': {'autoResume': True}},
                state, now, True, False, receipt_log,
                inventory_source=lambda: {},
            ))
            state = subswitchd.merge_state(json.loads(json.dumps(state)))
        self.assertEqual(1, state['operationalCounters']['codex_wall_no_target'])
        self.assertEqual(1, receipt_log.path.read_text().count(
            'CODEX WALL OUTCOME pane=%7'))

    def test_disabled_resume_names_refusal_once(self):
        state = subswitchd.default_state()
        receipt_log = subswitchd.Log(Path(self.tempdir.name) / 'refusal.log')
        hit = {'pane': '%8', 'sessionId': self.UUID, 'fingerprint': 'wall-8',
               'home': str(self.home)}
        for now in (1000, 1060):
            self.assertEqual([], subswitchd.resume_panes(
                [hit], '/target', {'_resumeMode': 'enforce',
                                   'watcher': {'autoResume': False}},
                state, now, True, True, receipt_log,
                inventory_source=lambda: {},
            ))
        self.assertEqual(1, state['operationalCounters']['codex_wall_refused'])
        self.assertEqual('refused:disabled',
                         next(iter(state['codexWallReceipts'].values()))['outcome'])
        self.assertEqual(1, receipt_log.path.read_text().count(
            'CODEX WALL OUTCOME pane=%8'))

    def test_structured_wall_keeps_draft_and_queued_input_pending(self):
        for name, capture in {
            'draft': '› Preserve this unsent draft\n\n  session-title\n',
            'queued': '• Queued follow-up inputs\n\n› Ask Codex to do anything\n\n  session-title\n',
        }.items():
            with self.subTest(name=name):
                self.path.write_text(json.dumps(self._wall()) + '\n')
                state = subswitchd.default_state()
                styled = native_codex_capture(capture)
                with patch.object(subswitchd, 'run_command', side_effect=[
                        (0, '%1\tcodex\t900\t0\tsession\n', ''), (0, styled, ''),
                ]):
                    hits = subswitchd.scan_codex_panes(
                        state, 1000, self.log, inventory_source=self._inventory,
                    )
                with patch.object(subswitchd, 'run_command') as command:
                    self.assertEqual([], subswitchd.resume_panes(
                        hits, str(Path(self.tempdir.name) / 'codex-target'),
                        {'_resumeMode': 'enforce', 'watcher': {'autoResume': True}},
                        state, 1000, True, True, self.log,
                        inventory_source=self._inventory,
                    ))
                command.assert_not_called()
                self.assertTrue(state['panes']['%1']['pendingBusy'])

    def test_shell_codex_without_tmux_container_proof_is_preserved(self):
        self.path.write_text(json.dumps(self._wall()) + '\n')
        capture = native_codex_capture('› Ask Codex to do anything\n\n  session-title\n')
        inventory = {
            '900': {'argv': ['bash'], 'executable': '/bin/bash'},
            '901': {'argv': ['node', '/opt/@openai/codex/bin/codex.js'],
                    'executable': '/usr/bin/node', 'parent': '900'},
            '902': {'argv': ['codex'], 'executable': '/usr/bin/codex', 'parent': '901',
                    'start_time': 10, 'environment': ['CODEX_HOME=' + str(self.home)],
                    'open_paths': [str(self.path)]},
        }
        state = subswitchd.default_state()

        def command(arguments, **_kwargs):
            if arguments == subswitchd.tmux_argv_scan_codex_panes():
                return 0, '%1\tbash\t900\t0\tsession\n', ''
            if arguments[:2] == ['tmux', 'capture-pane']:
                return 0, capture, ''
            if arguments == subswitchd.tmux_argv_orphan_pane_identity('%1'):
                return 0, '%1\t900', ''
            if arguments[:3] == ['tmux', 'display-message', '-p']:
                return 1, '', 'container unavailable'
            raise AssertionError(arguments)

        with patch.object(subswitchd, 'run_command', side_effect=command):
            hits = subswitchd.scan_codex_panes(
                state, 1000, self.log, inventory_source=lambda: inventory,
            )
            self.assertEqual([], subswitchd.resume_panes(
                hits, str(Path(self.tempdir.name) / 'codex-target'),
                {'_resumeMode': 'enforce', 'watcher': {'autoResume': True}},
                state, 1000, True, True, self.log,
                inventory_source=lambda: inventory,
            ))
        self.assertNotIn('resumeObservation', state['panes']['%1'])
        self.assertFalse(any(item.get('kind') == 'resume-failed'
                             for item in state['incidents'].values()))

    def test_unproven_shell_claude_and_multiple_codex_children_stay_excluded(self):
        fixtures = {
            'plain-shell': {'900': {'argv': ['bash'], 'executable': '/bin/bash'}},
            'claude-parent': {
                '900': {'argv': ['bash'], 'executable': '/bin/bash'},
                '901': {'argv': ['claude'], 'executable': '/usr/bin/claude', 'parent': '900'},
                '902': {'argv': ['codex'], 'executable': '/usr/bin/codex', 'parent': '901'},
            },
            'multiple-codex': {
                '900': {'argv': ['bash'], 'executable': '/bin/bash'},
                '901': {'argv': ['codex'], 'executable': '/usr/bin/codex', 'parent': '900'},
                '902': {'argv': ['codex'], 'executable': '/usr/bin/codex', 'parent': '900'},
            },
        }
        for name, inventory in fixtures.items():
            with self.subTest(name=name), patch.object(
                subswitchd, 'run_command', return_value=(
                    0, '%1\tbash\t900\t0\tsession\n', '',
                ),
            ) as command:
                self.assertEqual([], subswitchd.scan_codex_panes(
                    subswitchd.default_state(), 1000, self.log,
                    inventory_source=lambda: inventory,
                ))
            self.assertEqual(1, command.call_count)


class LegacyPromptAndShellTests(unittest.TestCase):
    def test_both_supported_editor_prompts_keep_current_quota_wall(self):
        for prompt in ('›', '❯'):
            self.assertIsNotNone(subswitchd.pane_message_offset("ERROR: You've hit your usage limit\n" + prompt + '\n', 10))

    def test_login_shell_ancestor_preserves_proven_interactive_codex(self):
        inventory = {'900': {'argv': ['-zsh'], 'executable': '-zsh', 'parent': '1'},
                     '901': {'argv': ['node', '/opt/@openai/codex/bin/codex.js'], 'executable': '/usr/bin/node', 'parent': '900'},
                     '902': {'argv': ['codex'], 'executable': '/bin/codex', 'parent': '901'}}
        self.assertEqual('902', subswitchd._codex_node_foreground_agent('900', inventory))


class ReusedSourcePidTests(unittest.TestCase):
    def test_reused_pid_does_not_hold_completed_recovery(self):
        state = subswitchd.default_state()
        hit = {'pane': '%1', 'sessionId': 'uuid', 'fingerprint': 'wall', 'agentPid': '10'}
        state['panes']['%1'] = {'resumeObservation': {'status': 'source-exit-pending', 'sessionId': 'uuid', 'sourceAgentPid': '10', 'sourceAgentStartedAt': 1}}
        log = type('Log', (), {'write': lambda *a: None})()
        with patch.object(subswitchd, 'run_command', return_value=(0, '%1\t20\t0', '')) as command, patch.object(subswitchd, '_codex_rollout_peer', return_value=(None, True)):
            subswitchd._finish_codex_resume(hit, '/target', {}, state, 100, log, None, lambda: {'10': {'start_time': 2}})
        self.assertEqual('display-message', command.call_args.args[0][1])
