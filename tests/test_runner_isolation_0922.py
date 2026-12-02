"""Acceptance coverage for the guarded unittest runner's config isolation."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


REPO_ROOT = Path(__file__).resolve().parents[1]
RUNNER_PATH = REPO_ROOT / "tests" / "run_guarded_unittest.py"
DAEMON_DIR = REPO_ROOT / "daemon"
SENTINEL_ROOT_ENV = "SUBSWITCH_RUNNER_ISOLATION_SENTINEL_ROOT"
_PROBE_ROOTS = []


class GuardedRunnerIsolationTests(unittest.TestCase):
    """The probe method is explicit-only and is not discovered by this suite."""

    def probe_unmocked_daemon_paths_are_runner_private(self):
        if str(DAEMON_DIR) not in sys.path:
            sys.path.insert(0, str(DAEMON_DIR))
        from daemon import subswitchd as daemon

        sentinel_root = Path(os.environ[SENTINEL_ROOT_ENV])
        self.assertNotEqual(daemon.CONFIG_ROOT, sentinel_root)
        self.assertEqual(daemon.STATE_PATH, daemon.CONFIG_ROOT / "state.json")
        self.assertTrue(daemon.CONFIG_ROOT.name.startswith("subswitch-guarded-unittest-"))

        daemon.atomic_write(daemon.CONFIG_ROOT / "probe-config.json", "private\n")
        daemon.atomic_write(daemon.STATE_PATH, json.dumps({"runnerPrivate": True}) + "\n")
        self.assertTrue((daemon.CONFIG_ROOT / "probe-config.json").is_file())
        self.assertTrue(daemon.STATE_PATH.is_file())
        _PROBE_ROOTS.append(daemon.CONFIG_ROOT)

    def test_runner_keeps_unmocked_daemon_state_outside_supplied_sentinel(self):
        with tempfile.TemporaryDirectory(prefix="subswitch-runner-sentinel-") as temporary:
            sentinel_root = Path(temporary) / "external-sentinel"
            sentinel_root.mkdir()
            sentinel_state = sentinel_root / "state.json"
            sentinel = "{\"externalSentinel\": true}\n"
            sentinel_state.write_text(sentinel, encoding="utf-8")
            environment = dict(
                os.environ,
                SUBSWITCH_CONFIG_HOME=str(sentinel_root),
                **{SENTINEL_ROOT_ENV: str(sentinel_root)},
            )

            result = subprocess.run(
                [
                    sys.executable,
                    str(RUNNER_PATH),
                    "tests.test_runner_isolation_0922.GuardedRunnerIsolationTests.probe_unmocked_daemon_paths_are_runner_private",
                ],
                cwd=REPO_ROOT,
                env=environment,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                check=False,
            )

            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertEqual(sentinel_state.read_text(encoding="utf-8"), sentinel)
            self.assertEqual(sorted(path.name for path in sentinel_root.iterdir()), ["state.json"])

    def test_main_restores_environment_and_cleans_root_in_fresh_process(self):
        # The daemon caches CONFIG_ROOT at import. Verify the runner lifecycle
        # in a fresh child, not by importing it into the enclosing test process.
        with tempfile.TemporaryDirectory(prefix="subswitch-runner-caller-") as temporary:
            environment = dict(os.environ, SUBSWITCH_CONFIG_HOME=temporary,
                               **{SENTINEL_ROOT_ENV: temporary})
            code = """
import os
from tests import run_guarded_unittest as runner
from tests import test_runner_isolation_0922 as probe
caller = os.environ['SUBSWITCH_CONFIG_HOME']
result = runner.main([
    'tests.test_runner_isolation_0922.GuardedRunnerIsolationTests.probe_unmocked_daemon_paths_are_runner_private'
])
assert result == 0
assert os.environ['SUBSWITCH_CONFIG_HOME'] == caller
assert len(probe._PROBE_ROOTS) == 1
assert not probe._PROBE_ROOTS[0].exists()
"""
            result = subprocess.run(
                [sys.executable, '-c', code], cwd=REPO_ROOT, env=environment,
                text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout)


if __name__ == "__main__":
    unittest.main()
