import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from daemon.health import assess, atomic_json, run


class OperationalHealthTests(unittest.TestCase):
    def test_active_tick_does_not_hide_stuck_handoff(self):
        issues = assess({'updatedAt': 1000}, {'startedAt': 600, 'operationId': 'op', 'phase': 'verify-landing'}, 1000, 1000)
        self.assertEqual(['handoff-pending'], [x['kind'] for x in issues])

    def test_existing_empty_journal_is_an_engineering_incident_but_absence_is_not(self):
        self.assertEqual([], assess({'updatedAt': 1000}, None, 1000, 1000))
        issue = assess({'updatedAt': 1000}, {}, 1000, 1000)[0]
        self.assertEqual(('journal:unknown', 'handoff-pending', 'engineering'),
                         (issue['key'], issue['kind'], issue['owner']))

    def test_existing_empty_journal_is_reported_by_file_reader(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'state.json').write_text(json.dumps({'updatedAt': 1000}))
            (root / 'claude-lane-journal.json').write_text('{}')
            self.assertEqual('handoff-pending', run(root, 1000)['issues'][0]['kind'])

    def test_touching_file_does_not_freshen_stale_tick(self):
        self.assertEqual('tick-stale', assess({'updatedAt': 600}, None, 1000, 1000)[0]['kind'])

    def test_historical_unresolved_incident_does_not_reopen_recovery(self):
        state = {'updatedAt': 1000, 'incidents': {'old': {'kind': 'resume-failed', 'status': 'open', 'openedAt': 1, 'updatedAt': 2}}}
        self.assertEqual([], assess(state, None, 1000, 1000))

    def test_sustained_current_renewal_failure_is_engineering_not_login(self):
        state = {'updatedAt': 1000, 'incidents': {'r': {'kind': 'token-refresh-risk', 'status': 'open', 'openedAt': 600, 'updatedAt': 999, 'generation': 2}}}
        issue = assess(state, None, 1000, 1000)[0]
        self.assertEqual('engineering', issue['owner'])
        self.assertEqual('r:2', issue['key'])

    def test_ordinary_quota_wait_does_not_launch_engineering(self):
        state = {'updatedAt': 1000, 'incidents': {'q': {'kind': 'walled-account', 'status': 'open', 'openedAt': 600, 'updatedAt': 999}}}
        self.assertEqual([], assess(state, None, 1000, 1000))

    def test_fresh_quota_wait_is_blocked_capacity_not_engineering(self):
        state = {'updatedAt': 1000, 'claudeQuotaWaits': {
            '%1': {'observedAt': 999, 'home': '/claude-a', 'agentPid': '42'},
        }}
        issue = assess(state, None, 1000, 1000)[0]
        self.assertEqual(('quota-waiting', 'capacity', '/claude-a'),
                         (issue['kind'], issue['owner'], issue['subject']))

    def test_stale_quota_wait_remains_an_honest_unknown_not_healthy(self):
        state = {'updatedAt': 1000, 'claudeQuotaWaits': {
            '%1': {'observedAt': 600, 'home': '/claude-a'},
        }}
        issue = assess(state, None, 1000, 1000)[0]
        self.assertEqual(('quota-wait-observation-stale', 'capacity'),
                         (issue['kind'], issue['owner']))

    def test_stale_claude_wall_after_exact_progress_stays_visible(self):
        """Session progress does not erase retained capacity evidence."""
        state = {
            'updatedAt': 1000,
            'claudePaneScan': {
                'at': 999, 'listed': True, 'panes': ['%1'],
                'capturedPanes': ['%1'],
            },
            'claudePanes': {
                '%1': {
                    'lastCaptureAt': 999,
                    'wallRecoveryObligation': {
                        'status': 'resolved', 'sessionId': 'uuid',
                        'agentPid': '42', 'agentStartedAt': 900,
                        'progressAgentPid': '42', 'progressAgentStartedAt': 900,
                        'progressAt': 950,
                    },
                },
            },
            'providers': {'claude': {'walled': {
                '/claude-a': {
                    'pane': '%1', 'session': 'uuid', 'agentPid': '42',
                    'agentStartedAt': 900, 'observedAt': 600,
                },
            }}},
        }
        self.assertEqual(['claude-capacity-evidence-stale'],
                         [item['kind'] for item in assess(state, None, 1000, 1000)])

    def test_stale_claude_wall_after_complete_census_stays_visible(self):
        state = {
            'updatedAt': 1000,
            'claudePaneScan': {
                'at': 999, 'listed': True, 'panes': [], 'capturedPanes': [],
            },
            'providers': {'claude': {'walled': {
                '/claude-a': {'pane': '%gone', 'observedAt': 600},
            }}},
        }
        self.assertEqual(['claude-capacity-evidence-stale'],
                         [item['kind'] for item in assess(state, None, 1000, 1000)])

    def test_stale_claude_wall_without_capture_remains_unhealthy(self):
        state = {
            'updatedAt': 1000,
            'claudePaneScan': {
                'at': 999, 'listed': True, 'panes': ['%1'],
                'capturedPanes': [],
            },
            'providers': {'claude': {'walled': {
                '/claude-a': {'pane': '%1', 'observedAt': 600},
            }}},
        }
        self.assertEqual('claude-capacity-evidence-stale',
                         assess(state, None, 1000, 1000)[0]['kind'])

    def test_aged_exact_holder_wall_without_progress_stays_engineering_visible(self):
        """A stale receipt cannot clear its exact live holder without progress."""
        state = {
            'updatedAt': 1000,
            'claudePaneScan': {
                'at': 999, 'listed': True, 'panes': ['%1'],
                'capturedPanes': ['%1'],
            },
            'claudePanes': {
                '%1': {
                    'boundHome': '/claude-a', 'lastCaptureAt': 999,
                    'wallRecoveryObligation': {
                        'status': 'open', 'sessionId': 'uuid',
                        'agentPid': '42', 'agentStartedAt': 500,
                        'observedAt': 600,
                        'reason': 'no-idle-independent-all-model-donor',
                    },
                    'transcriptWall': {
                        'sessionId': 'uuid', 'home': '/claude-a',
                        'agentPid': '42', 'agentStartedAt': 500,
                        'observedAt': 600,
                    },
                },
            },
            'providers': {'claude': {'walled': {
                '/claude-a': {
                    'pane': '%1', 'session': 'uuid', 'agentPid': '42',
                    'agentStartedAt': 500, 'observedAt': 600,
                },
            }}},
        }

        issues = {issue['key']: issue for issue in assess(state, None, 1000, 1000)}
        recovery = issues['claude-wall-recovery:uuid:42']
        self.assertEqual(
            ('claude-wall-recovery-evidence-stale', 'engineering',
             'no-idle-independent-all-model-donor', 400.0),
            (recovery['kind'], recovery['owner'], recovery['reason'], recovery['ageSeconds']),
        )
        self.assertIn('claude-transcript-wall:uuid', issues)
        receipt = issues['claude-transcript-wall:uuid']
        self.assertEqual(
            ('claude-wall-evidence-stale', 'engineering', 'transcript-receipt'),
            (receipt['kind'], receipt['owner'], receipt['source']),
        )
        self.assertEqual(
            'claude-capacity-evidence-stale',
            issues['claude-wall:/claude-a']['kind'],
        )

        # Match the live repeat report: recovery was freshly observed, but
        # the report-only transcript receipt retains its own older event clock.
        state['claudePanes']['%1']['wallRecoveryObligation']['observedAt'] = 999
        issues = {issue['key']: issue for issue in assess(state, None, 1000, 1000)}
        self.assertEqual('claude-wall-recovery-pending',
                         issues['claude-wall-recovery:uuid:42']['kind'])
        self.assertEqual(('claude-wall-evidence-stale', 'engineering', 600.0, 400.0),
                         tuple(issues['claude-transcript-wall:uuid'][key]
                               for key in ('kind', 'owner', 'observedAt', 'ageSeconds')))

        # Repeated health reads and serialization cannot renew the wall's own
        # event clock or silently resolve the independently observed obligation.
        state = json.loads(json.dumps(state))
        repeated = {issue['key']: issue for issue in assess(state, None, 1010, 1010)}
        self.assertEqual('claude-wall-recovery-pending',
                         repeated['claude-wall-recovery:uuid:42']['kind'])
        self.assertEqual((600.0, 410.0),
                         tuple(repeated['claude-transcript-wall:uuid'][key]
                               for key in ('observedAt', 'ageSeconds')))

        # The reporter consumes progress; it does not invent recovery. Even a
        # resolved obligation cannot retire capacity with a different PID birth.
        obligation = state['claudePanes']['%1']['wallRecoveryObligation']
        obligation.update({'status': 'resolved', 'progressAgentPid': '42',
                           'progressAgentStartedAt': 501, 'progressAt': 1005})
        issues = {issue['key']: issue for issue in assess(state, None, 1010, 1010)}
        self.assertIn('claude-wall:/claude-a', issues)
        obligation['progressAgentStartedAt'] = 500
        issues = {issue['key']: issue for issue in assess(state, None, 1010, 1010)}
        self.assertIn('claude-wall:/claude-a', issues)
        self.assertNotIn('claude-wall-recovery:uuid:42', issues)
        self.assertEqual({'claude-transcript-wall:uuid', 'claude-wall:/claude-a'}, set(issues))
        # Only the upstream scanner retiring its receipt removes that report.
        state['claudePanes']['%1'].pop('transcriptWall')
        self.assertEqual(['claude-capacity-evidence-stale'],
                         [item['kind'] for item in assess(state, None, 1010, 1010)])

    def test_unconfirmed_dispatch_retains_owner_until_positive_progress(self):
        attempt = {'status': 'sent', 'dispatchedAt': 600, 'pane': '%1', 'dispatchSessionId': 'uuid'}
        state = {'updatedAt': 1000, 'claudeNudgeReservations': {'attempt': attempt}}
        self.assertEqual('continuation-unconfirmed', assess(state, None, 1000, 1000)[0]['kind'])
        attempt['progressObservedAt'] = 999
        self.assertEqual([], assess(state, None, 1000, 1000))

    def test_unreadable_state_has_actionable_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual('state-unreadable', run(Path(tmp), 1000)['issues'][0]['kind'])

    def test_stopped_service_is_not_cleared_by_fresh_tick(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'state.json').write_text(json.dumps({'updatedAt': 1000}))
            result = run(root, 1000, service_unavailable=True)
            self.assertFalse(result['healthy'])
            self.assertEqual('service-unavailable', result['issues'][0]['kind'])
            self.assertEqual(result, json.loads((root / 'health-report.json').read_text()))

    def test_atomic_json_does_not_touch_legacy_pid_tempfile_on_replace_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            destination = root / 'health-report.json'
            atomic_json(destination, {'before': True})
            self.assertEqual(0o600, destination.stat().st_mode & 0o777)
            legacy = root / ('health-report.json.tmp-' + str(os.getpid()))
            legacy.write_text('other writer')
            with patch('daemon.health.os.replace', side_effect=OSError('replace failed')):
                with self.assertRaises(OSError):
                    atomic_json(destination, {'ok': True})
            self.assertEqual('other writer', legacy.read_text())
            self.assertEqual({legacy}, set(root.glob('health-report.json.tmp-*')))

    def test_dispatch_uses_fixed_argv_not_incident_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'state.json').write_text(json.dumps({'updatedAt': 1, 'operatorCommand': 'DO NOT EXECUTE'}))
            with patch('daemon.health.subprocess.run') as child:
                child.return_value.returncode = 0
                result = run(root, 1000, '/fixed/dispatcher')
            self.assertEqual(0, result['dispatchExit'])
            self.assertEqual(['/fixed/dispatcher', str(root / 'health-report.json')], child.call_args.args[0])
            self.assertNotIn('operatorCommand', (root / 'health-report.json').read_text())


if __name__ == '__main__':
    unittest.main()
