"""Launch journal and claim safety at the live Forge execution boundary."""
import contextlib
import copy
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import threading
from unittest.mock import Mock, patch

from tests.test_subswitchd_unit import SubswitchdTestCase
from tests.test_claude_lanes import DIGESTS, IDENTITIES
import forge_execution as f

ROOT = Path(__file__).resolve().parents[1]


def module(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    result = importlib.util.module_from_spec(spec)
    loader.exec_module(result)
    return result


class ForgeLaunchTests(SubswitchdTestCase):
    def setup_lifecycle(self):
        homes = [str(Path(self.tempdir.name) / ('home%d' % i)) for i in range(4)]
        self.config = {'claude': {'homes': homes}}
        self.state = self.d.default_state()
        for i, home in enumerate(homes):
            path = Path(home)
            path.mkdir(mode=0o700)
            credential = {'claudeAiOauth': {
                'accessToken': 'fixture-%d' % i,
                'refreshToken': 'fixture-refresh', 'expiresAt': 4102444800000,
            }}
            target = path / '.credentials.json'
            target.write_text(json.dumps(credential))
            target.chmod(0o600)
            self.state.setdefault('claudeLaneBindings', {})[home] = dict(
                IDENTITIES[i], digest=DIGESTS[i],
                accessTokenDigest=self.d._claude_access_token_digest(credential),
                credentialChangedAt=900,
            )
        self.config_root.mkdir(exist_ok=True)
        self.pointer = module('forge_pointer_fixture', ROOT / 'bin/claude_pointer.py')
        self.journal = dict(version=1, epoch='epoch-one', sequence=0, intents={})
        proc = Path(self.tempdir.name) / 'proc'; proc.mkdir()
        own = proc / str(os.getpid()); own.mkdir()
        (own / 'stat').write_text('1 (python) ' + ' '.join(['0'] * 19 + ['123']))
        (own / 'cmdline').write_bytes(b'python\0')
        self.proc = proc
        proc_patch = patch.object(self.d, 'CLAUDE_PROC_ROOT', proc)
        proc_patch.start(); self.addCleanup(proc_patch.stop)
        self.persist()

    def persist(self):
        for name, value in [('config.json', self.config), ('state.json', self.state), ('allocation-authority.json', self.journal)]:
            self.d.atomic_write(self.config_root / name, json.dumps(value))



    def launch(self, home):
        with patch.object(self.pointer, '_runtime_config', return_value=self.config), \
             patch.object(self.pointer, 'select_launch_home', return_value=Path(home)), \
             patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': home}), \
             patch.object(f.os, 'execv') as execute, \
             patch.object(self.d.time, 'time', return_value=1000):
            f.launch(self.d, self.pointer, '/fixture/claude', ['--model', 'opus'])
            return execute.call_args







    def test_real_launch_reservation_and_concurrent_mac_fence(self):
        self.setup_lifecycle()
        home = self.config['claude']['homes'][2]  # Forge's fresh first choice
        self.assertEqual('/fixture/claude', self.launch(home).args[0])
        journal = f.load(self.config_root)
        self.assertEqual(DIGESTS[2], journal['forgeLaunches'][str(os.getpid())]['digest'])
        # The actual launch boundary waits on the control lock before it reads
        # a newly recorded execution fence.
        entered, done = threading.Event(), threading.Event()
        errors = []
        held = self.d.acquire_control_lock()
        def pending():
            entered.set()
            try:
                self.launch(self.config['claude']['homes'][3])
            except ValueError as error:
                errors.append(str(error))
            finally:
                done.set()
        worker = threading.Thread(target=pending)
        worker.start(); self.assertTrue(entered.wait(1))
        try:
            self.assertFalse(done.is_set())
            self.journal['executionFences'] = {
                DIGESTS[3]: dict(exclusiveHost='mac', epoch='epoch-one')}
            self.persist()
        finally:
            self.d.release_control_lock(held)
        worker.join(3)
        self.assertTrue(done.is_set())
        self.assertEqual(['mac-grant-outstanding'], errors)

    def test_launch_waits_through_transient_control_lock_contention(self):
        self.setup_lifecycle()
        home = self.config['claude']['homes'][2]
        held = self.d.acquire_control_lock()
        acquire = self.d.acquire_control_lock
        entered = threading.Event()
        result = {}

        def observed_acquire(*args, **kwargs):
            entered.set()
            return acquire(*args, **kwargs)

        def pending():
            try:
                result['exec'] = self.launch(home)
            except Exception as error:
                result['error'] = error

        worker = threading.Thread(target=pending)
        try:
            with patch.object(self.d, 'acquire_control_lock', side_effect=observed_acquire):
                worker.start()
                self.assertTrue(entered.wait(1))
                self.assertFalse('exec' in result or 'error' in result)
                threading.Event().wait(1.5)
        finally:
            self.d.release_control_lock(held)
            if worker.ident is not None:
                worker.join(12)
        self.assertFalse(worker.is_alive())
        self.assertNotIn('error', result, str(result.get('error')))
        self.assertEqual('/fixture/claude', result['exec'].args[0])
        claim = f.load(self.config_root)['forgeLaunches'][str(os.getpid())]
        self.assertEqual(DIGESTS[2], claim['digest'])
        self.assertEqual(home, claim['home'])

    def test_shadow_launch_bypasses_authority_lock_and_empty_home_fails(self):
        self.setup_lifecycle()
        (self.d.CONFIG_ROOT / 'allocation-authority.json').unlink()
        self.assertFalse((self.d.CONFIG_ROOT / 'allocation-authority.json').exists())
        home = self.config['claude']['homes'][2]
        with patch.object(self.pointer, '_runtime_config', return_value=self.config), \
             patch.object(f.os, 'execv') as execute, \
             patch.object(self.d, 'acquire_control_lock', side_effect=AssertionError('shadow must not lock')), \
             patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': home}, clear=True):
            f.launch(self.d, self.pointer, '/fixture/claude', [])
        self.assertEqual('/fixture/claude', execute.call_args.args[0])
        with patch.object(self.pointer, '_runtime_config', return_value=self.config), \
             patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': ''}, clear=True):
            self.assertRaisesRegex(ValueError, 'empty CLAUDE_CONFIG_DIR',
                                   f.launch, self.d, self.pointer, '/fixture/claude', [])

    def test_authority_launch_lock_is_bounded(self):
        self.setup_lifecycle()
        self.assertEqual(10, f.LAUNCH_CONTROL_LOCK_WAIT_SECONDS)
        with patch.object(self.pointer, '_runtime_config', return_value=self.config), \
             patch.object(self.d, 'acquire_control_lock', return_value=None) as acquire, \
             patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': self.config['claude']['homes'][2]}):
            self.assertRaisesRegex(ValueError, 'execution-control-busy',
                                   f.launch, self.d, self.pointer, '/fixture/claude', [])
        acquire.assert_called_once_with(timeout_seconds=f.LAUNCH_CONTROL_LOCK_WAIT_SECONDS)


    def test_managed_shadow_records_only_current_exact_forward_receipts(self):
        self.setup_lifecycle()
        home = self.config['claude']['homes'][2]
        # Neither local enforcement nor cross-host allocation is active.  A
        # retained authority journal still records a current exact launch, but
        # never calls admission or changes a shadow launch into enforcement.
        for enforce, mode in ((False, 'enforce'), (True, 'shadow')):
            with self.subTest(enforce=enforce, mode=mode):
                self.config['enforce'] = enforce
                self.config['claude']['laneMode'] = mode
                self.persist()
                with patch.object(self.d, '_claude_token_email', side_effect=AssertionError('launch must not probe')):
                    launched = self.launch(home)
                claim = f.load(self.config_root)['forgeLaunches'][str(os.getpid())]
                self.assertEqual(dict(pid=str(os.getpid()), birth=123, digest=DIGESTS[2], home=home,
                                      epoch='epoch-one', accountIdentityChangedAt=900), claim)
                self.assertEqual(('/fixture/claude', ['/fixture/claude', '--model', 'opus']),
                                 (launched.args[0], launched.args[1]))
        # No current token/generation proof is a non-enforcing observation
        # limit, not a manufactured receipt or a new launch failure.
        self.journal['forgeLaunches'] = {}
        self.state['claudeLaneBindings'][home]['accessTokenDigest'] = 'stale'
        self.persist()
        self.assertEqual('/fixture/claude', self.launch(home).args[0])
        self.assertFalse(f.load(self.config_root).get('forgeLaunches'))
        self.state['claudeLaneBindings'][home]['accessTokenDigest'] = self.d._claude_access_token_digest(
            self.d.read_lane_credential(Path(home)))
        self.state['claudeLaneBindings'][home].pop('credentialChangedAt')
        self.persist()
        self.assertEqual('/fixture/claude', self.launch(home).args[0])
        self.assertFalse(f.load(self.config_root).get('forgeLaunches'))
        # A pinned API override keeps its existing shadow behavior, but cannot
        # be attributed to the selected home's credential receipt.
        self.state['claudeLaneBindings'][home]['credentialChangedAt'] = 900
        self.persist()
        with patch.object(self.pointer, '_runtime_config', return_value=self.config), \
             patch.dict(os.environ, {'CLAUDE_CONFIG_DIR': home, 'ANTHROPIC_API_KEY': 'fixture'}, clear=True), \
             patch.object(f.os, 'execv') as execute:
            f.launch(self.d, self.pointer, '/fixture/claude', ['--model', 'opus'])
        self.assertEqual('/fixture/claude', execute.call_args.args[0])
        self.assertFalse(f.load(self.config_root).get('forgeLaunches'))
        # A retained cross-host fence keeps its existing refusal semantics.
        self.journal['executionFences'] = {DIGESTS[2]: dict(exclusiveHost='mac', epoch='epoch-one')}
        self.persist()
        self.assertRaisesRegex(ValueError, 'mac-grant-outstanding', self.launch, home)

    def test_shadow_missing_provider_identity_launches_without_receipt(self):
        self.setup_lifecycle()
        self.config['claude']['laneMode'] = 'shadow'
        home = self.config['claude']['homes'][2]
        original_binding = dict(self.state['claudeLaneBindings'][home])
        for field in ('email', 'organizationUuid'):
            with self.subTest(field=field):
                self.state['claudeLaneBindings'][home] = dict(original_binding)
                self.state['claudeLaneBindings'][home].pop(field)
                self.persist()
                self.assertEqual('/fixture/claude', self.launch(home).args[0])
                self.assertFalse(f.load(self.config_root).get('forgeLaunches'))

    def test_launch_claim_pruning_requires_actual_birth_or_absence(self):
        self.setup_lifecycle()
        pid = str(os.getpid())
        claim = dict(pid=pid, birth=123, digest=DIGESTS[2],
                     home=self.config['claude']['homes'][2], epoch='foreign-old-epoch')
        self.journal['forgeLaunches'] = {pid: claim}
        self.persist()
        # A live PID with unreadable birth remains unknown, even with an old epoch.
        with patch.object(self.d, '_linux_process_start_time', return_value=None):
            f.prune_exited_launch_claims(self.d, self.journal)
        self.assertIn(pid, self.journal['forgeLaunches'])
        # A proved different birth retires the old launch claim.
        with patch.object(self.d, '_linux_process_start_time', return_value=124):
            f.prune_exited_launch_claims(self.d, self.journal)
        self.assertEqual({}, self.journal['forgeLaunches'])
        for field in ('home', 'epoch', 'birth', 'digest'):
            with self.subTest(field=field):
                broken = dict(claim); broken.pop(field)
                self.journal['forgeLaunches'] = {pid: broken}
                self.persist()
                self.assertRaisesRegex(ValueError, 'claim-corrupt', f.load, self.config_root)


def load_tests(loader, tests, pattern):
    import unittest
    names = [name for name in ForgeLaunchTests.__dict__ if name.startswith('test_')]
    return unittest.TestSuite(ForgeLaunchTests(name) for name in names)
