"""Gone subjects retire only after current pane and process evidence agrees."""
import json
from pathlib import Path
import tempfile
import unittest
import subprocess
from unittest.mock import patch

from daemon import health


class RetirementTests(unittest.TestCase):
    def state(self):
        return {
            'updatedAt': 1000,
            'claudeReplacementReservations': {
                'attempt': {'paneId': '%1', 'handoffPending': True,
                            'originalAgentPid': '42', 'originalAgentStartedAt': 7,
                            'replacementAgentPid': '43', 'replacementAgentStartedAt': 8,
                            'progressObservation': {'startedAt': 100}},
            },
            'claudePanes': {'%2': {'wallRecoveryObligation': {
                'status': 'open', 'sessionId': 'uuid', 'agentPid': '44',
                'agentStartedAt': 9, 'observedAt': 100}}},
            'providers': {'claude': {'walled': {
                '/empty': {'observedAt': 100}}}},
            'claudeLaneBindings': {},
        }

    def report(self, state, panes, births, homes=()):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'state.json').write_text(json.dumps(state))
            live = health.Liveness(panes, births, None if homes is None else set(homes))
            return health.run(root, 1000, liveness=live)

    def test_gone_panes_and_unbound_idle_home_are_retired_with_evidence(self):
        result = self.report(self.state(), set(), {'42': ('absent', None),
                                                  '43': ('present', 10),
                                                  '44': ('absent', None)})
        self.assertTrue(result['healthy'], result['issues'])
        self.assertEqual(3, len(result['retired']))
        self.assertEqual({'pane-absent', 'pid-absent', 'birth-mismatch',
                          'home-unbound', 'home-process-absent'},
                         set().union(*(set(x['evidence']) for x in result['retired'])))

    def test_pane_alive_stays(self):
        result = self.report(self.state(), {'%1', '%2'}, {'42': ('absent', None),
                                                         '43': ('absent', None),
                                                         '44': ('present', 9)})
        self.assertIn('continuation-unconfirmed', [x['kind'] for x in result['issues']])
        self.assertIn('claude-wall-recovery-evidence-stale',
                      [x['kind'] for x in result['issues']])

    def test_same_pid_and_birth_stays_after_pane_closes(self):
        result = self.report(self.state(), set(), {'42': ('absent', None),
                                                  '43': ('present', 8),
                                                  '44': ('present', 9)})
        self.assertIn('continuation-unconfirmed', [x['kind'] for x in result['issues']])
        self.assertIn('claude-wall-recovery-evidence-stale',
                      [x['kind'] for x in result['issues']])

    def test_unrecorded_replacement_generation_stays_pending(self):
        state = self.state()
        state['claudeReplacementReservations']['attempt'].pop('replacementAgentPid')
        result = self.report(state, set(), {'42': ('absent', None)})
        self.assertIn('claude-replacement:attempt',
                      [item['key'] for item in result['issues']])
        self.assertEqual(1, len(result['retired']))

    def test_unknown_tmux_or_proc_does_not_retire(self):
        for panes, births in ((None, {'42': ('absent', None), '43': ('absent', None),
                                       '44': ('absent', None)}),
                              (set(), {'42': ('unknown', None), '43': ('absent', None),
                                       '44': ('unknown', None)})):
            with self.subTest(panes=panes):
                result = self.report(self.state(), panes, births, None)
                self.assertEqual(3, len(result['issues']))
                self.assertEqual([], result['retired'])

    def test_bound_or_live_home_stays(self):
        state = self.state()
        state['claudeLaneBindings']['/empty'] = {'digest': 'bound'}
        self.assertIn('claude-capacity-evidence-stale',
                      [x['kind'] for x in self.report(state, set(), {}, ())['issues']])
        state['claudeLaneBindings'].clear()
        self.assertIn('claude-capacity-evidence-stale',
                      [x['kind'] for x in self.report(state, set(), {}, ('/empty',))['issues']])

    def test_collection_uses_claude_inventory_and_unknown_tmux_fails_closed(self):
        # An unrelated service can inherit the environment without occupying
        # a Claude account. A live Claude row is the capacity owner.
        import sys
        sys.path.insert(0, str(Path(health.__file__).parent))
        import subswitchd
        inventory = {'1': {'uid': __import__('os').geteuid(), 'claude': False,
                           'environment': ['CLAUDE_CONFIG_DIR=/empty']},
                     '2': {'uid': __import__('os').geteuid(), 'claude': True,
                           'environment': ['CLAUDE_CONFIG_DIR=/busy']}}
        with patch.object(health.subprocess, 'run',
                          return_value=subprocess.CompletedProcess([], 1, '', 'unreachable')), \
             patch.object(subswitchd, '_system_claude_inventory_source', return_value=inventory), \
             patch.object(subswitchd, '_live_claude_homes_from_inventory', return_value={'/busy'}):
            live = health.collect_liveness({}, [])
        self.assertIsNone(live.panes)
        self.assertEqual({'/busy'}, live.config_homes)

        def incomplete(*, completeness):
            completeness[0] = False
            return inventory
        with patch.object(health.subprocess, 'run',
                          return_value=subprocess.CompletedProcess([], 0, '%2\t9\n', '')), \
             patch.object(subswitchd, '_system_claude_inventory_source', side_effect=incomplete), \
             patch.object(subswitchd, '_live_claude_homes_from_inventory', return_value={'/busy'}):
            live = health.collect_liveness({}, [])
        self.assertEqual({'%2'}, live.panes)
        self.assertIsNone(live.config_homes)

    def test_collection_error_keeps_original_issue(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'state.json').write_text(json.dumps(self.state()))
            with patch.object(health, 'collect_liveness', side_effect=OSError('proc unreadable')):
                result = health.run(root, 1000)
        self.assertFalse(result['healthy'])
        self.assertEqual(3, len(result['issues']))
        self.assertEqual([], result['retired'])

    def test_retirement_error_keeps_original_issue(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'state.json').write_text(json.dumps(self.state()))
            with patch.object(health, 'retire_gone', side_effect=RuntimeError('bad record')):
                result = health.run(root, 1000, liveness=health.Liveness(set(), {}, set()))
        self.assertFalse(result['healthy'])
        self.assertEqual(3, len(result['issues']))
        self.assertEqual([], result['retired'])

    def test_missing_recorded_pid_keeps_pane_issue(self):
        state = {'updatedAt': 1000, 'claudePanes': {'%gone': {
            'wallRecoveryObligation': {'status': 'open', 'sessionId': 'uuid',
                                       'observedAt': 100}}}}
        result = self.report(state, set(), {})
        self.assertEqual(['claude-wall-recovery-evidence-stale'],
                         [item['kind'] for item in result['issues']])
        self.assertEqual([], result['retired'])

    def test_codex_resume_reads_nested_source_generation(self):
        state = {'updatedAt': 1000, 'panes': {'%gone': {'resumeObservation': {
            'status': 'failed', 'sessionId': 'uuid', 'dispatchedAt': 100,
            'sourceAgentPid': '99', 'sourceAgentStartedAt': 12,
            'destinationAgentPid': '100', 'destinationAgentStartedAt': 13}}}}
        result = self.report(state, set(), {'99': ('present', 12)})
        self.assertEqual(['codex-resume:%gone'], [item['key'] for item in result['issues']])
        self.assertEqual([], result['retired'])
        result = self.report(state, set(), {'99': ('absent', None), '100': ('present', 13)})
        self.assertEqual(['codex-resume:%gone'], [item['key'] for item in result['issues']])

    def test_inventory_resolved_default_home_keeps_capacity_issue(self):
        import sys
        sys.path.insert(0, str(Path(health.__file__).parent))
        import subswitchd
        inventory = {'2': {'uid': __import__('os').geteuid(), 'claude': True,
                           'environment': []}}
        with patch.object(health.subprocess, 'run',
                          return_value=subprocess.CompletedProcess([], 0, '', '')), \
             patch.object(subswitchd, '_system_claude_inventory_source',
                          return_value=inventory), \
             patch.object(subswitchd, '_live_claude_homes_from_inventory',
                          return_value={'/default'}):
            live = health.collect_liveness({}, [])
        self.assertIn('/default', live.config_homes)

    def test_alias_of_bound_home_stays(self):
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / 'real'
            real.mkdir()
            alias = Path(tmp) / 'alias'
            alias.symlink_to(real, target_is_directory=True)
            state = {'updatedAt': 1000, 'providers': {'claude': {'walled': {
                str(alias): {'observedAt': 100}}}},
                'claudeLaneBindings': {str(real): {'digest': 'bound'}}}
            result = self.report(state, set(), {}, ())
        self.assertEqual(['claude-capacity-evidence-stale'],
                         [item['kind'] for item in result['issues']])

    def test_empty_capacity_subject_is_unknown_not_retired(self):
        state = {'updatedAt': 1000, 'providers': {'claude': {'walled': {
            '': {'observedAt': 100}}}}, 'claudeLaneBindings': {}}
        result = self.report(state, set(), {}, ())
        self.assertEqual(['claude-capacity-evidence-stale'],
                         [item['kind'] for item in result['issues']])
        self.assertEqual([], result['retired'])


if __name__ == '__main__':
    unittest.main()
