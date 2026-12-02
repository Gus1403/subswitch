"""Current duplicate-holder uncertainty must not retain an obsolete diagnosis."""
import copy
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'daemon'))
import subswitchd as d
from health import assess


class RecoveryHealth0916Tests(unittest.TestCase):
    def setUp(self):
        self.session = '123e4567-bd04-494c-8cd3-1df779c3f916'
        self.hit = {'pane': '%1435', 'sessionId': self.session,
                    'agentPid': '42', 'agentStartedAt': 500.0,
                    'home': '/claude/source', 'jsonlPath': '/shared/session.jsonl'}
        self.obligation = {'status': 'open', 'sessionId': self.session,
                           'agentPid': '42', 'agentStartedAt': 500.0,
                           'hitAt': 600.0, 'observedAt': 600.0,
                           'reason': 'source-model-or-inventory-unproved'}
        self.state = {'updatedAt': 1000.0, 'claudePanes': {
            '%1435': {'boundHome': '/claude/source',
                      'wallRecoveryObligation': self.obligation},
            '%717': {'boundHome': '/claude/older'},
        }}
        self.progress = {'progress': True, 'progressAt': 990.0}

    def test_duplicate_live_uuid_reports_current_reason_without_claiming_progress(self):
        with patch.object(d, '_live_claude_processes_with_uuid', return_value=['42', '77']):
            d._reconcile_claude_session_progress(self.state, self.hit, {}, 1000.0, self.progress)
        self.assertEqual('open', self.obligation['status'])
        self.assertNotIn('progressAt', self.obligation)
        self.assertEqual('progress-attribution-ambiguous', self.obligation['reason'])
        issues = assess(self.state, None, 1000.0, 1000.0)
        self.assertEqual('claude-wall-recovery-pending', issues[0]['kind'])
        self.assertEqual('progress-attribution-ambiguous', issues[0]['reason'])
        self.assertEqual(600.0, self.obligation['hitAt'])

    def test_duplicate_scan_cannot_relabel_another_process_obligation(self):
        self.obligation['agentPid'] = '88'
        original = copy.deepcopy(self.obligation)
        with patch.object(d, '_live_claude_processes_with_uuid', return_value=['42', '77']):
            d._reconcile_claude_session_progress(self.state, self.hit, {}, 1000.0, self.progress)
        self.assertEqual(original, self.obligation)

    def test_recycled_pid_cannot_freshen_old_generation(self):
        self.obligation['agentStartedAt'] = 400.0
        original = copy.deepcopy(self.obligation)
        with patch.object(d, '_live_claude_processes_with_uuid', return_value=['42', '77']):
            d._reconcile_claude_session_progress(self.state, self.hit, {}, 1000.0, self.progress)
        self.assertEqual(original, self.obligation)

    def test_absent_inventory_is_not_duplicate_proof(self):
        original = copy.deepcopy(self.obligation)
        with patch.object(d, '_live_claude_processes_with_uuid', return_value=[]):
            d._reconcile_claude_session_progress(self.state, self.hit, {}, 1000.0, self.progress)
        self.assertEqual(original, self.obligation)

    def test_unique_holder_with_later_real_work_still_resolves(self):
        with patch.object(d, '_live_claude_processes_with_uuid', return_value=['42']):
            d._reconcile_claude_session_progress(self.state, self.hit, {}, 1000.0, self.progress)
        self.assertEqual('resolved', self.obligation['status'])
        self.assertEqual(990.0, self.obligation['progressAt'])
        self.assertEqual('42', self.obligation['progressAgentPid'])
        self.assertEqual([], assess(self.state, None, 1000.0, 1000.0))
