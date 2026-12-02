"""A continuously due direct probe must not starve cache-only roster discovery."""
import json
from types import SimpleNamespace
from unittest.mock import patch
from tests.test_subswitchd_unit import SubswitchdTestCase


class RosterRefreshCadenceTests(SubswitchdTestCase):
    def setUp(self):
        super().setUp()
        # Only slot 1 can make the direct read these cadence cases schedule.
        for name in ("one", "absent-home"):
            home = self.config_root / name
            home.mkdir(parents=True, mode=0o700)
            credential = home / ".credentials.json"
            credential.write_text(json.dumps({"claudeAiOauth": {
                "accessToken": "fixture-token", "expiresAt": 10000.0,
            }}))
            credential.chmod(0o600)

    def test_new_configured_slot_refreshes_recent_roster_without_provider_probe(self):
        d = self.daemon
        state = d.default_state()
        state['claudeTelemetry'] = {'at': 1000.0, 'lastCollectionMode': 'direct',
                                   'payload': {'activeAccountNumber': 1,
                                               'accounts': [{'number': 1}]}}
        config = {'claude': {'homes': [str(self.config_root / 'one'),
                                       str(self.config_root / 'two')]}}
        with patch.object(d, 'direct_probe_budget',
                          return_value=SimpleNamespace(allowed=True)) as budget:
            self.assertEqual(('telemetry', ()), d.claude_collection_mode(config, state, 1001.0))
            budget.assert_not_called()
            # A failed roster refresh must still leave direct work a turn.
            state['claudeTelemetry']['lastCollectionMode'] = 'telemetry'
            self.assertEqual(('direct', ('1',)), d.claude_collection_mode(config, state, 1002.0))

    def test_duplicate_configured_path_does_not_invent_missing_slot(self):
        d = self.daemon
        state = d.default_state()
        state['claudeTelemetry'] = {'at': 1000.0, 'lastCollectionMode': 'direct',
            'payload': {'activeAccountNumber': 1, 'accounts': [{'number': 1}]}}
        home = str(self.config_root / 'one')
        with patch.object(d, 'direct_probe_budget', return_value=SimpleNamespace(allowed=True)):
            self.assertEqual(('direct', ('1',)), d.claude_collection_mode(
                {'claude': {'homes': [home, home]}}, state, 1001.0))

    def test_force_keeps_direct_probe_exception_with_new_configured_slot(self):
        d = self.daemon
        state = d.default_state()
        state['claudeTelemetry'] = {'at': 1000.0, 'lastCollectionMode': 'direct',
            'payload': {'activeAccountNumber': 1, 'accounts': [{'number': 1}]}}
        with patch.object(d, 'direct_probe_budget', return_value=SimpleNamespace(allowed=True)):
            self.assertEqual(('direct', ('1',)), d.claude_collection_mode(
                {'claude': {'homes': [str(self.config_root / 'one'),
                                       str(self.config_root / 'two')]}},
                state, 1001.0, force=True))

    def test_aged_roster_refreshes_before_due_direct_probe_then_returns_to_budget(self):
        d = self.daemon
        state = d.default_state()
        state['claudeTelemetry'] = {'at': 1000.0, 'payload': {
            'activeAccountNumber': 1,
            'accounts': [{'number': 1, 'email': 'fixture@example.test',
                          'organizationUuid': 'fixture-org'}],
        }}
        config = {'host': {'role': 'server'},
                  'probing': {'directMinIntervalSeconds': 900},
                  'claude': {'homes': [str(self.config_root / 'absent-home')]}}
        with patch.object(d, 'direct_probe_budget',
                          return_value=SimpleNamespace(allowed=True)) as budget:
            self.assertEqual(('telemetry', ()), d.claude_collection_mode(config, state, 1900.0))
            budget.assert_not_called()
            state['claudeTelemetry']['at'] = 1900.0
            self.assertEqual(('direct', ('1',)), d.claude_collection_mode(config, state, 1901.0))
            self.assertEqual(1, budget.call_count)
        with patch.object(d, 'direct_probe_budget',
                          return_value=SimpleNamespace(allowed=False)):
            self.assertEqual(('telemetry', ()), d.claude_collection_mode(config, state, 1902.0))

    def test_failed_roster_attempt_does_not_starve_direct_or_refresh_cached_age(self):
        d = self.daemon
        state = d.default_state()
        state['claudeTelemetry'] = {'at': 1000.0, 'payload': {
            'activeAccountNumber': 1,
            'accounts': [{'number': 1, 'email': 'fixture@example.test',
                          'organizationUuid': 'fixture-org', 'usageStatus': 'missing'}],
        }}
        config = {'host': {'role': 'server'},
                  'probing': {'directMinIntervalSeconds': 900},
                  'claude': {'homes': [str(self.config_root / 'absent-home')],
                             'directFallback': True}}
        with patch.object(d, '_run_claude_roster', return_value=(1, '', 'fixture failure')), \
                patch.object(d, 'run_command', return_value=(1, '', 'fixture isolation')):
            d.collect_claude(config['claude'], 1900.0, self.log, state,
                             telemetry=True, runtime_config=config)
        self.assertEqual(1000.0, state['claudeTelemetry']['at'])
        with patch.object(d, 'direct_probe_budget', return_value=SimpleNamespace(allowed=True)):
            self.assertEqual(('direct', ('1',)), d.claude_collection_mode(config, state, 1901.0))
            with patch.object(d, 'run_command', return_value=(1, '', 'fixture isolation')):
                d.collect_claude(config['claude'], 1901.0, self.log, state,
                                 telemetry=False, probe_slots=[], runtime_config=config)
            self.assertEqual(('telemetry', ()), d.claude_collection_mode(config, state, 2800.0))

    def test_slow_ticks_alternate_roster_and_due_direct_collection(self):
        import json
        d = self.daemon
        state = d.default_state()
        payload = {'activeAccountNumber': 1, 'accounts': [
            {'number': 1, 'email': 'fixture@example.test',
             'organizationUuid': 'fixture-org', 'usageStatus': 'missing'}]}
        state['claudeTelemetry'] = {'at': 1000.0, 'payload': payload}
        config = {'pollSeconds': 900, 'host': {'role': 'server'},
                  'probing': {'directMinIntervalSeconds': 900},
                  'claude': {'homes': [str(self.config_root / 'absent-home')],
                             'directFallback': True}}
        with patch.object(d, '_run_claude_roster', return_value=(0, json.dumps(payload), '')), \
                patch.object(d, 'run_command', return_value=(1, '', 'fixture isolation')), \
                patch.object(d, 'direct_probe_budget', return_value=SimpleNamespace(allowed=True)):
            for now, expected in [(1900.0, 'telemetry'), (2800.0, 'direct'),
                                  (3700.0, 'telemetry'), (4600.0, 'direct')]:
                with self.subTest(now=now):
                    mode, slots = d.claude_collection_mode(config, state, now)
                    self.assertEqual(expected, mode)
                    d.collect_claude(config['claude'], now, self.log, state,
                                    telemetry=mode == 'telemetry', probe_slots=[],
                                    runtime_config=config)
