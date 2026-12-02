"""Offline regression for Claude launches and tool wrappers (census update: tests/test_fleet_census_update.sh)."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'daemon'))
import forge_execution



class LaunchEnvironmentTests(unittest.TestCase):
    def test_shadow_and_locked_launch_override_parent_autoupdater_setting(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            daemon = Mock(CONFIG_ROOT=root, LaneError=ValueError)
            pointer = Mock()
            pointer._runtime_config.return_value = {'enforce': False, 'claude': {}, 'allocation': {}}
            pointer.select_launch_home.return_value = root / 'home'
            for locked in (False, True):
                if locked:
                    (root / 'allocation-authority.json').write_text('{}')
                with self.subTest(locked=locked), patch.dict(os.environ, {'DISABLE_AUTOUPDATER': '0'}, clear=False), \
                     patch.object(forge_execution.os, 'execv') as execute, \
                     patch.object(forge_execution, 'selection_lock'), \
                     patch.object(forge_execution, 'load', return_value={}):
                    os.environ.pop('CLAUDE_CONFIG_DIR', None)
                    forge_execution.launch(daemon, pointer, '/fixture/claude', ['--resume', 'uuid'])
                    execute.assert_called_once_with('/fixture/claude', ['/fixture/claude', '--resume', 'uuid'])
                    self.assertEqual('1', os.environ['DISABLE_AUTOUPDATER'])
                    self.assertEqual(str(root / 'home'), os.environ['CLAUDE_CONFIG_DIR'])
                    os.environ.pop('CLAUDE_CONFIG_DIR', None)


@unittest.skipUnless(sys.platform.startswith('linux'), 'Linux shim fixture')
class ShimTests(unittest.TestCase):
    def shim_env(self, root, real, marker, wait):
        home = root / 'home'
        home.mkdir()
        (home / '.credentials.json').write_text('{"email":"test@example.invalid","organizationUuid":"test","accessToken":"fixture"}')
        config = root / 'config'
        config.mkdir()
        (config / 'config.json').write_text('{"claude":{"homes":["' + str(home) + '"]}}')
        return dict(os.environ, SUBSWITCH_REAL_CLAUDE=str(real), CLAUDE_TEST_MARKER=str(marker),
                    SUBSWITCH_REAL_CLAUDE_WAIT_S=wait, SUBSWITCH_CONFIG_HOME=str(config),
                    CLAUDE_CONFIG_DIR=str(home))

    def run_shim(self, args, executable=None, wait='0'):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            marker = root / 'ran'
            real = executable or root / 'real-claude'
            if executable is None:
                real.write_text('#!/bin/sh\nprintf "%s|%s\\n" "$*" "$DISABLE_AUTOUPDATER" > "$CLAUDE_TEST_MARKER"\n')
                real.chmod(0o755)
            env = self.shim_env(root, real, marker, wait)
            env['DISABLE_AUTOUPDATER'] = '0'
            result = subprocess.run([str(ROOT / 'bin/claude'), *args], env=env, capture_output=True, text=True)
            return result, marker.read_text() if marker.exists() else None

    def test_tool_wrappers_exit_quietly_before_pointer(self):
        for args in (['-G', '--ignore-files', '--hidden', '-I'],
                     ['-S', 'dfs', '-regextype', 'findutils-default']):
            with self.subTest(args=args):
                result, ran = self.run_shim(args)
                self.assertEqual(127, result.returncode)
                self.assertEqual('', result.stderr)
                self.assertIsNone(ran)

    def test_normal_invocation_reaches_real_claude(self):
        result, ran = self.run_shim(['--version'])
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual('--settings {"effortLevel":"high"} --version|1\n', ran)

    def test_missing_real_executable_waits_for_reappearance(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            real = root / 'real-claude'
            marker = root / 'ran'
            env = self.shim_env(root, real, marker, '2')
            process = subprocess.Popen([str(ROOT / 'bin/claude'), '--version'], env=env,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            time.sleep(1)
            real.write_text('#!/bin/sh\nprintf "ready\\n" > "$CLAUDE_TEST_MARKER"\n')
            real.chmod(0o755)
            _, stderr = process.communicate(timeout=5)
            self.assertEqual(0, process.returncode, stderr)
            self.assertEqual('ready\n', marker.read_text())

    def test_missing_real_executable_exhausts_bound(self):
        with tempfile.TemporaryDirectory() as temporary:
            missing = Path(temporary) / 'absent'
            start = time.monotonic()
            result, ran = self.run_shim(['--version'], executable=missing, wait='0.5')
            self.assertGreaterEqual(time.monotonic() - start, 0.45)
            self.assertEqual(1, result.returncode)
            self.assertEqual('subswitch claude: real Claude executable not found; set SUBSWITCH_REAL_CLAUDE\n', result.stderr)
            self.assertIsNone(ran)

    def test_stale_claude_binary_is_never_a_fallback(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            stale = root / '.local/share/claude-stable/claude.exe'
            stale.parent.mkdir(parents=True)
            stale.write_text('#!/bin/sh\nprintf "stale\\n" > "$CLAUDE_TEST_MARKER"\n')
            stale.chmod(0o755)
            marker = root / 'ran'
            env = self.shim_env(root, stale, marker, '0')
            env['HOME'] = str(root)
            result = subprocess.run([str(ROOT / 'bin/claude'), '--version'], env=env,
                                    capture_output=True, text=True)
            self.assertEqual(1, result.returncode)
            self.assertFalse(marker.exists())


if __name__ == '__main__':
    unittest.main()
