import os
from pathlib import Path
import tempfile
import subprocess
import time
import shutil
import unittest
from unittest.mock import Mock, patch

from tests.test_claude_autoupdate_once import forge_execution


class RelinkLaunchTests(unittest.TestCase):
    def test_shell_exports_precise_bounded_deadline(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / 'home'
            home.mkdir()
            (home / '.credentials.json').write_text('{}')
            config = root / 'config'
            config.mkdir()
            (config / 'config.json').write_text('{}')
            real = root / 'real-claude'
            real.write_text('#!/bin/sh\nexit 0\n')
            real.chmod(0o755)
            shim_bin = root / 'bin'
            shim_bin.mkdir()
            wrapper = shim_bin / 'claude'
            shutil.copy2(Path(__file__).resolve().parents[1] / 'bin/claude', wrapper)
            (shim_bin / 'claude_pointer.py').write_text(
                'import os\nprint(os.environ["SUBSWITCH_CLAUDE_EXEC_DEADLINE"])\n')
            env = dict(os.environ, SUBSWITCH_REAL_CLAUDE=str(real),
                       SUBSWITCH_REAL_CLAUDE_WAIT_S='0.5',
                       SUBSWITCH_CONFIG_HOME=str(config), CLAUDE_CONFIG_DIR=str(home))
            before = time.time()
            result = subprocess.run([str(wrapper)],
                                    env=env, capture_output=True, text=True)
            self.assertEqual(0, result.returncode, result.stderr)
            deadline = float(result.stdout.strip())
            self.assertNotIn('e', result.stdout.lower())
            self.assertGreaterEqual(deadline, before + 0.45)
            self.assertLessEqual(deadline, time.time() + 1)

    def test_explicit_install_does_not_fall_through_to_other_binary(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = str(Path(tmp) / 'relinking-claude')
            with patch.dict(os.environ, {'SUBSWITCH_REAL_CLAUDE': '/usr/bin/claude'}):
                self.assertIsNone(forge_execution._relinked_claude_binary(missing))

    def test_deadline_is_consumed_before_exec(self):
        with patch.dict(os.environ, {'SUBSWITCH_CLAUDE_EXEC_DEADLINE': '1000'}, clear=False), \
             patch.object(forge_execution.os, 'execv'):
            forge_execution._exec_claude_with_relink_retry('/fixture/claude', [])
            self.assertNotIn('SUBSWITCH_CLAUDE_EXEC_DEADLINE', os.environ)

    def test_nonfinite_deadline_cannot_make_retry_unbounded(self):
        with patch.dict(os.environ, {'SUBSWITCH_CLAUDE_EXEC_DEADLINE': 'inf',
                                      'SUBSWITCH_REAL_CLAUDE_WAIT_S': '0'}, clear=False), \
             patch.object(forge_execution.os, 'execv', side_effect=FileNotFoundError), \
             patch.object(forge_execution.time, 'sleep', side_effect=AssertionError('unbounded wait')):
            with self.assertRaises(FileNotFoundError):
                forge_execution._exec_claude_with_relink_retry('/fixture/claude', [])

    def test_exec_enoent_is_retried_within_bound(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pointer = Mock()
            pointer._runtime_config.return_value = {'enforce': False, 'claude': {}, 'allocation': {}}
            pointer.select_launch_home.return_value = root / 'home'
            daemon = Mock(CONFIG_ROOT=root, LaneError=ValueError)
            binary = root / 'relinking-claude'
            binary.write_text('#!/bin/sh\nexit 0\n')
            binary.chmod(0o755)
            with patch.dict(os.environ, {'SUBSWITCH_REAL_CLAUDE_WAIT_S': '0.5',
                                          'CLAUDE_CONFIG_DIR': str(root / 'home')}, clear=False), \
                 patch.object(forge_execution.os, 'execv',
                              side_effect=[FileNotFoundError(2, 'relink'), None]) as execute:
                forge_execution.launch(daemon, pointer, str(binary), ['--version'])
            self.assertEqual(2, execute.call_count)


if __name__ == '__main__':
    unittest.main()
