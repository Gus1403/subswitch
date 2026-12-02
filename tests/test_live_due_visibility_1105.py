"""Replay the sanitized 10:38 live state through daemon ticks."""

import hashlib
import json
import os
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from tests.test_subswitchd_unit import FakeSchedulerClock, Response, SubswitchdTestCase
from tests.test_subswitchd_unit import DAEMON_DIR


STATE_FIXTURE = Path(__file__).parent / "fixtures" / "claude-live-state-shape-1105.json"
USAGE_FIXTURE = Path(__file__).parent / "fixtures" / "claude-usage-synthetic-weekly-20261105.json"


class LiveDueVisibilityTests(SubswitchdTestCase):
    def setUp(self):
        super().setUp()
        live = json.loads(STATE_FIXTURE.read_text())
        # Keep credential-derived digests out of the fixture. Rebuild only
        # synthetic hashes for the temporary credentials used by this replay.
        for slot in range(3, 7):
            digest = hashlib.sha256(("fixture-token-%d" % slot).encode()).hexdigest()
            for key in ("claudeLaneVerifiedProfiles", "claudeVerifiedProfiles"):
                live[key][str(slot)]["accessTokenDigest"] = digest
            live["claudeTelemetry"]["payload"]["accounts"][slot - 1]["accessTokenDigest"] = digest
        self.start = live["updatedAt"]
        self.state = self.d.merge_state(live)
        self.homes = []
        for slot in range(1, 7):
            home = Path(self.tempdir.name) / ("claude-%d" % slot)
            home.mkdir()
            credential = home / ".credentials.json"
            credential.write_text(json.dumps({"claudeAiOauth": {
                "accessToken": "fixture-token-%d" % slot,
            }}) if slot >= 3 else "{}")
            credential.chmod(0o600)
            self.homes.append(str(home))
        self.config = {
            "host": {"role": "server"}, "enforce": False, "notify": False,
            "probing": {"directMinIntervalSeconds": 900},
            "claude": {"enabled": True, "homes": self.homes, "lanes": [],
                       "planGuard": False, "identityGuard": False,
                       "directFallback": True},
            "codex": {"enabled": False, "homes": []},
            "watcher": {"coordLog": str(self.config_root / "coord.log"),
                        "resumeMode": "shadow", "nudgeMode": "shadow"},
            "dailyProof": {"enabled": False},
        }
        self.config_root.mkdir(exist_ok=True)
        self.d.STATE_PATH.write_text(json.dumps(self.state))
        self.roster = live["claudeTelemetry"]["payload"]
        self.usage = json.loads(USAGE_FIXTURE.read_text())["responses"][".claude"]

    def _token_email(self, token, now, state, slot, config=None, *args, **kwargs):
        self.d._record_claude_lane_verified_profile(
            state, config or {}, str(slot), token,
            {"account": {"email": "slot%s@example.test" % slot,
                         "organizationUuid": "org-%s" % slot}}, now,
        )
        return "slot%s@example.test" % slot

    def _tick(self, now):
        with ExitStack() as stack:
            stack.enter_context(patch.object(self.d, "run_command", return_value=(0, "", "")))
            stack.enter_context(patch.object(
                self.d, "_run_claude_roster", return_value=(0, json.dumps(self.roster), "")))
            stack.enter_context(patch.object(
                self.d.urllib.request, "urlopen", return_value=Response(self.usage)))
            stack.enter_context(patch.object(
                self.d, "_claude_token_email", side_effect=self._token_email))
            for name in (
                "reconcile_claude_lane_registry",
                "_wall_ledger_reconcile", "_audit_unmanaged_claude_sessions",
                "scan_invisible_claude_accounts", "scan_unusable_claude_fleet",
                "scan_unlanded_switches", "evaluate_wall_incidents",
                "evaluate_stuck_panes", "maybe_send_daily_proof",
                "request_claude_expiry_refreshes", "refresh_forge_registry",
                "execute_pending_claude_keepalive_refreshes",
                "execute_inactive_claude_store_keepalives",
                "reconcile_claude_replacement_reservations",
            ):
                stack.enter_context(patch.object(self.d, name, return_value=None))
            stack.enter_context(patch.object(self.d, "scan_claude_panes", return_value=[]))
            stack.enter_context(patch.object(self.d, "scan_codex_panes", return_value=[]))
            self.d._reload_tick_state(self.state)
            self.d.tick(
                self.config, self.state, True, self.log,
                clock=FakeSchedulerClock(now, now), inventory_source=lambda: {},
                notifications_enabled=False, bootstrap_probes=False,
            )

    def _start_daemon(self, *, hold):
        driver = """
import os, sys, time
from pathlib import Path
sys.path.insert(0, os.environ['SUBSWITCH_DAEMON_DIR'])
import subswitchd as d
d.next_poll_delay = lambda *_args: 0.0
def tick(*_args, **_kwargs):
    Path(os.environ['SUBSWITCH_TICK_MARKER']).write_text(str(os.getpid()))
    if os.environ['SUBSWITCH_HOLD_TICK'] == '1':
        deadline = time.monotonic() + 10
        while not Path(os.environ['SUBSWITCH_RELEASE_MARKER']).exists():
            if time.monotonic() >= deadline:
                raise RuntimeError('test did not release daemon')
            time.sleep(.01)
    d.STOP_REQUESTED = True
    return {'at': 'test', 'enforce': False, 'decisions': []}
d.tick = tick
raise SystemExit(d.main([], inventory_source=lambda: {}))
"""
        environment = dict(os.environ,
                           SUBSWITCH_DAEMON_DIR=str(DAEMON_DIR),
                           SUBSWITCH_HOLD_TICK='1' if hold else '0',
                           SUBSWITCH_TICK_MARKER=str(self.config_root / ('held' if hold else 'contender')),
                           SUBSWITCH_RELEASE_MARKER=str(self.config_root / 'release'))
        return subprocess.Popen([sys.executable, '-c', driver], env=environment,
                                text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def _wait_for_holder(self, process):
        marker = self.config_root / 'held'
        deadline = time.monotonic() + 10
        while not marker.exists():
            if process.poll() is not None:
                self.fail('holder exited: %r' % (process.communicate(),))
            if time.monotonic() >= deadline:
                self.fail('holder did not reach tick')
            time.sleep(.01)

    def _release_holder(self, process):
        (self.config_root / 'release').touch()
        try:
            stdout, stderr = process.communicate(timeout=10)
            self.assertEqual(0, process.returncode, stderr or stdout)
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=5)

    def test_live_slot_four_is_read_at_its_due_tick(self):
        self._tick(self.start)
        self.assertGreaterEqual(
            self.state["probeLedger"]["claude"]["4"]["observed_at"],
            self.start,
        )
        self.assertGreaterEqual(
            self.state["probeLedger"]["claude"]["4"]["last_direct_probe_at"],
            self.start,
        )

    def test_identity_call_does_not_move_usage_deadline(self):
        slot = self.state["probeLedger"]["claude"]["4"]
        before = (slot["direct_until_wall"], slot["last_direct_probe_at"])
        result = self.d.provider_call(
            self.state, self.d._provider_key("claude", "4"), "identity",
            self.start, self.config, self.log, lambda: "ok", force=True,
            clock=FakeSchedulerClock(self.start, self.start),
        )
        slot = self.state["probeLedger"]["claude"]["4"]
        self.assertTrue(result.attempted)
        self.assertEqual(before, (slot["direct_until_wall"], slot["last_direct_probe_at"]))

    def test_usage_sets_deadline_after_identity_in_same_episode(self):
        key = self.d._provider_key("claude", "4")
        now = self.start + 60
        clock = FakeSchedulerClock(now, now)
        before = self.state["probeLedger"]["claude"]["4"]["last_direct_probe_at"]
        self.d.provider_call(
            self.state, key, "identity", now, self.config, self.log,
            lambda: "ok", force=True, episode_id="replay-tick", clock=clock,
        )
        self.assertEqual(
            before,
            self.state["probeLedger"]["claude"]["4"]["last_direct_probe_at"],
        )
        result = self.d.provider_call(
            self.state, key, "direct", now, self.config, self.log,
            lambda: "ok", episode_id="replay-tick", clock=clock,
        )
        self.assertTrue(result.attempted)
        self.assertEqual(
            now,
            self.state["probeLedger"]["claude"]["4"]["last_direct_probe_at"],
        )

    def test_second_daemon_exits_without_writing_state_and_lock_releases(self):
        (self.config_root / 'config.json').write_text(json.dumps({
            'host': {'role': 'server'}, 'enforce': False, 'notify': False,
            'dailyProof': {'enabled': False},
            'claude': {'enabled': False}, 'codex': {'enabled': False},
        }))
        holder = self._start_daemon(hold=True)
        try:
            self._wait_for_holder(holder)
            before = self.d.STATE_PATH.read_bytes()
            contender = self._start_daemon(hold=False)
            stdout, stderr = contender.communicate(timeout=10)
            self.assertNotEqual(0, contender.returncode, stdout or stderr)
            self.assertFalse((self.config_root / 'contender').exists())
            self.assertEqual(before, self.d.STATE_PATH.read_bytes())
            log_lines = (self.config_root / 'logs' / 'subswitchd.log').read_text().splitlines()
            rejected = [line for line in log_lines if 'already running' in line]
            self.assertEqual(1, len(rejected), log_lines)
            self.assertIn('ERROR', rejected[0])
            self.assertIn(str(holder.pid), rejected[0])
        finally:
            self._release_holder(holder)

        (self.config_root / 'held').unlink()
        (self.config_root / 'release').unlink()
        replacement = self._start_daemon(hold=True)
        try:
            self._wait_for_holder(replacement)
            self.assertEqual(str(replacement.pid),
                             (self.config_root / 'daemon.lock').read_text().strip())
        finally:
            self._release_holder(replacement)

    def test_once_runs_while_daemon_holds_instance_lock(self):
        (self.config_root / 'config.json').write_text(json.dumps({
            'host': {'role': 'server'}, 'enforce': False, 'notify': False,
            'dailyProof': {'enabled': False},
            'claude': {'enabled': False}, 'codex': {'enabled': False},
        }))
        holder = self._start_daemon(hold=True)
        try:
            self._wait_for_holder(holder)
            environment = dict(os.environ, SUBSWITCH_CONFIG_HOME=str(self.config_root),
                               SUBSWITCH_TEST_SUITE='1')
            once = subprocess.run(
                [sys.executable, str(DAEMON_DIR / 'subswitchd.py'), '--once', '--dry-run'],
                env=environment, text=True, capture_output=True, timeout=10,
            )
            self.assertEqual(0, once.returncode, once.stderr)
            self.assertIn('"decisions"', once.stdout)
            self.assertIsNone(holder.poll())
        finally:
            self._release_holder(holder)

    def test_due_slot_and_visibility_survive_two_hours_with_one_writer(self):
        clock = FakeSchedulerClock(self.start, self.start)
        self.d._set_deadline(self.state["probeLedger"]["claude"]["4"],
                             "backoff", 90, self.d._clock_reading(clock))
        self.d.STATE_PATH.write_text(json.dumps(self.state))
        reads = []
        initial_observations = {
            slot: self.state["probeLedger"]["claude"][slot].get("observed_at")
            for slot in ("3", "4", "5", "6")
        }
        latest_observations = {}
        for offset in (0, 60, 120, *range(900, 7201, 900)):
            now = self.start + offset
            self._tick(now)
            observed = self.state["probeLedger"]["claude"]["4"].get("observed_at")
            if observed and observed > self.start:
                reads.append(observed)
            latest_observations = {
                slot: self.state["probeLedger"]["claude"][slot].get("observed_at")
                for slot in initial_observations
            }
            self.assertEqual(
                self.state["usageVisibility"],
                json.loads(self.d.STATE_PATH.read_text())["usageVisibility"],
            )
        coord_path = self.config_root / "coord.log"
        coord = coord_path.read_text() if coord_path.exists() else ""
        for home in self.homes[:2]:
            self.assertEqual(1, coord.count("usage stale provider=claude home=%s " % home), coord)
        self.assertEqual(1, coord.count("usage stale provider=claude home=%s " % self.homes[3]), coord)
        self.assertTrue(reads, "slot 4 stayed unread after its backoff ended")
        self.assertLessEqual(reads[0] - self.start, 900)
        for slot, initial in initial_observations.items():
            self.assertGreater(latest_observations[slot], initial, slot)
        self.assertFalse((self.config_root / "usage-visibility.json").exists())
