#!/usr/bin/env python3
"""Fold 34: collection races and wall clocks preserve control truth."""

import copy
import contextlib
import dataclasses
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import random
import subprocess
import sys
import threading
import time
from unittest.mock import patch

from tests.test_subswitchd_unit import SubswitchdTestCase


REPO_ROOT = Path(__file__).resolve().parents[1]


class ProviderSwitchBookkeepingMergeTests(SubswitchdTestCase):
    """A control switch is one ordered policy-state transaction."""

    def _state_with_switches(self, provider, at, marker=None):
        marker = str(at if marker is None else marker)
        state = self.daemon.default_state()
        state["providers"][provider].update({
            "last_switch_at": {provider: at},
            "last_ladder_rotation_at": {provider: at - 1.0},
            "ladder_active": {provider: False},
            "unknown_active_ticks": {provider: 0, "%s|%s" % (provider, provider): 0},
            "unknown_active_baselines": {
                provider: 0, "%s|%s" % (provider, provider): 0,
            },
            "unknown_active_accounts": {provider: provider},
            "last_harvest_at": {provider: at - 2.0},
            "harvested_resets": {
                provider: {"credit-%s" % marker: at - 3.0},
            },
            "auth_dead_accounts": {
                provider: {"active-%s" % marker: True},
            },
            "auth_dead_at": {
                provider: {"active-%s" % marker: at - 4.0},
            },
            "unlanded_switch_attempts": {},
        })
        return state

    def _group(self, state, provider):
        provider_state = state["providers"][provider]
        group = {
            field: provider_state[field]
            for field in self.daemon.CONTROL_OWNED_PROVIDER_SWITCH_BOOKKEEPING_FIELDS
        }
        return json.loads(json.dumps(group, sort_keys=True))

    def test_newer_disk_switch_group_wins_for_every_provider(self):
        for provider in ("claude", "codex"):
            with self.subTest(provider=provider):
                memory = self._state_with_switches(provider, 100.0)
                disk = self._state_with_switches(provider, 200.0)

                self.daemon.merge_control_owned_state(memory, disk)

                self.assertEqual(
                    self._group(disk, provider), self._group(memory, provider)
                )
                self.assertEqual(
                    set(
                        self.daemon.CONTROL_OWNED_PROVIDER_SWITCH_BOOKKEEPING_FIELDS
                    ),
                    {
                        field.name
                        for field in dataclasses.fields(self.daemon.PolicyState)
                    } - {"exhausted", "walled"},
                )

    def test_reverse_order_keeps_newer_in_memory_switch_group(self):
        memory = self._state_with_switches("codex", 200.0)
        disk = self._state_with_switches("codex", 100.0)
        expected = self._group(memory, "codex")

        self.daemon.merge_control_owned_state(memory, disk)

        self.assertEqual(expected, self._group(memory, "codex"))

    def test_equal_switch_clock_keeps_the_durable_control_group(self):
        memory = self._state_with_switches("codex", 200.0, "tick")
        disk = self._state_with_switches("codex", 200.0, "control")
        expected = self._group(disk, "codex")

        self.daemon.merge_control_owned_state(memory, disk)

        self.assertEqual(expected, self._group(memory, "codex"))

    def _collect_without_provider_io(self, provider, state, now):
        """Use the real collection entry point with an intentionally empty fleet."""

        if provider == "claude":
            self.daemon.collect_claude(
                {"homes": []}, now, self.log, state,
                telemetry=False, runtime_config={}, probe_slots=(),
            )
        else:
            self.daemon.collect_codex(
                {"homes": []}, state, now, self.log, {}, runtime_config={},
            )
        return self.daemon.ProviderSnapshot(
            provider,
            provider,
            (self.daemon.AccountSnapshot(
                provider,
                (self.daemon.Window(
                    "weekly", 10.0, self.daemon.WindowKind.WEEKLY,
                    now + 3_600.0,
                ),),
                now,
                probe_succeeded_at=now,
                probe_allowed=True,
            ),),
        )

    def _control_write_group(self, provider, group):
        handle = self.daemon.acquire_control_lock()
        try:
            command_state = self.daemon.merge_state(
                self.daemon.load_json(self.daemon.STATE_PATH, {})
            )
            command_state["providers"][provider].update(copy.deepcopy(group))
            self.daemon._write_control_state(command_state)
        finally:
            self.daemon.release_control_lock(handle)

    def _final_locked_tick_persist(self, provider, state, snapshot, now):
        handle = self.daemon.acquire_control_lock()
        try:
            persisted = self.daemon.merge_state(
                self.daemon.load_json(self.daemon.STATE_PATH, {})
            )
            self.daemon.merge_control_owned_state(state, persisted)
            current_state = self.daemon.policy_state(
                state["providers"][provider]
            )
            result = self.daemon.evaluate(
                snapshot,
                current_state,
                self.daemon.policy_config({}, {}, provider),
                now,
            )
            self.daemon.apply_result_state(state, provider, result.next_state)
            self.daemon._write_control_state(state)
        finally:
            self.daemon.release_control_lock(handle)

    def test_seeded_interleavings_reload_collect_control_and_persist_to_disk(self):
        """Drive reload, collect/control in both orders, then locked persistence."""

        rng = random.Random(45_034)
        for provider in ("claude", "codex"):
            for seed in range(320):
                with self.subTest(provider=provider, seed=seed):
                    tick_at = rng.uniform(1_000.0, 100_000.0)
                    if seed % 3 == 0:
                        control_at = tick_at - rng.uniform(0.1, 999.0)
                    elif seed % 3 == 1:
                        control_at = tick_at
                    else:
                        control_at = tick_at + rng.uniform(0.1, 999.0)
                    tick = self._state_with_switches(
                        provider, tick_at, "tick-%s" % seed
                    )
                    control = self._state_with_switches(
                        provider, control_at, "control-%s" % seed
                    )
                    tick_group = copy.deepcopy(self._group(tick, provider))
                    control_group = copy.deepcopy(self._group(control, provider))
                    self.daemon._write_control_state(tick)

                    reloaded = {}
                    self.assertFalse(self.daemon._reload_tick_state(reloaded))
                    self.assertEqual(tick_group, self._group(reloaded, provider))

                    snapshot = None
                    actions = (
                        ("collect", "control")
                        if seed % 2 == 0 else ("control", "collect")
                    )
                    for action in actions:
                        if action == "collect":
                            snapshot = self._collect_without_provider_io(
                                provider, reloaded, tick_at + 1.0
                            )
                        else:
                            self._control_write_group(provider, control_group)
                    self.assertIsNotNone(snapshot)

                    before_tick = self.daemon.merge_state(
                        self.daemon.load_json(self.daemon.STATE_PATH, {})
                    )
                    self.assertEqual(
                        control_group, self._group(before_tick, provider)
                    )
                    self._final_locked_tick_persist(
                        provider, reloaded, snapshot, tick_at + 1.0
                    )
                    saved = self.daemon.merge_state(
                        self.daemon.load_json(self.daemon.STATE_PATH, {})
                    )
                    expected = (
                        tick_group if tick_at > control_at else control_group
                    )
                    self.assertEqual(expected, self._group(saved, provider))

    def test_exhausted_and_walled_keep_their_independent_unions(self):
        memory = self._state_with_switches("claude", 100.0)
        disk = self._state_with_switches("claude", 200.0)
        memory["providers"]["claude"]["exhausted"] = {
            "memory": {"observedAt": 100.0},
        }
        disk["providers"]["claude"]["exhausted"] = {
            "disk": {"observedAt": 200.0},
        }
        memory["providers"]["claude"]["walled"] = {
            "/memory": {"observedAt": 100.0},
        }
        disk["providers"]["claude"]["walled"] = {
            "/disk": {"observedAt": 200.0},
        }

        self.daemon.merge_control_owned_state(memory, disk)

        self.assertEqual(
            {"memory", "disk"},
            set(memory["providers"]["claude"]["exhausted"]),
        )
        self.assertEqual(
            {"/memory", "/disk"},
            set(memory["providers"]["claude"]["walled"]),
        )


class ConcurrentCodexRotateCollectionTests(SubswitchdTestCase):
    def _home(self, name, account_id):
        home = (Path(self.tempdir.name) / name).resolve()
        home.mkdir(mode=0o700)
        auth = home / "auth.json"
        auth.write_text(
            json.dumps({"tokens": {
                "account_id": account_id,
                "access_token": "fixture-token",
            }}),
            encoding="utf-8",
        )
        os.chmod(auth, 0o600)
        return home

    def _write_fixture(self, homes, active):
        self.config_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        config = {
            "enforce": True,
            "notify": False,
            "dailyProof": {"enabled": False},
            "alerts": {"rawClaudeProcesses": False},
            "claude": {"enabled": False},
            "codex": {
                "enabled": True,
                "homes": [str(home) for home in homes],
                "configGuard": False,
                "planGuard": False,
                "harvest": {"enabled": False},
            },
        }
        (self.config_root / "config.json").write_text(
            json.dumps(config), encoding="utf-8"
        )
        state = self.daemon.default_state()
        observed_at = time.time()
        accounts = tuple(
            self.daemon.AccountSnapshot(
                str(home),
                (self.daemon.Window(
                    "weekly", 10.0, self.daemon.WindowKind.WEEKLY,
                    observed_at + 3600.0,
                ),),
                observed_at,
                probe_succeeded_at=observed_at,
                probe_allowed=True,
                credential_usable=True,
            )
            for home in homes
        )
        state["snapshots"]["codex"] = self.daemon.snapshot_json(
            self.daemon.ProviderSnapshot("codex", str(active), accounts)
        )
        state["providers"]["codex"]["last_switch_at"] = {"codex": 1.0}
        self.daemon.atomic_write(
            self.config_root / "state.json",
            json.dumps(state, indent=2, sort_keys=True) + "\n",
        )
        self.daemon.atomic_write(
            self.config_root / "codex-current", str(active) + "\n"
        )
        return config, state

    def test_successful_concurrent_rotates_keep_control_switch_clock_after_tick(self):
        first = self._home("codex-a", "fixture-a")
        second = self._home("codex-b", "fixture-b")
        config, daemon_state = self._write_fixture([first, second], first)
        daemon_snapshot = self.daemon._persisted_codex_snapshot(
            daemon_state, str(first)
        )
        collection_started = threading.Event()
        finish_collection = threading.Event()
        daemon_errors = []
        policy_inputs = []

        def collect_while_rotates(*_args, **_kwargs):
            collection_started.set()
            if not finish_collection.wait(timeout=5.0):
                raise RuntimeError("test did not release daemon collection")
            return daemon_snapshot

        def run_tick():
            try:
                self.daemon.tick(
                    config, daemon_state, False, self.log,
                    inventory_source=lambda: {},
                )
            except BaseException as error:  # preserve the worker traceback
                daemon_errors.append(error)

        original_evaluate = self.daemon.evaluate

        def capture_policy_input(snapshot, current_state, *args, **kwargs):
            if snapshot.provider == "codex":
                policy_inputs.append(json.loads(json.dumps(
                    dataclasses.asdict(current_state)
                )))
            return original_evaluate(snapshot, current_state, *args, **kwargs)

        environment = os.environ.copy()
        environment["SUBSWITCH_CONFIG_HOME"] = str(self.config_root)
        command = [
            sys.executable,
            str(REPO_ROOT / "bin" / "subswitchctl"),
            "codex-rotate",
            "--exhausted",
            str(first),
        ]
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(
                self.daemon, "collect_codex", side_effect=collect_while_rotates,
            ))
            for name in (
                "scan_dead_codex_auth",
                "scan_unusable_codex_fleet",
                "scan_unlanded_switches",
                "scan_walled_codex_processes",
            ):
                stack.enter_context(patch.object(self.daemon, name))
            stack.enter_context(patch.object(
                self.daemon, "scan_codex_panes", return_value=[]
            ))
            stack.enter_context(patch.object(
                self.daemon, "guard_codex_identities", return_value={}
            ))
            daemon_switch = stack.enter_context(patch.object(
                self.daemon, "execute_codex_switch"
            ))
            stack.enter_context(patch.object(
                self.daemon, "evaluate", side_effect=capture_policy_input,
            ))

            worker = threading.Thread(target=run_tick)
            worker.start()
            self.assertTrue(collection_started.wait(timeout=2.0))

            lock = self.daemon.acquire_control_lock()
            try:
                clients = [
                    subprocess.Popen(
                        command,
                        env=environment,
                        text=True,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                    )
                    for _ in range(2)
                ]
            finally:
                self.daemon.release_control_lock(lock)
            completed = [client.communicate(timeout=5.0) for client in clients]
            control_state = json.loads(
                (self.config_root / "state.json").read_text(encoding="utf-8")
            )
            control_group = {
                field: control_state["providers"]["codex"][field]
                for field in self.daemon.CONTROL_OWNED_PROVIDER_SWITCH_BOOKKEEPING_FIELDS
            }
            finish_collection.set()
            worker.join(timeout=5.0)

        self.assertFalse(worker.is_alive())
        self.assertEqual([], daemon_errors)
        self.assertEqual([0, 0], [client.returncode for client in clients])
        self.assertEqual(
            [str(second) + "\n", str(second) + "\n"],
            [stdout for stdout, _stderr in completed],
        )
        self.assertEqual(
            str(second) + "\n",
            (self.config_root / "codex-current").read_text(encoding="utf-8"),
        )
        daemon_switch.assert_not_called()
        self.assertEqual(1, len(policy_inputs))
        self.assertEqual(control_group, {
            field: policy_inputs[0][field]
            for field in self.daemon.CONTROL_OWNED_PROVIDER_SWITCH_BOOKKEEPING_FIELDS
        })
        self.assertGreater(control_group["last_switch_at"]["codex"], 1.0)
        self.assertEqual(
            [str(first), str(second)],
            control_group["unlanded_switch_attempts"]["codex"][:2],
        )
        saved = json.loads(
            (self.config_root / "state.json").read_text(encoding="utf-8")
        )
        self.assertEqual(
            control_group["last_switch_at"],
            saved["providers"]["codex"]["last_switch_at"],
        )
        self.assertEqual(
            {"codex": str(second)},
            saved["providers"]["codex"]["unknown_active_accounts"],
        )
        self.assertIn(str(first), saved["providers"]["codex"]["exhausted"])


class ClaudeWallResetParsingTests(SubswitchdTestCase):
    @staticmethod
    def _capture(clock, zone="Europe/Berlin"):
        return (
            "You've hit your session limit · resets %s (%s)\n"
            "/usage-credits to finish what you're working on.\n"
            "❯\n"
        ) % (clock, zone)

    def test_clock_forms_accept_24_hour_and_noon_midnight(self):
        now = datetime(2026, 9, 3, 12, 20, tzinfo=timezone.utc).timestamp()
        cases = (
            ("0:05", datetime(2026, 9, 3, 22, 5, tzinfo=timezone.utc)),
            ("07:05", datetime(2026, 9, 4, 5, 5, tzinfo=timezone.utc)),
            ("16:30", datetime(2026, 9, 3, 14, 30, tzinfo=timezone.utc)),
            ("4:30 PM", datetime(2026, 9, 3, 14, 30, tzinfo=timezone.utc)),
            ("12:00am", datetime(2026, 9, 3, 22, 0, tzinfo=timezone.utc)),
            ("12:30PM", datetime(2026, 9, 4, 10, 30, tzinfo=timezone.utc)),
        )
        for clock, expected in cases:
            with self.subTest(clock=clock):
                self.assertEqual(
                    expected.timestamp(),
                    self.daemon.claude_limit_reset_at(self._capture(clock), now),
                )

    def test_fall_back_selects_the_first_fold_strictly_after_now(self):
        now = datetime(2026, 10, 25, 0, 45, tzinfo=timezone.utc).timestamp()
        expected = datetime(2026, 10, 25, 1, 30, tzinfo=timezone.utc).timestamp()
        self.assertEqual(
            expected,
            self.daemon.claude_limit_reset_at(self._capture("2:30am"), now),
        )

    def test_spring_forward_snaps_nonexistent_clock_to_first_valid_minute(self):
        now = datetime(2026, 3, 28, 12, 0, tzinfo=timezone.utc).timestamp()
        expected = datetime(2026, 3, 29, 1, 0, tzinfo=timezone.utc).timestamp()
        self.assertEqual(
            expected,
            self.daemon.claude_limit_reset_at(self._capture("2:30am"), now),
        )

    def test_unknown_zone_counts_and_latches_without_invented_reset(self):
        state = self.daemon.default_state()
        capture = self._capture("16:30", "Mars/Olympus")
        listing = (
            "%9\t77\tclaude\t100\tforge\tshell-152002\t/work\t@1\t"
            "forge-shell forge\n"
        )

        def command(arguments, **_kwargs):
            if arguments[1] == "list-panes":
                return 0, listing, ""
            if arguments[1] == "capture-pane":
                return 0, capture, ""
            return 0, "", ""

        info = {
            "home": "/claude/active",
            "pids": ["77"],
            "claudePid": "77",
            "directChildPids": [],
            "sessionId": "",
            "sessionIdSource": "",
        }
        with patch.object(
            self.daemon, "run_command", side_effect=command
        ), patch.object(
            self.daemon, "_pane_claude_info", return_value=info
        ), patch.object(
            self.daemon, "claude_live_uuid", return_value=("", None)
        ):
            hits = self.daemon.scan_claude_panes(state, 1_000.0, self.log)

        self.assertEqual(1, len(hits))
        self.assertIsNone(hits[0]["resetsAt"])
        self.assertEqual(1, state["operationalCounters"]["claude_wall_hits"])
        snapshot = self.daemon.ProviderSnapshot(
            "claude", "1", (self.daemon.AccountSnapshot("1"),)
        )
        self.daemon.apply_claude_wall_hits(
            snapshot, hits, {"homes": ["/claude/active"]}, state
        )
        self.assertIsNone(
            state["providers"]["claude"]["walled"]["/claude/active"][
                "resetAt"
            ]
        )


class FableReserveDeliveryGuardTests(SubswitchdTestCase):
    NOW = 1_788_438_000.0

    def _account(self, ident, fable):
        return self.daemon.AccountSnapshot(
            ident,
            (
                self.daemon.Window(
                    "fiveHour", 10.0, self.daemon.WindowKind.FIVE_HOUR,
                    self.NOW + 3_600.0,
                ),
                self.daemon.Window(
                    "sevenDay", 10.0, self.daemon.WindowKind.WEEKLY,
                    self.NOW + 7 * 86_400.0,
                ),
                self.daemon.Window(
                    "scoped:Fable", fable, self.daemon.WindowKind.WEEKLY,
                    self.NOW + 7 * 86_400.0,
                ),
            ),
            self.NOW,
            credential_usable=True,
        )

    def test_once_and_dry_run_never_deliver_fable_reserve_open_or_resolve(self):
        config = {
            "enforce": False,
            "notify": True,
            "dailyProof": {"enabled": False},
            "alerts": {"rawClaudeProcesses": False},
            "claude": {
                "enabled": True,
                # This fixture isolates reserve delivery from threshold alerts.
                # Its 91% accounts used the previous 95% threshold contract.
                "thresholds": {"fiveHour": 95, "weekly": 95},
                "homes": [],
                "identityGuard": False,
                "directFallback": False,
                "invisibleAccountNotify": False,
                "unusableFleetNotify": False,
            },
            "codex": {"enabled": False},
        }
        spent = self.daemon.ProviderSnapshot(
            "claude", "1", (
                self._account("1", 91.0), self._account("2", 91.0),
            )
        )
        recovered = self.daemon.ProviderSnapshot(
            "claude", "1", (
                self._account("1", 60.0), self._account("2", 60.0),
            )
        )
        snapshots = [spent, recovered, spent, recovered]
        clock = self.daemon.Clock(
            now_wall=lambda: self.NOW,
            now_mono=lambda: 1_000.0,
            boot_id="test-boot",
        )
        self.daemon.STOP_REQUESTED = False
        self.addCleanup(setattr, self.daemon, "STOP_REQUESTED", False)
        with patch.object(
            self.daemon, "ensure_config", return_value=config
        ), patch.object(
            self.daemon, "collect_claude", side_effect=snapshots
        ), patch.object(
            self.daemon, "scan_claude_panes", return_value=[]
        ), patch.object(
            self.daemon.signal, "signal"
        ), patch.object(
            self.daemon,
            "notify",
            side_effect=AssertionError("reserve delivery escaped CLI guard"),
        ) as notify, contextlib.redirect_stdout(io.StringIO()):
            for arguments in (("--once",), ("--once", "--dry-run")):
                with self.subTest(arguments=arguments):
                    self.assertEqual(
                        0, self.daemon.main(list(arguments), clock=clock)
                    )
                    self.assertEqual(
                        0, self.daemon.main(list(arguments), clock=clock)
                    )

        incident = self.daemon.incident_id(
            "claude", "fleet", "fable-reserve"
        )
        persisted = self.daemon.merge_state(
            self.daemon.load_json(self.daemon.STATE_PATH, {})
        )
        self.assertEqual("resolved", persisted["incidents"][incident]["status"])
        notify.assert_not_called()


if __name__ == "__main__":
    import unittest

    unittest.main()
