"""Process census completeness must not fail on processes that already exited.

Live incident 2026-09-27: the heartbeat unit's census came back incomplete about
one run in three because a short-lived shell exited between the /proc listing and
the environ read. An incomplete census keeps every idle-home issue red.
"""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "daemon"))

import health  # noqa: E402
import subswitchd  # noqa: E402


def _process(root: Path, pid: int, *, comm: str, state: str | None,
             environ_readable: bool = False) -> None:
    entry = root / str(pid)
    entry.mkdir()
    (entry / "status").write_text("PPid:\t1\nUid:\t1000\t1000\t1000\t1000\n")
    (entry / "cmdline").write_bytes(comm.encode() + b"\0")
    (entry / "comm").write_text(comm + "\n")
    if environ_readable:
        (entry / "environ").write_bytes(b"HOME=/tmp\0")
    else:
        (entry / "environ").mkdir()  # reading a directory raises OSError
    if state is not None:
        (entry / "stat").write_text("%d (%s) %s 1 1 1 0 -1\n" % (pid, comm, state))


class InventoryCompletenessTests(unittest.TestCase):
    def run_inventory(self, root: Path) -> bool:
        complete = [True]
        subswitchd._linux_claude_inventory(root, root / "bin", 1, 1000, complete)
        return complete[0]

    def test_live_unreadable_shell_keeps_census_incomplete(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _process(root, 4242, comm="bash", state="S")
            self.assertFalse(self.run_inventory(root))

    def test_live_unreadable_codex_keeps_census_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _process(root, 4246, comm="codex", state="S")
            self.assertFalse(self.run_inventory(root))

    def test_zombie_shell_with_unreadable_environ_is_not_a_holder(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _process(root, 4243, comm="bash", state="Z")
            self.assertTrue(self.run_inventory(root))

    def test_dead_process_state_is_not_a_holder(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _process(root, 4244, comm="python3", state="X")
            self.assertTrue(self.run_inventory(root))

    def test_unreadable_status_of_existing_process_stays_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _process(root, 4245, comm="node", state=None)
            self.assertFalse(self.run_inventory(root))


class LivenessRetryTests(unittest.TestCase):
    def test_transient_incomplete_census_is_retried(self):
        calls = []

        def inventory(completeness=None):
            calls.append(1)
            if completeness is not None and len(calls) == 1:
                completeness[0] = False
            return {}

        with mock.patch.object(subswitchd, "_system_claude_inventory_source", inventory), \
                mock.patch.object(subswitchd, "tmux_argv_scan_claude_panes", return_value=["true"]), \
                mock.patch.object(health.time, "sleep", lambda _seconds: None):
            live = health.collect_liveness({}, [])
        self.assertIsNotNone(live.config_homes)
        self.assertEqual(len(calls), 2)

    def test_persistently_incomplete_census_stays_unknown(self):
        def inventory(completeness=None):
            if completeness is not None:
                completeness[0] = False
            return {}

        with mock.patch.object(subswitchd, "_system_claude_inventory_source", inventory), \
                mock.patch.object(subswitchd, "tmux_argv_scan_claude_panes", return_value=["true"]), \
                mock.patch.object(health.time, "sleep", lambda _seconds: None):
            live = health.collect_liveness({}, [])
        self.assertIsNone(live.config_homes)


if __name__ == "__main__":
    unittest.main()
