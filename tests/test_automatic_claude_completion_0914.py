"""Native quota evidence must not confuse 429 transport noise with capacity."""
import copy
import json
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path
from tests import test_claude_session_evidence_0911 as session_evidence
import subswitchd as daemon


class NativeQuotaEvidenceTests(unittest.TestCase):
    UUID = session_evidence.ClaudeSessionEvidenceRegressionTests.UUID

    def event(self):
        return {
            'type': 'assistant', 'sessionId': self.UUID,
            'timestamp': '2026-09-14T15:00:00Z',
            'apiErrorStatus': 429, 'error': 'rate_limit', 'isApiErrorMessage': True,
            'quotaLimits': {'status': 'rejected', 'rateLimitType': 'seven_day',
                            'resetsAt': 1789653600},
            'message': {'role': 'assistant', 'model': '<synthetic>',
                        'content': [{'type': 'text', 'text': 'Rate limit reached'}]},
        }

    def read(self, rows, **kwargs):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / (self.UUID + '.jsonl')
            path.write_text(''.join(json.dumps(row) + '\n' for row in rows))
            return daemon._claude_jsonl_tail_evidence(str(path), expected_session=self.UUID, **kwargs)

    def test_native_rejected_weekly_envelope_without_wall_copy(self):
        evidence = self.read([self.event()])
        self.assertEqual('weekly', evidence.get('wallKind'))
        self.assertEqual(1789653600, evidence.get('wallResetsAt'))
        self.assertTrue(evidence.get('structuredQuota'))
        self.assertFalse(evidence['progress'])

    def test_nonquota_429_and_forged_envelopes_are_not_walls(self):
        changes = [
            {'quotaLimits': {}}, {'quotaLimits': {'status': 'allowed', 'rateLimitType': 'seven_day'}},
            {'error': 'overloaded'}, {'apiErrorStatus': 500}, {'isApiErrorMessage': False},
            {'sessionId': 'aaaaaaaa-aaaa-4aaa-aaaa-aaaaaaaaaaaa'}, {'isSidechain': True},
            {'quotaLimits': {'status': 'rejected', 'rateLimitType': 'requests_per_minute', 'resetsAt': 1789653600}},
            {'quotaLimits': {'status': 'rejected', 'rateLimitType': 'seven_day', 'resetsAt': True}},
        ]
        for change in changes:
            with self.subTest(change=change):
                event = self.event()
                event.update(change)
                self.assertFalse(self.read([event]).get('wallKind'))
        event = self.event()
        event['message']['model'] = 'claude-opus-5'
        self.assertFalse(self.read([event]).get('wallKind'))

    def test_later_real_progress_supersedes_structured_wall_but_noise_does_not(self):
        event = self.event()
        noise = copy.deepcopy(event)
        noise.update(timestamp='2026-09-14T15:01:00Z', quotaLimits={}, error='overloaded')
        self.assertFalse(self.read([event, noise])['progress'])
        progress = copy.deepcopy(noise)
        progress.update(isApiErrorMessage=False)
        progress['message'] = {'role': 'assistant', 'model': 'claude-opus-5', 'id': 'msg_real',
                               'content': [{'type': 'tool_use', 'id': 'toolu_real', 'name': 'Bash'}]}
        self.assertTrue(self.read([event, progress])['progress'])

    def test_previous_process_or_credential_generation_is_not_current_evidence(self):
        event = self.event()
        at = daemon.iso_epoch(event['timestamp'])
        self.assertFalse(self.read([event], minimum_event_at=at + 1).get('wallKind'))
        self.assertEqual('weekly', self.read([event], minimum_event_at=at).get('wallKind'))

    def test_new_user_attempt_invalidates_old_structured_rejection(self):
        user = {'type': 'user', 'sessionId': self.UUID,
                'timestamp': '2026-09-14T15:01:00Z',
                'message': {'role': 'user', 'content': 'Try the updated request'}}
        self.assertFalse(self.read([self.event(), user]).get('wallKind'))
        user['isMeta'] = True
        self.assertEqual('weekly', self.read([self.event(), user]).get('wallKind'))

    def test_structured_report_needs_current_account_generation_and_deadline(self):
        evidence = self.read([self.event()])
        at = daemon.iso_epoch(self.event()['timestamp'])
        hit = {'home': '/source', 'sessionId': self.UUID, 'agentPid': '77', 'agentStartedAt': at - 100}
        state = {'claudeLaneBindings': {'/source': {
            'digest': 'source', 'accessTokenDigest': 'a' * 64, 'credentialChangedAt': at - 100}}}
        conversion = patch.object(daemon, '_proc_start_epoch', return_value=at - 100)
        conversion.start(); self.addCleanup(conversion.stop)
        current = daemon._claude_structured_wall_current
        self.assertTrue(current(hit, evidence, state, at + 1))
        self.assertFalse(current(hit, evidence, state, at - 1))
        self.assertFalse(current(hit, evidence, state, 1789653600))
        state['claudeLaneBindings']['/source']['credentialChangedAt'] = at + 1
        self.assertFalse(current(hit, evidence, state, at + 2))
