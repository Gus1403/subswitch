"""A launch retires receipts of exited or recycled PIDs before adding its own.

Live on internal-workflow, 2026-10-13: shadow launches added one forgeLaunches receipt
per launch and nothing retired them outside an owner exchange. 274,498
receipts (72 MB) were parsed and rewritten under control.lock on every
launch; the lock was held ~72% of the time and `claude -p` reviews failed
with execution-control-busy.
"""
import os
import unittest

from tests.test_claude_lanes import DIGESTS
from tests.test_forge_execution import ForgeLaunchTests
import forge_execution as f


class LaunchReceiptPruneTests(ForgeLaunchTests):
    def _receipt(self, pid, birth, home):
        return dict(pid=pid, birth=birth, digest=DIGESTS[2], home=home, epoch='epoch-one')

    def _live_process(self, pid, birth):
        proc = self.proc / pid
        proc.mkdir()
        (proc / 'stat').write_text('%s (claude) ' % pid + ' '.join(['0'] * 19 + [str(birth)]))
        (proc / 'cmdline').write_bytes(b'claude\0')

    def test_shadow_launch_retires_exited_and_recycled_receipts(self):
        self.setup_lifecycle()
        self.config['allocation'] = {'enforcement': 'shadow'}
        self.config['claude']['laneMode'] = 'shadow'
        home = self.config['claude']['homes'][2]
        self._live_process('701', 555)
        self._live_process('702', 600)
        self.journal['forgeLaunches'] = {
            '700': self._receipt('700', 444, home),   # exited: no /proc entry
            '701': self._receipt('701', 555, home),   # still the same process
            '702': self._receipt('702', 599, home),   # PID recycled
        }
        self.persist()

        self.assertEqual('/fixture/claude', self.launch(home).args[0])

        receipts = f.load(self.config_root)['forgeLaunches']
        self.assertEqual({'701', str(os.getpid())}, set(receipts))
        self.assertEqual(555, receipts['701']['birth'])

    def test_unreadable_birth_keeps_the_receipt(self):
        self.setup_lifecycle()
        home = self.config['claude']['homes'][2]
        (self.proc / '703').mkdir()  # exists, but no readable stat
        self.journal['forgeLaunches'] = {'703': self._receipt('703', 777, home)}
        f.prune_exited_launch_claims(self.d, self.journal)
        self.assertIn('703', self.journal['forgeLaunches'])


def load_tests(loader, tests, pattern):
    names = [name for name in LaunchReceiptPruneTests.__dict__ if name.startswith('test_')]
    return unittest.TestSuite(LaunchReceiptPruneTests(name) for name in names)
