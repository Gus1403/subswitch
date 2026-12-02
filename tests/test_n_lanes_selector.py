"""Offline N-lane dispatch and daemon contracts; all state lives in temp roots."""
import concurrent.futures
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from collections import Counter
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'daemon'))
import subswitchd
from claude_lanes import LaneError, LaneManager, account_digest, configured_lanes
from policy import AccountSnapshot, ProviderSnapshot, Window, WindowKind

spec = importlib.util.spec_from_file_location('n_lane_pointer', ROOT / 'bin/claude_pointer.py')
pointer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pointer)


class NLaneTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config_root = self.root / 'config'
        self.config_root.mkdir(mode=0o700)
        self.env = patch.dict(os.environ, {'SUBSWITCH_CONFIG_HOME': str(self.config_root)})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.paths = patch.multiple(subswitchd, **subswitchd.subswitch_paths(self.config_root))
        self.paths.start()
        self.addCleanup(self.paths.stop)
        self.now = time.time()
        self.homes = []
        self.state = {'claudeLaneBindings': {}, 'claudeLaneVerifiedProfiles': {},
                      'probeLedger': {'claude': {}}}
        for index in range(4):
            home = self.root / ('home-%d' % index)
            home.mkdir(mode=0o700)
            self.homes.append(home)
            token = 'fixture-token-%d' % index
            identity = {'organizationUuid': 'org-%d' % index, 'email': 'a%d@example.test' % index}
            digest = account_digest(identity['organizationUuid'], identity['email'])
            record = {**identity, 'claudeAiOauth': {'accessToken': token, 'refreshToken': token + '-refresh',
                                                  'expiresAt': (self.now + 10000) * 1000}}
            path = home / '.credentials.json'
            path.write_text(json.dumps(record))
            path.chmod(0o600)
            binding = {**identity, 'digest': digest, 'accessTokenDigest': hashlib.sha256(token.encode()).hexdigest()}
            self.state['claudeLaneBindings'][str(home)] = binding
            self.state['claudeLaneVerifiedProfiles'][str(index + 1)] = binding.copy()
            self.state['probeLedger']['claude'][str(index + 1)] = {
                'source': 'direct', 'direct_reason': 'success', 'observed_at': self.now,
                'cache_identity': subswitchd._identity_digest(subswitchd._claude_usage_identity(identity['organizationUuid'], identity['email'])),
                'windows': [{'name': name, 'used_percent': 20, 'resets_at': self.now + 300}
                            for name in ('fiveHour', 'sevenDay', 'scoped:Fable')]}
        self.config = {'claude': {'homes': list(map(str, self.homes)),
                                 'lanes': list(map(str, self.homes[:3])), 'laneMode': 'enforce'}}
        self.save()

    def save(self):
        (self.config_root / 'config.json').write_text(json.dumps(self.config))
        (self.config_root / 'state.json').write_text(json.dumps(self.state))

    def window(self, index, name='scoped:Fable'):
        return next(w for w in self.state['probeLedger']['claude'][str(index + 1)]['windows'] if w['name'] == name)

    def draws(self, count=30, now=None):
        with patch.object(pointer.time, 'time', return_value=self.now if now is None else now):
            return Counter(pointer.select_launch_home() for _ in range(count))

    def select_cli(self):
        return subprocess.run(
            [sys.executable, str(ROOT / 'bin/claude_pointer.py'), 'select'],
            env=dict(os.environ), capture_output=True, text=True, check=False)

    def assert_cli_fallback(self, home, reason):
        result = self.select_cli()
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(str(home) + '\n', result.stdout)
        self.assertEqual('subswitch claude: launch fallback reason=' + reason + '\n', result.stderr)

    def test_shadow_stale_telemetry_returns_legacy_home_without_touching_pointer(self):
        pointer.atomic_write_active_pointer(self.homes[3])
        self.config['claude']['laneMode'] = 'shadow'
        original = json.loads(json.dumps(self.state))
        before = (self.config_root / 'claude-current').read_bytes()
        for stale in (False, True):
            with self.subTest(stale=stale):
                self.state = json.loads(json.dumps(original))
                for entry in self.state['probeLedger']['claude'].values():
                    entry.update(source='none', direct_reason='429',
                                 observed_at=self.now - 901, windows=[] if not stale else entry['windows'])
                self.save()
                self.assert_cli_fallback(self.homes[3], 'no-eligible-lane')
                self.assertEqual(before, (self.config_root / 'claude-current').read_bytes())

    def test_select_cli_429_prefers_healthier_known_lane_over_rotation_focus(self):
        pointer.atomic_write_active_pointer(self.homes[0])
        for index, used in enumerate((98, 20, 65, 99)):
            entry = self.state['probeLedger']['claude'][str(index + 1)]
            entry.update(source='none', direct_reason='429', probe_allowed=False,
                         observed_at=self.now - 1800)
            for window in entry['windows']:
                window['used_percent'] = used
        self.save()
        before = (self.config_root / 'claude-current').read_bytes()
        for _ in range(3):
            self.assert_cli_fallback(self.homes[1], 'no-eligible-lane')
        self.assertEqual(before, (self.config_root / 'claude-current').read_bytes())

    def test_stale_fallback_rejects_wrong_account_token_and_auth_dead(self):
        pointer.atomic_write_active_pointer(self.homes[0])
        for index, used in enumerate((98, 20, 65, 99)):
            entry = self.state['probeLedger']['claude'][str(index + 1)]
            entry.update(source='none', direct_reason='429', observed_at=self.now - 1800)
            for window in entry['windows']:
                window['used_percent'] = used
        original = json.loads(json.dumps(self.state))
        for case in ('identity', 'token', 'auth', 'wall'):
            with self.subTest(case=case):
                self.state = json.loads(json.dumps(original))
                if case == 'identity':
                    self.state['probeLedger']['claude']['2']['cache_identity'] = 'wrong'
                if case == 'token':
                    self.state['claudeLaneBindings'][str(self.homes[1])]['accessTokenDigest'] = 'old'
                if case == 'auth':
                    self.state['providers'] = {'claude': {'auth_dead_accounts': {'claude': {'2': True}}}}
                if case == 'wall':
                    self.window(1)['used_percent'] = 100
                self.save()
                self.assert_cli_fallback(self.homes[2], 'no-eligible-lane')

    def test_select_cli_single_lane_without_evidence_exits_zero(self):
        self.config['claude']['homes'] = [str(self.homes[0])]
        self.config['claude']['lanes'] = [str(self.homes[0])]
        self.state = {}
        self.save()
        self.assert_cli_fallback(self.homes[0], 'no-eligible-lane')

    def test_select_cli_missing_or_corrupt_state_returns_home(self):
        state_path = self.config_root / 'state.json'
        for content in (None, '{broken', '[]'):
            with self.subTest(content=content):
                if content is None:
                    state_path.unlink()
                else:
                    state_path.write_text(content)
                self.assert_cli_fallback(self.homes[0], 'usage-state-unavailable')
                self.assertEqual(self.homes[0], pointer.read_active_pointer())

    def test_select_cli_recovery_journal_returns_legacy_home(self):
        pointer.atomic_write_active_pointer(self.homes[3])
        journal = self.config_root / 'claude-lane-journal.json'
        journal.write_text('{"phase":"persistence"}')
        before = {h: (h / '.credentials.json').read_bytes() for h in self.homes}
        self.assert_cli_fallback(self.homes[3], 'handoff-recovery-pending')
        self.assertEqual('{"phase":"persistence"}', journal.read_text())
        self.assertEqual(before, {h: (h / '.credentials.json').read_bytes() for h in self.homes})
        self.assertFalse((self.config_root / 'control.lock').exists())

    def test_shadow_fresh_usage_dispatches_not_active_pointer_with_exact_weights(self):
        pointer.atomic_write_active_pointer(self.homes[3])
        self.config['claude']['laneMode'] = 'shadow'
        for entry in self.state['probeLedger']['claude'].values():
            for window in entry['windows']:
                window['resets_at'] = self.now + 7200
        # Base capacity is 64, 16, 4.  The same 48h reset urgency applies to
        # each lane, but its gradual 25-point headroom guard keeps the 80%-used
        # lane from receiving the old exact 16:4:1 share.
        for index, used in enumerate((20, 60, 80)):
            for window in self.state['probeLedger']['claude'][str(index + 1)]['windows']:
                window['used_percent'] = used
        self.save()
        before = (self.config_root / 'claude-current').read_bytes()
        counts = Counter()
        for _ in range(42):
            result = self.select_cli()
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertEqual('', result.stderr)
            counts[result.stdout.strip()] += 1
        self.assertEqual(dict(zip(map(str, self.homes[:3]), (34, 7, 1))), counts)
        self.assertNotIn(str(self.homes[3]), counts)
        self.assertEqual(before, (self.config_root / 'claude-current').read_bytes())

    def test_three_two_one_and_window_reopens(self):
        self.assertEqual(Counter({h: 10 for h in self.homes[:3]}), self.draws())
        self.window(0)['used_percent'] = 100
        self.save()
        self.assertEqual(Counter({h: 15 for h in self.homes[1:3]}), self.draws())
        self.window(1, 'fiveHour')['used_percent'] = 100
        self.save()
        self.assertEqual(Counter({self.homes[2]: 30}), self.draws())
        # Crossing a reset is not proof of new capacity. Require a new observation.
        self.assertIsNone(pointer._launch_weight(self.homes[0], tuple(self.homes), self.state, self.now + 301))
        for entry in self.state['probeLedger']['claude'].values():
            entry['observed_at'] = self.now + 301
            for window in entry['windows']:
                window.update(used_percent=0, resets_at=self.now + 18000)
        self.save()
        self.assertEqual(Counter({h: 10 for h in self.homes[:3]}), self.draws(now=self.now + 301))

    def test_fresh_observation_reincorporates_after_old_sample_expires(self):
        self.window(0)['used_percent'] = 100
        self.save()
        self.assertNotIn(self.homes[0], self.draws())
        self.window(0)['used_percent'] = 0
        for entry in self.state['probeLedger']['claude'].values():
            entry['observed_at'] = self.now + 1000
            for window in entry['windows']:
                window['resets_at'] = self.now + 2000
        self.save()
        self.assertEqual(set(self.homes[:3]), set(self.draws(now=self.now + 1000)))

    def test_each_window_blocks_independently_and_proven_exhausted_pointer_fails_closed(self):
        for index, name in enumerate(('fiveHour', 'sevenDay', 'scoped:Fable')):
            self.window(index, name)['used_percent'] = 100
        self.save()
        with self.assertRaisesRegex(pointer.PointerError, 'no eligible Claude lane'):
            self.draws(1)

    def test_incomplete_or_just_reset_capacity_is_unknown_not_exhausted(self):
        pointer.atomic_write_active_pointer(self.homes[0])
        self.config['claude']['lanes'] = [str(self.homes[0])]
        original = json.loads(json.dumps(self.state))
        for case in ('reset', 'missing', 'duplicate'):
            with self.subTest(case=case):
                self.state = json.loads(json.dumps(original))
                windows = self.state['probeLedger']['claude']['1']['windows']
                if case == 'reset':
                    for window in windows:
                        window['resets_at'] = self.now - 1
                elif case == 'missing':
                    windows.pop()
                else:
                    windows.append(dict(windows[-1]))
                self.save()
                self.assertEqual(Counter({self.homes[0]: 1}), self.draws(1))

    def test_stale_usage_does_not_erase_live_account_denial(self):
        pointer.atomic_write_active_pointer(self.homes[0])
        self.config['claude']['lanes'] = [str(self.homes[0])]
        self.state['probeLedger']['claude']['1']['observed_at'] = self.now - 1800
        self.state['providers'] = {'claude': {'exhausted': {'1': {
            'resetAt': self.now + 3600, 'home': str(self.homes[0]),
            'accountDigest': self.state['claudeLaneBindings'][str(self.homes[0])]['digest'],
        }}}}
        self.save()
        with self.assertRaisesRegex(pointer.PointerError, 'no eligible Claude lane'):
            self.draws(1)

    def test_verified_denial_cannot_fall_back_to_same_pointer(self):
        pointer.atomic_write_active_pointer(self.homes[0])
        self.config['claude']['lanes'] = [str(self.homes[0])]
        for case in ('auth', 'drained', 'wall', 'probe'):
            with self.subTest(case=case):
                self.state.pop('providers', None)
                self.state.pop('claudeLaneDrainedHomes', None)
                self.state['probeLedger']['claude']['1'].pop('probe_allowed', None)
                if case == 'auth':
                    self.state['providers'] = {'claude': {'auth_dead_accounts': {'claude': {'1': True}}}}
                elif case == 'drained':
                    self.state['claudeLaneDrainedHomes'] = {str(self.homes[0]): {'at': self.now}}
                elif case == 'wall':
                    self.state['providers'] = {'claude': {'exhausted': {'1': {
                        'resetAt': self.now + 300, 'home': str(self.homes[0]),
                        'accountDigest': self.state['claudeLaneBindings'][str(self.homes[0])]['digest'],
                    }}}}
                else:
                    self.state['probeLedger']['claude']['1']['probe_allowed'] = False
                self.save()
                with self.assertRaisesRegex(pointer.PointerError, 'no eligible Claude lane'):
                    self.draws(1)

    def test_stale_verified_denial_cannot_fall_back_to_same_pointer(self):
        """A stale known denial remains a denial during legacy fallback."""
        pointer.atomic_write_active_pointer(self.homes[0])
        self.config['claude']['lanes'] = [str(self.homes[0])]
        entry = self.state['probeLedger']['claude']['1']
        entry.update(
            probe_allowed=False,
            direct_reason='success',
            observed_at=self.now - 1800,
        )
        self.save()
        with self.assertRaisesRegex(pointer.PointerError, 'no eligible Claude lane'):
            self.draws(1)

    def test_stale_429_remains_unknown_during_legacy_fallback(self):
        """A transport 429 is not evidence that the retained lane is walled."""
        pointer.atomic_write_active_pointer(self.homes[0])
        self.config['claude']['lanes'] = [str(self.homes[0])]
        entry = self.state['probeLedger']['claude']['1']
        entry.update(
            probe_allowed=False,
            direct_reason='429',
            observed_at=self.now - 1800,
        )
        self.save()
        self.assertEqual(self.homes[0], self.draws(1).most_common(1)[0][0])

    def test_fable_has_priority_and_unequal_healthy_lanes_all_receive_work(self):
        self.window(0, 'scoped:Fable')['used_percent'] = 60
        self.window(1, 'sevenDay')['used_percent'] = 60
        self.window(2, 'fiveHour')['used_percent'] = 60
        self.save()
        counts = self.draws(300)
        self.assertGreater(counts[self.homes[2]], counts[self.homes[1]])
        self.assertGreater(counts[self.homes[1]], counts[self.homes[0]])
        self.assertGreater(counts[self.homes[0]], 0)

    def test_equal_healthy_lanes_prefer_the_sooner_usable_reset(self):
        """The 48h launch horizon must reach the existing selector weights."""
        for index, reset in ((0, 49 * 3600), (1, 12 * 3600)):
            for window in self.state['probeLedger']['claude'][str(index + 1)]['windows']:
                window.update(used_percent=30, resets_at=self.now + reset)
        self.window(2)['used_percent'] = 100
        self.save()
        self.assertEqual(self.homes[1], self.draws(1).most_common(1)[0][0])

    def test_missing_harvest_horizon_preserves_policy_default(self):
        self.assertEqual(24 * 3600, pointer._claude_harvest_horizon_seconds({}))

    def test_empty_lanes_still_report_invalid_mode(self):
        self.config['claude'].update(lanes=[], laneMode='bogus')
        self.save()
        result = pointer._cached_launch_routing(tuple(self.homes), self.state, self.now)
        self.assertTrue(all(row['exclusionReason'] == 'invalid-lane-configuration'
                            for row in result.values()))
        with self.assertRaisesRegex(pointer.PointerError, 'laneMode'):
            pointer.select_launch_home()

    def test_retired_allocation_config_is_ignored(self):
        expected = pointer._launch_weight(
            self.homes[0], tuple(self.homes), self.state, self.now,
            runtime_config=self.config,
        )
        actual = pointer._launch_weight(
            self.homes[0], tuple(self.homes), self.state, self.now,
            runtime_config=dict(self.config, allocation=["invalid"]),
        )
        self.assertIsNotNone(expected)
        self.assertEqual(expected, actual)

    def test_selector_reads_existing_claude_harvest_horizon(self):
        # With the existing setting reduced to 24h, neither reset is harvest
        # value and the established lane-order tie break remains deterministic.
        self.config['claude']['harvest'] = {'windowHours': 24}
        for index, reset in ((0, 49 * 3600), (1, 25 * 3600)):
            for window in self.state['probeLedger']['claude'][str(index + 1)]['windows']:
                window.update(used_percent=30, resets_at=self.now + reset)
        self.window(2)['used_percent'] = 100
        self.save()
        self.assertEqual(self.homes[0], self.draws(1).most_common(1)[0][0])

    def test_near_reset_low_headroom_does_not_beat_healthier_peer(self):
        """Reset preference is weighted, never a starvation or wall bypass."""
        for window in self.state['probeLedger']['claude']['1']['windows']:
            window.update(used_percent=20, resets_at=self.now + 49 * 3600)
        for window in self.state['probeLedger']['claude']['2']['windows']:
            window.update(used_percent=89, resets_at=self.now + 60)
        self.window(2)['used_percent'] = 100
        self.save()
        self.assertEqual(self.homes[0], self.draws(1).most_common(1)[0][0])

    def test_stale_unknown_identity_token_change_and_missing_window_fail_closed(self):
        cases = ('stale', 'identity', 'token', 'missing', 'nan', 'auth', 'denied')
        for case in cases:
            with self.subTest(case=case):
                original = json.loads(json.dumps(self.state))
                entry = self.state['probeLedger']['claude']['1']
                if case == 'stale': entry['observed_at'] = self.now - (
                    pointer._observation_freshness_seconds(self.config) + 1
                )
                if case == 'identity': entry['cache_identity'] = 'wrong-account'
                if case == 'token': self.state['claudeLaneBindings'][str(self.homes[0])]['accessTokenDigest'] = 'old-token'
                if case == 'missing': entry['windows'].pop()
                if case == 'nan': entry['windows'][0]['used_percent'] = float('nan')
                if case == 'auth': self.state['providers'] = {'claude': {'auth_dead_accounts': {'claude': {'1': True}}}}
                if case == 'denied': entry['probe_allowed'] = False
                self.save()
                self.assertEqual(set(self.homes[1:3]), set(self.draws()))
                self.state = original

    def test_missing_lane_directory_does_not_disable_peers(self):
        (self.homes[0] / '.credentials.json').unlink()
        self.homes[0].rmdir()
        self.assertEqual(set(self.homes[1:3]), set(self.draws()))

    def test_wall_latch_does_not_override_unexpired_other_window(self):
        self.state['providers'] = {'claude': {'exhausted': {'1': {'resetAt': self.now - 1}}}}
        self.window(0)['used_percent'] = 100
        self.save()
        self.assertNotIn(self.homes[0], self.draws())

    def test_journal_fallback_and_existing_pointer_and_credentials_are_untouched(self):
        path = self.config_root / 'claude-current'
        pointer.atomic_write_active_pointer(self.homes[3])
        before = {h: (h / '.credentials.json').read_bytes() for h in self.homes}
        self.draws()
        self.assertEqual(str(self.homes[3]) + '\n', path.read_text())
        self.assertEqual(before, {h: (h / '.credentials.json').read_bytes() for h in self.homes})
        (self.config_root / 'claude-lane-journal.json').write_text('{}')
        self.assertEqual(Counter({self.homes[3]: 1}), self.draws(1))
        self.assertFalse((self.config_root / 'control.lock').exists())

    def test_simultaneous_shadow_cli_launches_share_dispatch_credits_without_pointer_write(self):
        pointer.atomic_write_active_pointer(self.homes[3])
        self.config['claude']['laneMode'] = 'shadow'
        self.save()
        before = (self.config_root / 'claude-current').read_bytes()
        def select(_):
            return subprocess.check_output([sys.executable, str(ROOT / 'bin/claude_pointer.py'), 'select'],
                                           env=dict(os.environ), text=True).strip()
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            counts = Counter(pool.map(select, range(30)))
        self.assertEqual(Counter({str(h): 10 for h in self.homes[:3]}), counts)
        self.assertEqual(before, (self.config_root / 'claude-current').read_bytes())

    def test_one_two_and_many_lanes_and_physical_slots_survive_reorder(self):
        for count in (1, 2, 3, 4):
            self.config['claude']['lanes'] = list(map(str, reversed(self.homes[:count])))
            self.save()
            self.assertEqual(count, len(configured_lanes(self.config['claude'])))
            self.assertEqual(set(self.homes[:count]), set(self.draws(24)))
            subswitchd.ensure_config()
        for raw in ('bad', [str(self.homes[0])] * 2, ['relative']):
            with self.assertRaises(LaneError):
                configured_lanes({'lanes': raw})

    def test_empty_lanes_preserve_pointer(self):
        pointer.atomic_write_active_pointer(self.homes[3])
        self.config['claude'].update(lanes=[], laneMode='enforce')
        self.save()
        self.assertEqual(self.homes[3], pointer.select_launch_home())

    def test_shadow_excludes_unprovisioned_and_authority_fenced_lanes(self):
        pointer.atomic_write_active_pointer(self.homes[3])
        self.config['claude']['laneMode'] = 'shadow'
        fenced = self.state['claudeLaneBindings'][str(self.homes[0])]['digest']
        self.state['claudeLaneBindings'].pop(str(self.homes[1]))
        self.state['claudeLaneVerifiedProfiles'].pop('2')
        (self.config_root / 'allocation-authority.json').write_text(json.dumps({
            'version': 1, 'epoch': 'fixture', 'sequence': 0, 'intents': {},
            'executionFences': {fenced: {'exclusiveHost': 'mac', 'epoch': 'fixture'}},
            'macExecutionOwners': {}, 'forgeLaunches': {},
        }))
        self.save()
        before = (self.config_root / 'claude-current').read_bytes()
        self.assertEqual(Counter({self.homes[2]: 24}), self.draws(24))
        self.assertEqual(before, (self.config_root / 'claude-current').read_bytes())

    def test_invalid_lane_mode_fails_before_empty_lane_fallback(self):
        self.config['claude'].update(lanes=[], laneMode='unsafe')
        self.save()
        with self.assertRaisesRegex(pointer.PointerError, 'claude.laneMode must be shadow or enforce'):
            pointer.select_launch_home()


if __name__ == '__main__':
    unittest.main()
