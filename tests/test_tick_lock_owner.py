"""Control ownership regressions; every kernel lock lives in a temporary root."""
import fcntl
import gc
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from unittest.mock import patch

from tests.test_subswitchd_unit import DAEMON_DIR, SubswitchdTestCase


class ControlOwnershipTests(SubswitchdTestCase):
    def test_is_held_never_acquires_a_kernel_lock(self):
        owner = self.d.acquire_control_lock()
        try:
            # Simulate a lost kernel lock: a validation must not silently take it.
            fcntl.flock(owner._fd, fcntl.LOCK_UN)
            owner.is_held()
            with self.d.CONTROL_LOCK_PATH.open('a+') as contender:
                fcntl.flock(contender.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            owner.release()

    def test_live_validation_makes_no_flock_calls(self):
        owner = self.d.acquire_control_lock()
        try:
            with patch.object(self.d.fcntl, 'flock', wraps=fcntl.flock) as flock:
                self.assertTrue(owner.is_held())
            flock.assert_not_called()
        finally:
            owner.release()

    def test_invalid_borrowed_capability_never_falls_back_to_acquisition(self):
        stale = self.d.acquire_control_lock()
        stale.release()
        for helper in (self.d._persist_delivery_state, self.d._persist_claude_lane_state):
            with self.subTest(helper=helper.__name__), patch.object(
                self.d, 'acquire_control_lock', side_effect=AssertionError('nested acquire')
            ) as acquire:
                with self.assertRaisesRegex(RuntimeError, 'capability'):
                    helper(self.d.default_state(), stale)
                acquire.assert_not_called()

    def test_unregistered_owner_with_kernel_lock_is_rejected_without_relocking(self):
        owner = self.d.acquire_control_lock()
        # Inject the reported state, not a claim about how production reached it.
        self.d._CONTROL_LOCK_REGISTRY.pop(id(owner))
        try:
            self.assertFalse(owner.is_held())
            with self.d.CONTROL_LOCK_PATH.open('a+') as contender:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(contender.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch.object(
                self.d, 'acquire_control_lock', side_effect=AssertionError('would self-deadlock')
            ) as acquire:
                with self.assertRaisesRegex(RuntimeError, 'capability'):
                    self.d._persist_claude_lane_state(self.d.default_state(), owner)
                acquire.assert_not_called()
        finally:
            owner.release()

    def test_duplicate_acquisition_fails_before_opening_another_fd(self):
        owner = self.d.acquire_control_lock()
        try:
            with patch.object(Path, 'open', side_effect=AssertionError('second fd')):
                with self.assertRaisesRegex(RuntimeError, 'already owned'):
                    self.d.acquire_control_lock()
                self.assertIsNone(self.d.acquire_control_lock(timeout_seconds=0))
        finally:
            owner.release()

    def test_release_is_idempotent(self):
        owner = self.d.acquire_control_lock()
        owner.release()
        owner.release()
        self.assertFalse(owner.is_held())
        self.assertEqual({}, self.d._CONTROL_LOCK_REGISTRY)

    def test_registry_keeps_the_owner_alive_until_release(self):
        owner = self.d.acquire_control_lock()
        key = id(owner)
        del owner
        gc.collect()
        owner = self.d._CONTROL_LOCK_REGISTRY[key][0]
        try:
            self.assertEqual(key, id(owner))
            self.assertTrue(owner.is_held())
            with self.d.CONTROL_LOCK_PATH.open('a+') as contender:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(contender.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            owner.release()

    def test_unlock_error_still_closes_fd_before_removing_registry_entry(self):
        owner = self.d.acquire_control_lock()
        real_flock = fcntl.flock

        def fail_unlock(fd, operation):
            if operation == fcntl.LOCK_UN:
                self.assertIs(owner, self.d._CONTROL_LOCK_REGISTRY[id(owner)][0])
                raise OSError('injected unlock failure')
            return real_flock(fd, operation)

        with patch.object(self.d.fcntl, 'flock', side_effect=fail_unlock):
            with self.assertRaisesRegex(OSError, 'injected unlock failure'):
                owner.release()
        self.assertTrue(owner._handle.closed)
        self.assertEqual({}, self.d._CONTROL_LOCK_REGISTRY)
        with self.d.CONTROL_LOCK_PATH.open('a+') as contender:
            real_flock(contender.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_real_daemon_keepalive_and_next_tick_allow_codex_home_under_five_seconds(self):
        root = self.config_root
        root.mkdir(mode=0o700)
        home = root / 'codex-home'
        home.mkdir(mode=0o700)
        auth = home / 'auth.json'
        auth.write_text(json.dumps({'tokens': {'account_id': 'fixture', 'access_token': 'fixture'}}))
        auth.chmod(0o600)
        lane = root / 'claude-lane'
        lane.mkdir(mode=0o700)
        lane_b = root / 'claude-lane-b'
        lane_b.mkdir(mode=0o700)
        config = {
            'enforce': False, 'notify': False, 'dailyProof': {'enabled': False},
            'alerts': {'rawClaudeProcesses': False},
            'claude': {'enabled': False, 'homes': [str(lane), str(lane_b)], 'lanes': [str(lane), str(lane_b)], 'laneMode': 'enforce'},
            'codex': {'enabled': False, 'homes': [str(home)]},
        }
        (root / 'config.json').write_text(json.dumps(config))
        pointer = root / 'codex-current'
        pointer.write_text(str(home) + '\n')
        pointer.chmod(0o600)
        digest = self.d.account_digest('fixture-org', 'fixture@example.test')
        store = root / 'claude-store'
        store.mkdir(mode=0o700)
        record = store / (digest + '.json')
        record.write_text(json.dumps({
            'schemaVersion': 1, 'digest': digest, 'email': 'fixture@example.test',
            'organizationUuid': 'fixture-org',
            'claudeAiOauth': {'accessToken': 'old-fixture', 'refreshToken': 'fixture'},
        }))
        record.chmod(0o600)
        script = r'''
import json, os, subprocess, sys, time
from pathlib import Path
sys.path.insert(0, os.environ['DAEMON_DIR'])
import subswitchd as d
root = d.CONFIG_ROOT
# Only the external provider executable is replaced. Real main, ticks,
# keepalive guard, journal, persistence and flock run unchanged.
child = r"""
import json, sys, time
from pathlib import Path
root, home = map(Path, sys.argv[1:])
(root / 'child-running').touch()
deadline = time.monotonic() + 15
while not (root / 'child-continue').exists():
    if time.monotonic() > deadline: raise RuntimeError('parent timeout')
    time.sleep(.01)
p = home / '.credentials.json'
v = json.loads(p.read_text())
v['claudeAiOauth']['accessToken'] = 'refreshed-fixture'
p.write_text(json.dumps(v))
"""
def run(command, **kwargs):
    assert Path(command[0]).name == 'claude-keepalive', command
    assert not d._CONTROL_LOCK_REGISTRY, 'child launched with control lock held'
    p = subprocess.run([sys.executable, '-c', child, str(root), command[-1]],
                       env=kwargs['env'], capture_output=True, text=True, timeout=20)
    return p.returncode, p.stdout, p.stderr
d.run_command = run
real_tick = d.tick
count = 0
def tick(*args, **kwargs):
    global count
    result = real_tick(*args, **kwargs)
    assert not d._CONTROL_LOCK_REGISTRY, 'tick leaked ownership'
    count += 1
    if count == 2:
        (root / 'two-ticks').touch()
    return result
d.tick = tick
d.next_poll_delay = lambda *args: .01
raise SystemExit(d.main([], inventory_source=lambda: {}))
'''
        env = dict(os.environ, SUBSWITCH_CONFIG_HOME=str(root), DAEMON_DIR=str(DAEMON_DIR),
                   HOME=str(root), XDG_CONFIG_HOME=str(root / 'xdg'))
        process = subprocess.Popen([sys.executable, '-c', script], env=env,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            for marker in ('child-running', 'two-ticks'):
                deadline = time.monotonic() + 20
                while not (root / marker).exists():
                    if process.poll() is not None:
                        self.fail('daemon exited: %r' % (process.communicate(),))
                    if time.monotonic() >= deadline:
                        self.fail('daemon did not reach ' + marker)
                    time.sleep(.01)
                started = time.monotonic()
                control = subprocess.run(
                    [sys.executable, str(DAEMON_DIR / 'subswitchd.py'), 'codex-home'],
                    env=env, capture_output=True, text=True, timeout=5,
                )
                elapsed = time.monotonic() - started
                self.assertEqual(0, control.returncode, control.stderr)
                self.assertEqual(str(home) + '\n', control.stdout)
                self.assertLess(elapsed, 5)
                print('%s: codex-home rc=0 elapsed=%.3fs' % (marker, elapsed))
                (root / 'child-continue').touch()
            saved = json.loads((root / 'state.json').read_text())
            self.assertEqual('refreshed', saved['claudeStoreKeepalives'][digest]['status'])
            self.assertEqual('refreshed-fixture', json.loads(record.read_text())['claudeAiOauth']['accessToken'])
            self.assertFalse((root / 'claude-lane-journal.json').exists())
            process.terminate()
            stdout, stderr = process.communicate(timeout=5)
            self.assertEqual(0, process.returncode, stderr or stdout)
        finally:
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=5)
