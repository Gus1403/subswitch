"""Offline package-boundary checks for the controlled Claude updater."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest


UPDATER = Path(__file__).resolve().parents[1] / 'bin/claude-update'


def package_at(path, version, *, stub=False, reported=None):
    (path / 'bin').mkdir(parents=True)
    (path / 'package.json').write_text(json.dumps({'version': version}))
    binary = path / 'bin/claude.exe'
    binary.write_text('#!/bin/sh\nprintf "%s\\n" "' + (reported or version) + '"\n'
                      + ('' if stub else '#' * 110_000 + '\n'))
    binary.chmod(0o755)


class ClaudeUpdateTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.parent = self.root / 'node_modules/@anthropic-ai'
        self.live = self.parent / 'claude-code'
        package_at(self.live, '1.0.0')
        self.launcher = self.root / 'claude'
        self.launcher.symlink_to(self.live / 'bin/claude.exe')
        fakebin = self.root / 'fakebin'
        fakebin.mkdir()
        npm = fakebin / 'npm'
        npm.write_text('''#!/usr/bin/python3
import json, os, pathlib, sys, time
args = sys.argv[1:]
if args[:1] == ['view']:
    if os.environ.get('FAKE_VIEW_CALLS'):
        with open(os.environ['FAKE_VIEW_CALLS'], 'a') as sink:
            sink.write('view\\n')
    print(os.environ['FAKE_LATEST'])
elif args[:1] == ['install']:
    if os.environ.get('FAKE_SLEEP'):
        pathlib.Path(os.environ['FAKE_SLEEP']).write_text('started')
        time.sleep(3)
    prefix = pathlib.Path(args[args.index('--prefix') + 1])
    pkg = prefix / 'node_modules/@anthropic-ai/claude-code'
    (pkg / 'bin').mkdir(parents=True)
    version = args[-1].rsplit('@', 1)[1]
    (pkg / 'package.json').write_text(json.dumps({'version': version}))
    binary = pkg / 'bin/claude.exe'
    reported = os.environ.get('FAKE_REPORTED', version)
    binary.write_text('#!/bin/sh\\nprintf "%s\\\\n" "' + reported + '"\\n'
                      + ('' if os.environ.get('FAKE_STUB') else '#' * 110000 + '\\n'))
    binary.chmod(0o755)
else:
    sys.exit(2)
''')
        npm.chmod(0o755)
        self.env = dict(os.environ, PATH=f'{fakebin}:/usr/bin:/bin', FAKE_LATEST='2.0.0')
        self.command = [str(UPDATER), '--package-dir', str(self.live),
                        '--launcher', str(self.launcher), '--lock-file', str(self.root / 'lock'),
                        '--log-file', str(self.root / 'update.log')]

    def call(self, *args, env=None):
        return subprocess.run([*self.command, *args], env=env or self.env,
                              capture_output=True, text=True, timeout=15)

    def test_equal_version_is_noop(self):
        env = dict(self.env, FAKE_LATEST='1.0.0')
        self.assertEqual(self.call(env=env).returncode, 0)
        self.assertEqual(version_of(self.live), '1.0.0')
        self.assertFalse((self.parent / '.claude-code-previous').exists())
        self.assertIn('already current', (self.root / 'update.log').read_text())

    def test_update_then_rollback(self):
        self.assertEqual(self.call().returncode, 0)
        self.assertEqual(version_of(self.live), '2.0.0')
        self.assertEqual(version_of(self.parent / '.claude-code-previous'), '1.0.0')
        self.assertEqual(self.call('--rollback').returncode, 0)
        self.assertEqual(version_of(self.live), '1.0.0')
        self.assertEqual(version_of(self.parent / '.claude-code-previous'), '2.0.0')

    def test_second_update_keeps_one_previous_generation(self):
        self.assertEqual(self.call().returncode, 0)
        self.assertEqual(self.call(env=dict(self.env, FAKE_LATEST='3.0.0')).returncode, 0)
        self.assertEqual(version_of(self.live), '3.0.0')
        self.assertEqual(version_of(self.parent / '.claude-code-previous'), '2.0.0')

    def test_stub_is_refused_before_swap(self):
        result = self.call(env=dict(self.env, FAKE_STUB='1'))
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(version_of(self.live), '1.0.0')

    def test_wrong_staged_version_is_refused(self):
        result = self.call(env=dict(self.env, FAKE_REPORTED='9.0.0'))
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(version_of(self.live), '1.0.0')

    def test_failed_live_verification_restores_original(self):
        self.launcher.unlink()
        self.launcher.write_text('#!/bin/sh\necho wrong\n')
        self.launcher.chmod(0o755)
        result = self.call()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('original restored', result.stderr)
        self.assertEqual(version_of(self.live), '1.0.0')

    def test_concurrent_invocation_exits(self):
        started = self.root / 'started'
        views = self.root / 'views'
        env = dict(self.env, FAKE_SLEEP=str(started), FAKE_VIEW_CALLS=str(views))
        first = subprocess.Popen(self.command, env=env, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True)
        try:
            for _ in range(100):
                if started.exists():
                    break
                time.sleep(.02)
            self.assertTrue(started.exists())
            second = self.call(env=env)
            self.assertNotEqual(second.returncode, 0)
            self.assertIn('another updater is running', second.stderr)
            self.assertEqual(first.communicate(timeout=10)[0], '')
            self.assertEqual(first.returncode, 0)
            self.assertEqual(views.read_text().splitlines(), ['view'])
        finally:
            if first.poll() is None:
                first.kill()
                first.wait()
            first.stdout.close()
            first.stderr.close()

    def test_dry_run_has_no_writes(self):
        result = self.call('--dry-run')
        self.assertEqual(result.returncode, 0)
        self.assertIn('would stage and exchange', result.stdout)
        self.assertFalse((self.root / 'lock').exists())
        self.assertFalse((self.root / 'update.log').exists())


def version_of(path):
    return json.loads((path / 'package.json').read_text())['version']


if __name__ == '__main__':
    unittest.main()
