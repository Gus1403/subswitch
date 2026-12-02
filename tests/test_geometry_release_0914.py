import unittest
from unittest.mock import patch
from types import SimpleNamespace
from tests.test_subswitchd_unit import SubswitchdTestCase

class GeometryReleaseRetryTests(SubswitchdTestCase):
    def test_completed_reservation_retries_failed_release_without_replaying_handoff(self):
        for status in ('completed', 'completed-recovered'):
            with self.subTest(status=status):
                self._assert_completed_release_retry(status)

    def _assert_completed_release_retry(self, status):
        d = self.daemon
        a = {'attemptId': 'a', 'kind': 'session', 'objectId': '$1',
             'windowId': '@1', 'paneId': '%1', 'status': status,
             'replacementGeometryReleasePending': True,
             'replacementPanePid': '1', 'replacementAgentPid': '1',
             'replacementAgentStartedAt': 10, 'replacementHome': '/h',
             'sessionId': 'uuid'}
        state = d.default_state(); state['claudeReplacementReservations'] = {'a': a}
        with patch.object(d, '_resolve_claude_replacement', return_value=d.Resolved('found', object_id='$1')), \
             patch.object(d, 'run_command', return_value=(0, '$1\t@1', '')), \
             patch.object(d, '_run_authorized_claude_action', side_effect=[
                 ((1, '', 'fixture transport'), SimpleNamespace(reason='')),
                 ((0, '', ''), SimpleNamespace(reason=''))]) as action, \
             patch.object(d, '_persist_claude_replacement_reservations'), \
             patch.object(d, '_claude_prompt_and_message') as handoff:
            d.reconcile_claude_replacement_reservations(state, self.log, 1000, lambda: {})
            self.assertTrue(a['replacementGeometryReleasePending'])
            self.assertTrue(d._claude_resume_executor_needed([], state))
            d.reconcile_claude_replacement_reservations(state, self.log, 1001, lambda: {})
            self.assertNotIn('replacementGeometryReleasePending', a)
            self.assertIn('replacementGeometryReleasedAt', a)
            self.assertEqual(2, action.call_count)
            handoff.assert_not_called()

    def test_user_moved_pane_does_not_change_another_windows_geometry(self):
        d = self.daemon
        a = {'kind': 'session', 'objectId': '$1', 'windowId': '@1', 'paneId': '%1',
             'status': 'completed', 'replacementGeometryReleasePending': True}
        state=d.default_state();state['claudeReplacementReservations']={'a':a}
        with patch.object(d, '_resolve_claude_replacement', return_value=d.Resolved('found', object_id='$1')), \
             patch.object(d, 'run_command', return_value=(0, '$2\t@2', '')), \
             patch.object(d, '_run_authorized_claude_action') as action, \
             patch.object(d, '_persist_claude_replacement_reservations'):
            d.reconcile_claude_replacement_reservations(state, self.log, 1000, lambda: {})
            action.assert_not_called()

    def test_cleaned_reservation_clears_pending_geometry_after_strict_absence(self):
        d = self.daemon
        a = {'kind': 'session', 'objectId': '$1', 'windowId': '@1', 'paneId': '%1',
             'status': 'cleaned', 'replacementGeometryReleasePending': True}
        state = d.default_state(); state['claudeReplacementReservations'] = {'a': a}
        with patch.object(d, '_resolve_claude_replacement',
                          return_value=d.Resolved('absent')), \
             patch.object(d, '_run_authorized_claude_action') as action, \
             patch.object(d, '_persist_claude_replacement_reservations'):
            d.reconcile_claude_replacement_reservations(state, self.log, 1000, lambda: {})
        self.assertNotIn('replacementGeometryReleasePending', a)
        self.assertEqual('absent', a['replacementGeometryReleaseSkipped'])
        action.assert_not_called()
