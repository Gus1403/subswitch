#!/usr/bin/env python3
"""Daemon integration regressions for the two-lane state machine.

These tests deliberately use temporary homes and provider/control stubs.  They
exercise daemon call paths rather than duplicating the lane-engine tests.
"""

import contextlib
import hashlib
import io
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch


ROOT = Path(__file__).resolve().parents[1]
DAEMON = ROOT / "daemon"
if str(DAEMON) not in sys.path:
    sys.path.insert(0, str(DAEMON))

import subswitchd  # noqa: E402
from claude_lanes import InvalidCredential  # noqa: E402
from policy import (  # noqa: E402
    AccountSnapshot, ProviderSnapshot, SwitchDecision, Window, WindowKind,
)


def _home(root, name, token):
    home = root / name
    home.mkdir(mode=0o700)
    credential = home / ".credentials.json"
    credential.write_text(json.dumps({"claudeAiOauth": {
        "accessToken": token, "refreshToken": token + "-refresh",
    }}), encoding="utf-8")
    os.chmod(credential, 0o600)
    return home


class _Clock:
    boot_id = "fold2-boot"
    process_clock_id = "fold2-process"

    def __init__(self, wall=1000.0, mono=500.0):
        self.wall = wall
        self.mono = mono

    def now_wall(self):
        return self.wall

    def now_mono(self):
        return self.mono


class DaemonLaneFold2Tests(unittest.TestCase):
    def setUp(self):
        # Each fixture reuses synthetic token strings for different accounts.
        subswitchd._CLAUDE_PROFILE_CACHE.clear()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config_root = self.root / "config"
        self.config_root.mkdir(mode=0o700)
        (self.config_root / "allocation-authority.json").write_text(json.dumps(
            dict(version=1, epoch="fixture-local", sequence=0, intents={})))
        self.path_patch = patch.multiple(
            subswitchd,
            CONFIG_ROOT=self.config_root,
            STATE_PATH=self.config_root / "state.json",
            CONTROL_LOCK_PATH=self.config_root / "control.lock",
            DAEMON_LOCK_PATH=self.config_root / "daemon.lock",
            LOG_PATH=self.config_root / "logs" / "subswitchd.log",
        )
        self.path_patch.start()
        self.addCleanup(self.path_patch.stop)
        self.a = _home(self.root, ".claude-4", "a-token")
        self.b = _home(self.root, ".claude-5", "b-token")
        self.config = {"claude": {
            "homes": [str(self.a), str(self.b)],
            "lanes": [str(self.a), str(self.b)], "laneMode": "enforce",
        }}

    def test_corrupt_drained_cache_does_not_crash_reconciliation(self):
        state = subswitchd.default_state()
        state['claudeLaneDrainedHomes'] = ['invalid-cache']
        subswitchd.reconcile_claude_lane_registry(self.config['claude'], state, 1000.0)
        self.assertIsInstance(state['claudeLaneDrainedHomes'], dict)

    def test_feature_off_default_state_has_no_lane_schema(self):
        state = subswitchd.default_state()
        self.assertFalse(any(name.startswith("lane_") for name in state["operationalCounters"]))
        for name in (
            "claudeLaneBindings", "claudeLaneAccounts", "claudeStoreKeepalives",
            "claudeLaneAuthDead", "claudeLaneCounterOperations",
        ):
            self.assertNotIn(name, state)

    def test_lane_mode_is_ignored_when_lanes_are_off(self):
        config_path = self.config_root / "config.json"
        config_path.write_text(json.dumps({"claude": {"lanes": [], "laneMode": "bogus"}}))
        with patch.object(subswitchd, "CONFIG_PATH", config_path):
            configured = subswitchd.ensure_config()
        self.assertEqual("bogus", configured["claude"]["laneMode"])

    def test_lanes_empty_locked_tick_matches_linux_port_trace(self):
        snapshot = ProviderSnapshot("claude", "1", (
            AccountSnapshot("1", tuple(), observed_at=1000.0),
        ))
        result = subswitchd.PolicyResult(tuple(), subswitchd.PolicyState(), tuple())

        def run_variant(raw_lanes):
            root = self.root / ("trace-%s" % ("empty" if raw_lanes == [] else "absent"))
            root.mkdir(mode=0o700)
            state_path = root / "state.json"
            pointer = root / "claude-current"
            pointer.write_text(str(self.a) + "\n")
            state = subswitchd.default_state()
            state_path.write_text(json.dumps(state))
            claude = {"enabled": True, "homes": [str(self.a)], "laneMode": "bogus"}
            if raw_lanes is not None:
                claude["lanes"] = raw_lanes
            config = {"enforce": True, "notify": False, "claude": claude,
                      "codex": {"enabled": False}}
            with contextlib.ExitStack() as stack:
                stack.enter_context(patch.object(subswitchd, "CONFIG_ROOT", root))
                stack.enter_context(patch.object(subswitchd, "STATE_PATH", state_path))
                stack.enter_context(patch.object(subswitchd, "CONTROL_LOCK_PATH", root / "control.lock"))
                stack.enter_context(patch.object(subswitchd, "evaluate", return_value=result))
                stack.enter_context(patch.object(
                    subswitchd, "LaneManager",
                    side_effect=AssertionError("lane manager reachable with lanes empty"),
                ))
                for name in (
                    "drop_ineligible_pending_switches", "evaluate_fable_reserve_incident",
                    "sync_auth_dead_incidents", "reconcile_plan_incidents",
                    "reconcile_identity_collision_incidents", "scan_invisible_claude_accounts",
                    "scan_unusable_claude_fleet", "scan_unlanded_switches",
                    "evaluate_wall_incidents", "evaluate_stuck_panes", "maybe_send_daily_proof",
                ):
                    stack.enter_context(patch.object(subswitchd, name, return_value=None))
                stack.enter_context(patch.object(
                    subswitchd, "request_claude_expiry_refreshes", return_value=set(),
                ))
                summary = subswitchd._tick_under_control_lock(
                    config, state, 1000.0, True, {"claude": snapshot},
                    [], [], [], [], {}, {}, _Clock(), False, _Log(), lambda: {}, False,
                )
            files = {
                path.name: path.read_bytes() for path in root.iterdir() if path.is_file()
            }
            return state, summary, files

        absent = run_variant(None)
        empty = run_variant([])
        self.assertEqual(absent, empty)
        self.assertFalse(any(key.startswith("claudeLane") for key in empty[0]))


    def test_darwin_refuses_nonempty_lanes(self):
        config_path = self.config_root / "config.json"
        config_path.write_text(json.dumps(self.config))
        with patch.object(subswitchd, "CONFIG_PATH", config_path), patch.object(
            subswitchd.sys, "platform", "darwin"
        ):
            with self.assertRaises(RuntimeError):
                subswitchd.ensure_config()

    def test_cached_roster_labels_never_bootstrap_a_lane_binding(self):
        state = subswitchd.default_state()
        payload = {"accounts": [{
            "number": 1, "email": "wrong@example.test",
            "organizationUuid": "wrong-org",
        }]}
        subswitchd._sync_claude_lane_bindings(self.config["claude"], state, payload, 1000.0)
        self.assertNotIn(str(self.a.resolve()), state.get("claudeLaneBindings", {}))

    def test_verified_profile_bootstraps_binding_not_crossed_roster_label(self):
        state = subswitchd.default_state()
        state["claudeLaneVerifiedProfiles"] = {"1": {
            "email": "live@example.test", "organizationUuid": "live-org", "at": 999.0,
            "accessTokenDigest": hashlib.sha256(b"a-token").hexdigest(),
        }}
        payload = {"accounts": [{
            "number": 1, "email": "wrong@example.test",
            "organizationUuid": "wrong-org",
        }]}
        subswitchd._sync_claude_lane_bindings(self.config["claude"], state, payload, 1000.0)
        binding = state["claudeLaneBindings"][str(self.a.resolve())]
        self.assertEqual("live@example.test", binding["email"])
        self.assertEqual("live-org", binding["organizationUuid"])
        self.assertEqual("live@example.test", payload["accounts"][0]["email"])

    def test_real_tick_binds_snapshot_shaped_unbound_lane_from_credential_profile(self):
        """A known, healthy lane B binds even when its profile-proof cache missed it."""

        b_credential = self.b / ".credentials.json"
        b_payload = json.loads(b_credential.read_text(encoding="utf-8"))
        b_payload.update({
            "email": "b@example.test", "organizationUuid": "org-b",
        })
        b_credential.write_text(json.dumps(b_payload), encoding="utf-8")
        os.chmod(b_credential, 0o600)
        state = subswitchd.default_state()
        subswitchd._ensure_claude_lane_state(state)
        digest_a = subswitchd.account_digest("org-a", "a@example.test")
        state["claudeLaneBindings"] = {str(self.a): {
            "digest": digest_a, "email": "a@example.test",
            "organizationUuid": "org-a", "at": 999.0,
        }}
        state["claudeLaneAccounts"] = {digest_a: {
            "digest": digest_a, "email": "a@example.test",
            "organizationUuid": "org-a", "location": "lane",
            "home": str(self.a), "slot": "1", "updatedAt": 999.0,
        }}
        state["claudeLaneVerifiedProfiles"] = {"1": {
            "email": "a@example.test", "organizationUuid": "org-a",
            "accessTokenDigest": hashlib.sha256(b"a-token").hexdigest(), "at": 999.0,
        }}
        state["claudeIdentities"] = {
            "1": {"email": "a@example.test", "org": "org-a"},
            "2": {"email": "b@example.test", "org": "org-b"},
        }
        state["probeLedger"]["claude"]["2"] = {
            "cache_identity": subswitchd._identity_digest("org-b|b@example.test"),
            "call_outcomes": {
                "identity": {"reason": "success"},
                "plan": {"reason": "success"},
                "direct": {"reason": "success"},
            },
        }
        state_path = self.config_root / "state.json"
        log_path = self.config_root / "logs" / "subswitchd.log"
        log_path.parent.mkdir(mode=0o700)
        state_path.write_text(json.dumps(state), encoding="utf-8")
        payload = {"accounts": [{"number": 1}, {"number": 2}]}
        snapshot = ProviderSnapshot("claude", "1", (
            AccountSnapshot("1", tuple(), observed_at=1000.0),
            AccountSnapshot("2", tuple(), observed_at=1000.0),
        ))

        def collect(*_args, **_kwargs):
            subswitchd._sync_claude_lane_bindings(
                self.config["claude"], state, payload, 1000.0, _Log(),
            )
            return snapshot

        config = {"enforce": False, "notify": False, "claude": {
            **self.config["claude"], "enabled": True, "directFallback": False,
            "identityGuard": False, "planGuard": False,
        }, "codex": {"enabled": False}}
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(subswitchd, "scan_claude_panes", return_value=[]))
            stack.enter_context(patch.object(subswitchd, "collect_claude", side_effect=collect))
            stack.enter_context(patch.object(subswitchd, "request_claude_expiry_refreshes", return_value=set()))
            stack.enter_context(patch.object(subswitchd, "execute_pending_claude_keepalive_refreshes", return_value=None))
            stack.enter_context(patch.object(subswitchd, "execute_inactive_claude_store_keepalives", return_value=None))
            subswitchd.tick(
                config, state, False, subswitchd.Log(log_path), clock=_Clock(),
                inventory_source=lambda: {}, notifications_enabled=False,
                bootstrap_probes=False,
            )
        self.assertEqual({str(self.a), str(self.b)}, set(state["claudeLaneBindings"]))
        self.assertEqual("b@example.test", state["claudeLaneBindings"][str(self.b)]["email"])

    def test_tick_sync_reconcile_keeps_live_token_provenance_over_stale_store_duplicate(self):
        """Live token proof wins each tick; only an account change clears usage."""

        live = {"organizationUuid": "org-live", "email": "live@example.test"}
        other = {"organizationUuid": "org-other", "email": "other@example.test"}
        live_digest = subswitchd.account_digest(
            live["organizationUuid"], live["email"],
        )
        store = self.config_root / "claude-store"
        store.mkdir(mode=0o700)
        stale_store = store / (live_digest + ".json")
        stale_store.write_text(json.dumps({
            "schemaVersion": 1, "digest": live_digest, **live,
            "claudeAiOauth": {
                "accessToken": "stale-store-token",
                "refreshToken": "stale-store-refresh",
            },
            "exclusiveOwnership": {"state": "store", "operationKind": "handoff"},
        }), encoding="utf-8")
        os.chmod(stale_store, 0o600)
        stale_store_bytes = stale_store.read_bytes()

        def install(token, identity):
            credential = self.a / ".credentials.json"
            credential.write_text(json.dumps({
                **identity,
                "claudeAiOauth": {
                    "accessToken": token,
                    "refreshToken": token + "-refresh",
                },
            }), encoding="utf-8")
            os.chmod(credential, 0o600)

        class TickClock:
            boot_id = "registry-provenance"
            process_clock_id = "registry-provenance"

            def __init__(self, now):
                self.now = now

            def now_wall(self):
                return self.now

            def now_mono(self):
                return self.now

        install("live-token-1", live)
        state = subswitchd.default_state()
        subswitchd._ensure_claude_lane_state(state)
        state["probeLedger"]["claude"]["1"] = {
            "cache_identity": subswitchd._identity_digest(
                subswitchd._claude_usage_identity(live["organizationUuid"], live["email"])
            ),
            "source": "direct", "direct_reason": "success", "observed_at": 999.0,
            "windows": [{"name": "fiveHour", "used_percent": 12.0,
                         "kind": "five_hour", "resets_at": 9_999.0}],
        }
        state_path = self.config_root / "state.json"
        log_path = self.config_root / "logs" / "subswitchd.log"
        log_path.parent.mkdir(mode=0o700)
        roster = {"activeAccountNumber": 1, "accounts": [{
            "number": 1, "email": "stale-label@example.test",
            "organizationUuid": "stale-label-org",
        }]}
        config = {"enforce": False, "notify": False, "claude": {
            **self.config["claude"], "enabled": True, "directFallback": False,
            "identityGuard": False, "planGuard": False,
        }, "codex": {"enabled": False}}

        def run_tick(now):
            state_path.write_text(json.dumps(state), encoding="utf-8")
            snapshot = ProviderSnapshot("claude", "1", (
                AccountSnapshot("1", tuple(), observed_at=now),
                AccountSnapshot("2", tuple(), observed_at=now),
            ))

            def collect(*_args, **_kwargs):
                subswitchd._sync_claude_lane_bindings(
                    config["claude"], state, roster, now, _Log(),
                )
                return snapshot

            with contextlib.ExitStack() as stack:
                stack.enter_context(patch.object(subswitchd, "scan_claude_panes", return_value=[]))
                stack.enter_context(patch.object(subswitchd, "collect_claude", side_effect=collect))
                stack.enter_context(patch.object(subswitchd, "request_claude_expiry_refreshes", return_value=set()))
                stack.enter_context(patch.object(subswitchd, "execute_pending_claude_keepalive_refreshes", return_value=None))
                stack.enter_context(patch.object(subswitchd, "execute_inactive_claude_store_keepalives", return_value=None))
                subswitchd.tick(
                    config, state, False, subswitchd.Log(log_path), clock=TickClock(now),
                    inventory_source=lambda: {}, notifications_enabled=False,
                    bootstrap_probes=False,
                )

        run_tick(1000.0)
        binding = state["claudeLaneBindings"][str(self.a)]
        self.assertEqual(hashlib.sha256(b"live-token-1").hexdigest(), binding["accessTokenDigest"])
        self.assertEqual(1000.0, binding["credentialChangedAt"])
        self.assertEqual("lane", state["claudeLaneAccounts"][live_digest]["location"])
        self.assertIsNone(subswitchd._stored_claude_roster_account(
            config["claude"], state, "1",
        ))
        self.assertEqual(stale_store_bytes, stale_store.read_bytes())

        run_tick(1010.0)
        self.assertEqual(
            1000.0,
            state["claudeLaneBindings"][str(self.a)]["credentialChangedAt"],
        )

        install("live-token-2", live)
        run_tick(1020.0)
        self.assertEqual(
            1020.0,
            state["claudeLaneBindings"][str(self.a)]["credentialChangedAt"],
        )
        self.assertEqual(
            hashlib.sha256(b"live-token-2").hexdigest(),
            state["claudeLaneAccounts"][live_digest]["accessTokenDigest"],
        )
        self.assertTrue(subswitchd._ledger_windows(state["probeLedger"]["claude"]["1"]))

        install("other-token-1", other)
        run_tick(1030.0)
        self.assertFalse(subswitchd._ledger_windows(state["probeLedger"]["claude"]["1"]))
        other_digest = subswitchd.account_digest(
            other["organizationUuid"], other["email"],
        )
        self.assertEqual("lane", state["claudeLaneAccounts"][other_digest]["location"])

    def test_successful_slot_probe_binds_known_identity_without_credential_profile(self):
        """Every successful probe kind can recover a profile cache miss safely."""

        for kind in ("identity", "plan", "direct", "usage"):
            with self.subTest(kind=kind):
                state = subswitchd.default_state()
                state["claudeIdentities"] = {
                    "2": {"email": "b@example.test", "org": "org-b"},
                }
                state["probeLedger"]["claude"]["2"] = {
                    "cache_identity": subswitchd._identity_digest(
                        "org-b|b@example.test"
                    ),
                    "call_outcomes": {kind: {"reason": "success"}},
                }
                payload = {"accounts": [{"number": 2}]}

                subswitchd._sync_claude_lane_bindings(
                    self.config["claude"], state, payload, 1000.0,
                )

                self.assertEqual(
                    "b@example.test",
                    state["claudeLaneBindings"][str(self.b)]["email"],
                )



    def test_real_first_tick_binds_both_lanes_from_known_profile_proofs(self):
        """Two cSwap-derived profile proofs bind both lane homes in one tick."""

        state = subswitchd.default_state()
        subswitchd._ensure_claude_lane_state(state)
        for slot, home, token, email, organization in (
            ("1", self.a, b"a-token", "a@example.test", "org-a"),
            ("2", self.b, b"b-token", "b@example.test", "org-b"),
        ):
            state["claudeLaneVerifiedProfiles"][slot] = {
                "email": email, "organizationUuid": organization,
                "accessTokenDigest": hashlib.sha256(token).hexdigest(), "at": 999.0,
            }
        state_path = self.config_root / "state.json"
        log_path = self.config_root / "logs" / "subswitchd.log"
        log_path.parent.mkdir(mode=0o700)
        state_path.write_text(json.dumps(state), encoding="utf-8")
        payload = {"accounts": [{"number": 1}, {"number": 2}]}
        snapshot = ProviderSnapshot("claude", "1", (
            AccountSnapshot("1", tuple(), observed_at=1000.0),
            AccountSnapshot("2", tuple(), observed_at=1000.0),
        ))

        def collect(*_args, **_kwargs):
            subswitchd._sync_claude_lane_bindings(
                self.config["claude"], state, payload, 1000.0, _Log(),
            )
            return snapshot

        config = {"enforce": False, "notify": False, "claude": {
            **self.config["claude"], "enabled": True, "directFallback": False,
            "identityGuard": False, "planGuard": False,
        }, "codex": {"enabled": False}}
        with contextlib.ExitStack() as stack:
            for name, value in (
                ("CONFIG_ROOT", self.config_root), ("STATE_PATH", state_path),
                ("CONTROL_LOCK_PATH", self.config_root / "control.lock"),
                ("LOG_PATH", log_path),
            ):
                stack.enter_context(patch.object(subswitchd, name, value))
            stack.enter_context(patch.object(subswitchd, "scan_claude_panes", return_value=[]))
            stack.enter_context(patch.object(subswitchd, "collect_claude", side_effect=collect))
            stack.enter_context(patch.object(subswitchd, "request_claude_expiry_refreshes", return_value=set()))
            stack.enter_context(patch.object(subswitchd, "execute_pending_claude_keepalive_refreshes", return_value=None))
            stack.enter_context(patch.object(subswitchd, "execute_inactive_claude_store_keepalives", return_value=None))
            subswitchd.tick(
                config, state, False, subswitchd.Log(log_path), clock=_Clock(),
                inventory_source=lambda: {}, notifications_enabled=False,
                bootstrap_probes=False,
            )
        self.assertEqual({str(self.a), str(self.b)}, set(state["claudeLaneBindings"]))











    def test_shadow_collection_does_not_bootstrap_store_files(self):
        inactive = _home(self.root, ".claude-6", "inactive-token")
        config = {**self.config["claude"], "laneMode": "shadow"}
        config["homes"] = [str(self.a), str(self.b), str(inactive)]
        state = subswitchd.default_state()
        state["claudeLaneVerifiedProfiles"] = {"3": {
            "email": "inactive@example.test", "organizationUuid": "org-inactive",
            "accessTokenDigest": hashlib.sha256(b"inactive-token").hexdigest(),
        }}
        payload = {"accounts": [{"number": 3}]}
        with patch.object(subswitchd, "CONFIG_ROOT", self.config_root):
            subswitchd._sync_claude_lane_bindings(
                config, state, payload, 1000.0, _Log(), bootstrap=True,
            )
        self.assertFalse((self.config_root / "claude-store").exists())

    def test_twenty_shadow_ticks_change_only_state_and_logs(self):
        c = _home(self.root, ".claude-2", "c-token")
        d = _home(self.root, ".claude-3", "d-token")
        config = {
            "enforce": True, "notify": False,
            "claude": {
                "enabled": True,
                "homes": [str(self.a), str(self.b), str(c), str(d)],
                "lanes": [str(self.a), str(self.b)],
                "laneMode": "shadow", "directFallback": False,
            },
            "codex": {"enabled": False},
        }
        state = subswitchd.default_state()
        state["claudeIdentities"] = {
            "1": {"org": "org-a", "email": "a@example.test"},
            "3": {"org": "org-c", "email": "c@example.test"},
        }
        state_path = self.config_root / "state.json"
        log_path = self.config_root / "logs" / "subswitchd.log"
        log_path.parent.mkdir(mode=0o700)
        log_path.write_text("", encoding="utf-8")
        state_path.write_text(json.dumps(state), encoding="utf-8")
        (self.config_root / "control.lock").write_text("", encoding="utf-8")
        (self.config_root / "claude-current").write_text(str(c) + "\n", encoding="utf-8")

        def tree():
            roots = (self.config_root, self.a, self.b, c, d)
            return {
                str(path): (path.read_bytes(), path.stat().st_mode & 0o777)
                for root in roots for path in root.rglob("*") if path.is_file()
            }

        before = tree()
        snapshot = ProviderSnapshot("claude", "1", (
            AccountSnapshot("1", tuple(), observed_at=1000.0),
            AccountSnapshot("3", tuple(), observed_at=1000.0),
        ))
        result = subswitchd.PolicyResult(tuple(), subswitchd.PolicyState(), tuple())
        payload = {"accounts": [{"number": value} for value in (1, 2, 3, 4)]}

        def collect(*_args, **_kwargs):
            subswitchd._sync_claude_lane_bindings(
                config["claude"], state, payload, 1000.0, log,
                bootstrap=True, inventory_source=lambda: {},
            )
            return snapshot

        log = subswitchd.Log(log_path)
        with contextlib.ExitStack() as stack:
            for name, value in (
                ("CONFIG_ROOT", self.config_root), ("STATE_PATH", state_path),
                ("CONTROL_LOCK_PATH", self.config_root / "control.lock"),
                ("LOG_PATH", log_path),
            ):
                stack.enter_context(patch.object(subswitchd, name, value))
            stack.enter_context(patch.object(subswitchd, "scan_claude_panes", return_value=[]))
            stack.enter_context(patch.object(subswitchd, "collect_claude", side_effect=collect))
            stack.enter_context(patch.object(subswitchd, "evaluate", return_value=result))
            stack.enter_context(patch.object(subswitchd, "strict_claude_pointer", return_value=str(c)))
            for name in (
                "drop_ineligible_pending_switches", "evaluate_fable_reserve_incident",
                "sync_auth_dead_incidents", "reconcile_plan_incidents",
                "reconcile_identity_collision_incidents", "scan_invisible_claude_accounts",
                "scan_unusable_claude_fleet", "scan_unlanded_switches",
                "evaluate_wall_incidents", "evaluate_stuck_panes", "maybe_send_daily_proof",
            ):
                stack.enter_context(patch.object(subswitchd, name, return_value=None))
            for _ in range(20):
                subswitchd.tick(
                    config, state, False, log, clock=_Clock(),
                    inventory_source=lambda: {}, notifications_enabled=False,
                    bootstrap_probes=False,
                )
        after = tree()
        changed = {
            path for path in set(before) | set(after) if before.get(path) != after.get(path)
        }
        self.assertEqual({str(state_path), str(log_path)}, changed)
        self.assertEqual(str(c) + "\n", (self.config_root / "claude-current").read_text())
        self.assertFalse((self.config_root / "claude-store").exists())
        self.assertFalse((self.config_root / "claude-lane-journal.json").exists())
        self.assertNotIn("SHADOW lane:", log_path.read_text(encoding="utf-8"))

    def test_real_tick_uses_pointer_switch_without_credential_exchange(self):
        """A switch decision changes launch selection and preserves credentials."""
        state = subswitchd.default_state()
        state["claudeIdentities"] = {
            "1": {"org": "org-a", "email": "a@example.test"},
            "2": {"org": "org-b", "email": "b@example.test"},
        }
        state["claudeLaneVerifiedProfiles"] = {
            "1": {
                "organizationUuid": "org-a", "email": "a@example.test",
                "accessTokenDigest": hashlib.sha256(b"a-token").hexdigest(),
                "at": 999.0,
            },
        }
        state_path = self.config_root / "state.json"
        log_path = self.config_root / "logs" / "subswitchd.log"
        log_path.parent.mkdir(mode=0o700)
        state_path.write_text(json.dumps(state), encoding="utf-8")
        pointer = self.config_root / "claude-current"
        pointer.write_text(str(self.a) + "\n", encoding="utf-8")
        os.chmod(pointer, 0o600)
        credentials_before = {
            path: path.read_bytes()
            for path in (self.a / ".credentials.json", self.b / ".credentials.json")
        }
        snapshot = ProviderSnapshot("claude", "1", (
            AccountSnapshot(
                "1", (Window("fiveHour", 98.0, WindowKind.FIVE_HOUR),),
                1000.0, None, probe_succeeded_at=1000.0, probe_allowed=True,
            ),
            AccountSnapshot(
                "2", (Window("fiveHour", 10.0, WindowKind.FIVE_HOUR),),
                1000.0, None, probe_succeeded_at=1000.0, probe_allowed=True,
            ),
        ))
        config = {
            "enforce": True, "notify": False,
            "claude": {
                "enabled": True, "homes": [str(self.a), str(self.b)],
                "lanes": [str(self.a), str(self.b)], "laneMode": "shadow",
                "directFallback": False, "identityGuard": False,
                "watcher": {"autoResume": True},
            },
            "codex": {"enabled": False},
        }

        def legacy_switch(command, **_kwargs):
            self.assertEqual(
                ["cswap", "switch", "2", "--json", "--no-probe"], command,
            )
            pointer.write_text(str(self.b) + "\n", encoding="utf-8")
            os.chmod(pointer, 0o600)
            return 0, json.dumps({"activeAccountNumber": 2}), ""

        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(subswitchd, "scan_claude_panes", return_value=[]))
            stack.enter_context(patch.object(subswitchd, "collect_claude", return_value=snapshot))
            stack.enter_context(patch.object(subswitchd, "run_command", side_effect=legacy_switch))
            stack.enter_context(patch.object(
                subswitchd, "_run_claude_roster",
                return_value=(0, json.dumps({"activeAccountNumber": 2}), ""),
            ))
            stack.enter_context(patch.object(
                subswitchd, "LaneManager",
                side_effect=AssertionError("shadow must not mutate a lane"),
            ))
            stack.enter_context(patch.object(
                subswitchd, "_claude_resume_executor_needed", return_value=True,
            ))
            resumed = stack.enter_context(patch.object(
                subswitchd, "resume_claude_panes", return_value=[],
            ))
            for name in (
                "drop_ineligible_pending_switches", "evaluate_fable_reserve_incident",
                "sync_auth_dead_incidents", "reconcile_plan_incidents",
                "reconcile_identity_collision_incidents", "scan_invisible_claude_accounts",
                "scan_unusable_claude_fleet", "scan_unlanded_switches",
                "evaluate_wall_incidents", "evaluate_stuck_panes", "maybe_send_daily_proof",
                "execute_pending_claude_keepalive_refreshes",
                "execute_inactive_claude_store_keepalives",
            ):
                stack.enter_context(patch.object(subswitchd, name, return_value=None))
            subswitchd.tick(
                config, state, False, subswitchd.Log(log_path), clock=_Clock(),
                inventory_source=lambda: {}, notifications_enabled=False,
                bootstrap_probes=False,
            )

        self.assertEqual(str(self.b) + "\n", pointer.read_text(encoding="utf-8"))
        self.assertEqual(credentials_before, {
            path: path.read_bytes() for path in credentials_before
        })
        self.assertFalse((self.config_root / "claude-store").exists())
        self.assertFalse((self.config_root / "claude-lane-journal.json").exists())
        self.assertNotIn("SHADOW lane:", log_path.read_text(encoding="utf-8"))
        self.assertNotIn("lane_shadow_would_exchange", state["operationalCounters"])
        self.assertEqual("2", resumed.call_args.kwargs["landed_account"])


    def test_retired_lane_journal_does_not_suppress_due_home_refresh(self):
        def run_variant(label, journal_present):
            module = subswitchd
            root = self.root / label
            root.mkdir(mode=0o700)
            a = _home(root, ".claude-4", "due-token")
            b = _home(root, ".claude-5", "fresh-token")
            due_path = a / ".credentials.json"
            due = json.loads(due_path.read_text())
            # The home must be due by expiry + 30 s, not merely inside the
            # old 600-second pre-expiry lead.
            due["claudeAiOauth"]["expiresAt"] = 970.0
            due_path.write_text(json.dumps(due, sort_keys=True) + "\n")
            os.chmod(due_path, 0o600)
            state_path = root / "state.json"
            log_path = root / "subswitchd.log"
            pointer = root / "claude-current"
            state = module.default_state()
            state_path.write_text(json.dumps(state))
            log_path.write_text("")
            pointer.write_text(str(a) + "\n")
            (root / "control.lock").write_text("")
            journal = root / "claude-lane-journal.json"
            if journal_present:
                journal.write_text(
                    '{"kind":"handoff","operationId":"preserved"}\n'
                )
                os.chmod(journal, 0o600)
            config = {
                "enforce": True, "notify": False,
                "claude": {
                    "enabled": True, "homes": [str(a), str(b)],
                    "lanes": [str(a), str(b)],
                    "laneMode": "shadow", "directFallback": False,
                },
                "codex": {"enabled": False},
            }
            snapshot = module.ProviderSnapshot("claude", "1", (
                module.AccountSnapshot("1", tuple(), observed_at=1000.0),
                module.AccountSnapshot("2", tuple(), observed_at=1000.0),
            ))
            result = module.PolicyResult(tuple(), module.PolicyState(), tuple())

            def fake_run(command, **_kwargs):
                home = Path(command[-1])
                path = home / ".credentials.json"
                payload = json.loads(path.read_text())
                payload["claudeAiOauth"].update({
                    "accessToken": "refreshed-token",
                    "expiresAt": 4_102_444_800_000,
                })
                path.write_text(json.dumps(payload, sort_keys=True) + "\n")
                os.chmod(path, 0o600)
                return 0, "", ""

            def tree():
                return {
                    str(path.relative_to(root)): path.read_bytes()
                    for path in root.rglob("*") if path.is_file()
                }

            before = tree()
            with contextlib.ExitStack() as stack:
                for name, value in (
                    ("CONFIG_ROOT", root), ("STATE_PATH", state_path),
                    ("CONTROL_LOCK_PATH", root / "control.lock"),
                    ("LOG_PATH", log_path),
                ):
                    stack.enter_context(patch.object(module, name, value))
                stack.enter_context(patch.object(module, "scan_claude_panes", return_value=[]))
                stack.enter_context(patch.object(module, "collect_claude", return_value=snapshot))
                stack.enter_context(patch.object(module, "evaluate", return_value=result))
                stack.enter_context(patch.object(module, "strict_claude_pointer", return_value=str(a)))
                stack.enter_context(patch.object(module, "run_command", side_effect=fake_run))
                for name in (
                    "drop_ineligible_pending_switches", "evaluate_fable_reserve_incident",
                    "sync_auth_dead_incidents", "reconcile_plan_incidents",
                    "reconcile_identity_collision_incidents", "scan_invisible_claude_accounts",
                    "scan_unusable_claude_fleet", "scan_unlanded_switches",
                    "evaluate_wall_incidents", "evaluate_stuck_panes", "maybe_send_daily_proof",
                ):
                    stack.enter_context(patch.object(module, name, return_value=None))
                module.tick(
                    config, state, False, module.Log(log_path), clock=_Clock(),
                    inventory_source=lambda: {}, notifications_enabled=False,
                    bootstrap_probes=False,
                )
            after = tree()
            changed = {path for path in set(before) | set(after)
                       if before.get(path) != after.get(path)}
            return changed, due_path.read_bytes()

        normal_changed, normal_credential = run_variant("no-journal-due", False)
        journal_changed, journal_credential = run_variant("old-journal-due", True)
        self.assertEqual(
            {"state.json", "subswitchd.log", ".claude-4/.credentials.json"},
            journal_changed,
        )
        self.assertEqual(normal_credential, journal_credential)
        self.assertIn(".claude-4/.credentials.json", normal_changed)

    def test_stored_keepalive_completion_wins_equal_clock_merge(self):
        digest = subswitchd.account_digest("store-org", "store@example.test")
        store = self.config_root / "claude-store"
        store.mkdir(mode=0o700)
        record_path = store / (digest + ".json")
        record_path.write_text(json.dumps({
            "schemaVersion": 1,
            "digest": digest,
            "email": "store@example.test",
            "organizationUuid": "store-org",
            "claudeAiOauth": {
                "accessToken": "stored-access",
                "refreshToken": "stored-refresh",
            },
            "exclusiveOwnership": {
                "state": "store",
                "operationKind": "handoff",
                "operationId": "stored-op",
                "sourceHome": str(self.a),
            },
        }))
        os.chmod(record_path, 0o600)
        state = subswitchd.default_state()
        subswitchd._ensure_claude_lane_state(state)
        state["providers"]["claude"]["auth_dead_accounts"] = {
            "claude": {"3": True, "4": True},
        }
        state["providers"]["claude"]["auth_dead_at"] = {
            "claude": {"3": 900.0, "4": 900.0},
        }
        state["claudeLaneAccounts"][digest] = {
            "digest": digest,
            "email": "store@example.test",
            "organizationUuid": "store-org",
            "location": "store",
        }
        state_path = self.config_root / "state.json"
        state_path.write_text(json.dumps(state))

        def refresh(command, **_kwargs):
            credential = Path(command[-1]) / ".credentials.json"
            payload = json.loads(credential.read_text())
            payload["claudeAiOauth"]["accessToken"] = "refreshed-access"
            credential.write_text(json.dumps(payload))
            os.chmod(credential, 0o600)
            return 0, "", ""

        with patch.object(subswitchd, "run_command", side_effect=refresh):
            completed = subswitchd.execute_inactive_claude_store_keepalives(
                {"claude": self.config["claude"]}, state, _Log(), 1000.0,
            )

        self.assertEqual([digest], completed)
        self.assertEqual("refreshed", state["claudeStoreKeepalives"][digest]["status"])
        persisted = subswitchd.merge_state(json.loads(state_path.read_text()))
        self.assertEqual(
            "refreshed", persisted["claudeStoreKeepalives"][digest]["status"],
        )

    def _run_real_lane_tick(self, config, state, payload, inventory):
        state_path = self.config_root / "state.json"
        state_path.write_text(json.dumps(state))
        (self.config_root / "claude-current").write_text(str(self.a) + "\n")
        os.chmod(self.config_root / "claude-current", 0o600)
        result = subswitchd.PolicyResult(
            tuple(), subswitchd.PolicyState(), tuple(),
        )

        def profile(token, _now, _state, slot, *_args, **_kwargs):
            identities = {
                "a-token": "a@example.test",
                "b-token": "b@example.test",
                "c-token": "c@example.test",
                "d-token": "d@example.test",
                "e-token": "e@example.test",
            }
            return identities.get(token), subswitchd.ProviderCallResult(
                False, "profile-cache",
            )

        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(
                subswitchd, "_run_claude_roster",
                return_value=(0, json.dumps(payload), ""),
            ))
            stack.enter_context(patch.object(
                subswitchd, "_claude_token_email", side_effect=profile,
            ))
            stack.enter_context(patch.object(
                subswitchd, "scan_claude_panes", return_value=[],
            ))
            stack.enter_context(patch.object(
                subswitchd, "evaluate", return_value=result,
            ))
            for name in (
                "drop_ineligible_pending_switches", "evaluate_fable_reserve_incident",
                "sync_auth_dead_incidents", "reconcile_plan_incidents",
                "reconcile_identity_collision_incidents", "scan_invisible_claude_accounts",
                "scan_unusable_claude_fleet", "scan_unlanded_switches",
                "evaluate_wall_incidents", "evaluate_stuck_panes", "maybe_send_daily_proof",
            ):
                stack.enter_context(patch.object(subswitchd, name, return_value=None))
            return subswitchd.tick(
                config, state, False, _Log(), clock=_Clock(),
                inventory_source=lambda: inventory,
                notifications_enabled=False, bootstrap_probes=False,
            )

    @staticmethod
    def _roster_payload(identities):
        return {
            "activeAccountNumber": 1,
            "accounts": [{
                "number": slot,
                "email": identity["email"],
                "organizationUuid": identity["organizationUuid"],
                "usageStatus": "ok",
                "usageAgeSeconds": 0,
                "usage": {
                    "fiveHour": {"pct": 10, "resetsAt": "2099-01-01T00:00:00Z"},
                    "sevenDay": {"pct": 10, "resetsAt": "2099-01-01T00:00:00Z"},
                },
            } for slot, identity in sorted(identities.items())],
        }

    @staticmethod
    def _seed_profiles(state, identities, tokens):
        state["claudeLaneVerifiedProfiles"] = {
            str(slot): {
                **identity,
                "accessTokenDigest": hashlib.sha256(
                    tokens[slot].encode(),
                ).hexdigest(),
                "at": 999.0,
            }
            for slot, identity in identities.items()
        }




    def _profile_written_between_ticks(self, change_token=False):
        """Replay the diagnostic writer during sleep, then main's real rebase."""
        config = {"notify": False, "claude": {
            **self.config["claude"], "laneMode": "shadow",
        }, "codex": {"enabled": False}}
        state_path = self.config_root / "state.json"
        state_path.write_text(json.dumps(subswitchd.default_state()))
        clock = MagicMock()
        elapsed = [1000.0]
        clock.now_wall.side_effect = lambda: elapsed[0]
        clock.now_mono.side_effect = lambda: elapsed[0]
        ticks = []
        written = []

        def diagnostic_write(_seconds):
            elapsed[0] = 1010.0
            handle = subswitchd.acquire_control_lock()
            try:
                latest = subswitchd.merge_state(subswitchd.load_json(state_path, {}))
                # Same complete provider result / both-map write as the root
                # script, followed by its actual probe/cache persistence calls.
                profile = subswitchd._record_claude_lane_verified_profile(
                    latest, config, "1", "a-token", {"account": {
                        "email": "sales@example.test",
                        "organizationUuid": "org-sales",
                    }}, elapsed[0],
                )
                self.assertIsNotNone(profile)
                subswitchd.atomic_write(state_path, json.dumps(latest))
                subswitchd.record_direct_probe(
                    latest, subswitchd._provider_key("claude", "1"),
                    elapsed[0], config, "success",
                    windows=(Window("fiveHour", 2.0, WindowKind.FIVE_HOUR, 5000.0),),
                    identity=subswitchd._claude_usage_identity(
                        profile["organizationUuid"], profile["email"],
                    ), access_token_digest=profile["accessTokenDigest"],
                    clock=clock, control_lock=handle,
                )
                subswitchd._claude_usage_cache_from_ledger(config, latest, "1")
                disk = subswitchd.load_json(state_path, {})
                for key in ("claudeVerifiedProfiles", "claudeLaneVerifiedProfiles"):
                    self.assertEqual(profile, disk[key]["1"])
                written.append(profile)
            finally:
                subswitchd.release_control_lock(handle)
            if change_token:
                credential = self.a / ".credentials.json"
                credential.write_text(json.dumps({"claudeAiOauth": {
                    "accessToken": "changed-token", "refreshToken": "changed-refresh",
                }}))
            elapsed[0] = 1060.0

        def isolated_tick(_config, state, *_args, **_kwargs):
            ticks.append(json.loads(json.dumps(state)))
            subswitchd.reconcile_claude_lane_registry(
                config["claude"], state, elapsed[0], online=False,
            )
            subswitchd._persist_claude_lane_state(state)
            if len(ticks) == 2:
                subswitchd.STOP_REQUESTED = True
            return {}

        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(subswitchd, "STOP_REQUESTED", False))
            stack.enter_context(patch.object(subswitchd, "ensure_config", return_value=config))
            stack.enter_context(patch.object(subswitchd, "Log", return_value=_Log()))
            stack.enter_context(patch.object(subswitchd, "reconcile_claude_replacement_reservations"))
            stack.enter_context(patch.object(subswitchd.signal, "signal"))
            stack.enter_context(patch.object(subswitchd, "resolve_incident", return_value=None))
            stack.enter_context(patch.object(subswitchd, "next_poll_delay", return_value=0.0))
            sleep = stack.enter_context(patch.object(subswitchd.time, "sleep", side_effect=diagnostic_write))
            stack.enter_context(patch.object(subswitchd, "tick", side_effect=isolated_tick))
            self.assertEqual(0, subswitchd.main([], clock=clock, inventory_source=lambda: {}))
        self.assertEqual(2, len(ticks))
        sleep.assert_called_once()
        return ticks[1], subswitchd.load_json(state_path, {}), written[0]

    def test_main_shadow_lanes_retains_profile_written_during_poll_sleep(self):
        reloaded, disk, profile = self._profile_written_between_ticks()
        for key in ("claudeVerifiedProfiles", "claudeLaneVerifiedProfiles"):
            self.assertEqual(profile, reloaded[key].get("1"))
            self.assertEqual(profile["digest"], disk[key]["1"]["digest"])
        self.assertEqual(profile["digest"], disk["claudeLaneBindings"][str(self.a)]["digest"])

    def test_main_shadow_lanes_rejects_written_profile_after_token_changes(self):
        reloaded, disk, profile = self._profile_written_between_ticks(change_token=True)
        # Persistence is lossless; admission still checks the actual token.
        self.assertEqual(profile, reloaded["claudeLaneVerifiedProfiles"].get("1"))
        self.assertIsNone(subswitchd._claude_home_profile(self.config["claude"], reloaded, "1"))
        for key in ("claudeVerifiedProfiles", "claudeLaneVerifiedProfiles"):
            self.assertNotIn("1", disk[key])
        self.assertEqual("identity-unknown", disk["claudeLaneBindings"][str(self.a)]["status"])


    def test_real_locked_tick_propagates_pending_recovery_past_post_tick_keepalive(self):
        state = subswitchd.default_state()
        state_path = self.config_root / "state.json"
        state_path.write_text(json.dumps(state), encoding="utf-8")
        journal = self.config_root / "claude-lane-journal.json"
        journal.write_text(json.dumps({"kind": "handoff", "operationId": "pending"}))
        os.chmod(journal, 0o600)
        snapshot = ProviderSnapshot("claude", "1", tuple())
        result = subswitchd.PolicyResult(tuple(), subswitchd.PolicyState(), tuple())
        config = {"enforce": True, "notify": False, "claude": self.config["claude"],
                  "codex": {"enabled": False}}
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(subswitchd, "CONFIG_ROOT", self.config_root))
            stack.enter_context(patch.object(subswitchd, "STATE_PATH", state_path))
            stack.enter_context(patch.object(
                subswitchd, "CONTROL_LOCK_PATH", self.config_root / "control.lock",
            ))
            stack.enter_context(patch.object(subswitchd, "scan_claude_panes", return_value=[]))
            stack.enter_context(patch.object(subswitchd, "collect_claude", return_value=snapshot))
            stack.enter_context(patch.object(subswitchd, "evaluate", return_value=result))
            stack.enter_context(patch.object(subswitchd, "strict_claude_pointer", return_value=str(self.a)))
            pending = stack.enter_context(patch.object(
                subswitchd, "execute_pending_claude_keepalive_refreshes",
            ))
            stored = stack.enter_context(patch.object(
                subswitchd, "execute_inactive_claude_store_keepalives",
            ))
            for name in (
                "drop_ineligible_pending_switches", "evaluate_fable_reserve_incident",
                "sync_auth_dead_incidents", "reconcile_plan_incidents",
                "reconcile_identity_collision_incidents", "scan_invisible_claude_accounts",
                "scan_unusable_claude_fleet", "scan_unlanded_switches",
                "evaluate_wall_incidents", "evaluate_stuck_panes", "maybe_send_daily_proof",
            ):
                stack.enter_context(patch.object(subswitchd, name, return_value=None))
            stack.enter_context(patch.object(
                subswitchd, "request_claude_expiry_refreshes", return_value=set(),
            ))
            subswitchd.tick(
                config, state, False, _Log(), clock=_Clock(),
                inventory_source=lambda: {}, notifications_enabled=False,
                bootstrap_probes=False,
            )
        pending.assert_not_called()
        stored.assert_not_called()
        self.assertTrue(journal.exists())

    def test_lane_state_persistence_merges_memory_forward_and_unions_operation_ids(self):
        memory = subswitchd.default_state()
        disk = subswitchd.default_state()
        subswitchd._ensure_claude_lane_state(memory)
        subswitchd._ensure_claude_lane_state(disk)
        memory["operationalCounters"]["lane_swaps"] = 2
        disk["operationalCounters"]["lane_swaps"] = 1
        memory["claudeLaneCounterOperations"] = {"op": ["lane_swaps"]}
        disk["claudeLaneCounterOperations"] = {"op": ["claude_store_harvests"]}
        written = []
        with patch.object(subswitchd, "load_json", return_value=disk), \
                patch.object(subswitchd, "_write_control_state", side_effect=lambda value: written.append(json.loads(json.dumps(value)))):
            subswitchd._persist_claude_lane_state(memory)
        self.assertEqual(2, written[0]["operationalCounters"]["lane_swaps"])
        self.assertEqual(
            {"lane_swaps", "claude_store_harvests"},
            set(written[0]["claudeLaneCounterOperations"]["op"]),
        )

    def test_late_control_lock_rebase_keeps_concurrent_completed_handoff(self):
        memory = subswitchd.default_state()
        disk = subswitchd.default_state()
        subswitchd._ensure_claude_lane_state(memory)
        subswitchd._ensure_claude_lane_state(disk)
        home = str(self.a.resolve())
        memory["claudeLaneBindings"][home] = {
            "digest": "a" * 64, "email": "old@example.test",
            "organizationUuid": "old-org", "at": 1000.0,
        }
        disk["claudeLaneBindings"][home] = {
            "digest": "b" * 64, "email": "new@example.test",
            "organizationUuid": "new-org", "at": 2000.0,
        }
        disk["claudeLaneAccounts"]["b" * 64] = {
            "digest": "b" * 64, "email": "new@example.test",
            "organizationUuid": "new-org", "location": "lane",
            "home": home, "slot": "1", "updatedAt": 2000.0,
        }
        disk["snapshots"] = {"concurrentTickProof": {"completed": True}}
        (self.config_root / "state.json").write_text(json.dumps(disk))
        subswitchd._persist_claude_lane_state(memory)
        persisted = json.loads((self.config_root / "state.json").read_text())
        self.assertEqual("b" * 64, persisted["claudeLaneBindings"][home]["digest"])
        self.assertEqual("lane", persisted["claudeLaneAccounts"]["b" * 64]["location"])
        self.assertEqual(
            {"completed": True},
            persisted["snapshots"]["concurrentTickProof"],
        )

    def test_registry_reconciliation_persists_current_new_identity_after_reload(self):
        """A current-token proof must beat an older cached disk binding."""
        home = str(self.a.resolve())
        old = {"organizationUuid": "org-jose", "email": "jose@example.test"}
        admin = {"organizationUuid": "org-admin", "email": "admin@example.test"}
        old_digest = subswitchd.account_digest(old["organizationUuid"], old["email"])
        admin_digest = subswitchd.account_digest(
            admin["organizationUuid"], admin["email"]
        )
        state = subswitchd.default_state()
        disk = subswitchd.default_state()
        subswitchd._ensure_claude_lane_state(state)
        subswitchd._ensure_claude_lane_state(disk)
        old_binding = {
            **old, "digest": old_digest,
            "accessTokenDigest": hashlib.sha256(b"old-token").hexdigest(),
            "credentialChangedAt": 10.0, "at": 50.0,
        }
        disk["claudeLaneBindings"][home] = dict(old_binding)
        disk["claudeLaneVerifiedProfiles"]["1"] = {
            **old, "digest": old_digest,
            "accessTokenDigest": hashlib.sha256(b"old-token").hexdigest(),
            "at": 50.0,
        }
        disk["claudeVerifiedProfiles"] = {
            "1": dict(disk["claudeLaneVerifiedProfiles"]["1"]),
        }
        state["claudeLaneBindings"][home] = dict(old_binding)
        state["claudeLaneVerifiedProfiles"]["1"] = {
            **admin, "digest": admin_digest,
            "accessTokenDigest": hashlib.sha256(b"a-token").hexdigest(),
            "at": 100.0,
        }
        self.config_root.joinpath("state.json").write_text(json.dumps(disk))

        subswitchd.reconcile_claude_lane_registry(self.config["claude"], state, 100.0)
        subswitchd._persist_claude_lane_state(state)
        persisted = json.loads(self.config_root.joinpath("state.json").read_text())
        self.assertEqual(admin_digest, persisted["claudeLaneBindings"][home]["digest"])
        self.assertEqual(
            hashlib.sha256(b"a-token").hexdigest(),
            persisted["claudeLaneVerifiedProfiles"]["1"]["accessTokenDigest"],
        )
        reloaded = subswitchd.merge_state(persisted)
        subswitchd.reconcile_claude_lane_registry(self.config["claude"], reloaded, 101.0)

        binding = reloaded["claudeLaneBindings"][home]
        self.assertEqual(admin_digest, binding["digest"])
        self.assertEqual("admin@example.test", binding["email"])
        self.assertEqual(hashlib.sha256(b"a-token").hexdigest(), binding["accessTokenDigest"])

    def test_registry_reconciliation_persists_same_account_token_renewal(self):
        """Renewing a token retains account identity but advances its proof clock."""
        home = str(self.a.resolve())
        admin = {"organizationUuid": "org-admin", "email": "admin@example.test"}
        digest = subswitchd.account_digest(admin["organizationUuid"], admin["email"])
        state = subswitchd.default_state()
        disk = subswitchd.default_state()
        subswitchd._ensure_claude_lane_state(state)
        subswitchd._ensure_claude_lane_state(disk)
        old_binding = {
            **admin, "digest": digest,
            "accessTokenDigest": hashlib.sha256(b"old-token").hexdigest(),
            "credentialChangedAt": 10.0, "at": 50.0,
        }
        disk["claudeLaneBindings"][home] = dict(old_binding)
        disk["claudeLaneVerifiedProfiles"]["1"] = {
            **admin, "digest": digest,
            "accessTokenDigest": hashlib.sha256(b"old-token").hexdigest(),
            "at": 50.0,
        }
        disk["claudeVerifiedProfiles"] = {
            "1": dict(disk["claudeLaneVerifiedProfiles"]["1"]),
        }
        state["claudeLaneBindings"][home] = dict(old_binding)
        renewed_digest = hashlib.sha256(b"a-token").hexdigest()
        state["claudeLaneVerifiedProfiles"]["1"] = {
            **admin, "digest": digest, "accessTokenDigest": renewed_digest,
            "at": 100.0,
        }
        self.config_root.joinpath("state.json").write_text(json.dumps(disk))

        subswitchd.reconcile_claude_lane_registry(self.config["claude"], state, 100.0)
        subswitchd._persist_claude_lane_state(state)
        persisted = json.loads(self.config_root.joinpath("state.json").read_text())

        binding = persisted["claudeLaneBindings"][home]
        self.assertEqual(digest, binding["digest"])
        self.assertEqual(renewed_digest, binding["accessTokenDigest"])
        self.assertEqual(100.0, binding["credentialChangedAt"])
        self.assertEqual(
            renewed_digest,
            persisted["claudeLaneVerifiedProfiles"]["1"]["accessTokenDigest"],
        )

    def test_feature_off_tick_keeps_only_the_current_token_profile_across_reload(self):
        """Feature-off cleanup must not turn a current direct proof into UNKNOWN."""
        home = str(self.a.resolve())
        identity = {"organizationUuid": "org-sales", "email": "sales@example.test"}
        profile = {
            **identity,
            "digest": subswitchd.account_digest(
                identity["organizationUuid"], identity["email"],
            ),
            "accessTokenDigest": hashlib.sha256(b"a-token").hexdigest(),
            "at": 100.0,
        }
        persisted = subswitchd.default_state()
        persisted["claudeVerifiedProfiles"] = {"1": dict(profile)}
        persisted["claudeLaneVerifiedProfiles"] = {"1": dict(profile)}

        # This is the tick-start state rebase followed by the intentional
        # feature-off lane cleanup.  The generic current-token cache is not
        # lane-only evidence and must survive it.
        state = subswitchd.merge_state(json.loads(json.dumps(persisted)))
        self.assertEqual(profile, state["claudeVerifiedProfiles"]["1"])
        self.assertEqual(0, subswitchd.reconcile_claude_lane_registry(
            {"homes": [home], "lanes": [], "laneMode": "shadow"}, state, 101.0,
        ))
        subswitchd._purge_claude_lane_state(state)
        self.assertNotIn("claudeLaneVerifiedProfiles", state)
        self.assertEqual(profile, subswitchd._claude_home_profile(
            {"homes": [home]}, state, "1",
        ))

        restarted = subswitchd.merge_state(json.loads(json.dumps(state)))
        self.assertEqual(profile, restarted["claudeVerifiedProfiles"]["1"])

        # The cache is still proof only for this exact credential generation.
        self.a.joinpath(".credentials.json").write_text(json.dumps({
            "claudeAiOauth": {"accessToken": "replacement-token"},
        }), encoding="utf-8")
        os.chmod(self.a / ".credentials.json", 0o600)
        self.assertIsNone(subswitchd._claude_home_profile(
            {"homes": [home]}, restarted, "1",
        ))

    def test_registry_snapshot_drops_removed_and_empty_homes(self):
        """A stale disk cache cannot restore homes the current scan omitted."""
        home_a = str(self.a.resolve())
        home_b = str(self.b.resolve())
        old = {"organizationUuid": "org-old", "email": "old@example.test"}
        old_digest = subswitchd.account_digest(old["organizationUuid"], old["email"])
        state = subswitchd.default_state()
        disk = subswitchd.default_state()
        subswitchd._ensure_claude_lane_state(state)
        subswitchd._ensure_claude_lane_state(disk)
        for target in (home_a, home_b):
            disk["claudeLaneBindings"][target] = {
                **old, "digest": old_digest, "at": 50.0,
            }
        # a is no longer configured; b is still configured but has no tokens.
        self.b.joinpath(".credentials.json").write_text('{"claudeAiOauth": {}}')
        os.chmod(self.b / ".credentials.json", 0o600)
        config = {"homes": [home_b], "lanes": [home_b], "laneMode": "enforce"}
        self.config_root.joinpath("state.json").write_text(json.dumps(disk))

        subswitchd.reconcile_claude_lane_registry(config, state, 100.0)
        subswitchd._persist_claude_lane_state(state)
        persisted = json.loads(self.config_root.joinpath("state.json").read_text())

        self.assertNotIn(home_a, persisted["claudeLaneBindings"])
        self.assertNotIn(home_b, persisted["claudeLaneBindings"])

    def test_registry_snapshot_keeps_a_strictly_later_control_handoff(self):
        """A control write newer than the registry scan remains authoritative."""
        memory = subswitchd.default_state()
        disk = subswitchd.default_state()
        subswitchd._ensure_claude_lane_state(memory)
        subswitchd._ensure_claude_lane_state(disk)
        home = str(self.a.resolve())
        memory["claudeLaneBindings"][home] = {
            "digest": "a" * 64, "email": "scan@example.test",
            "organizationUuid": "scan-org", "credentialChangedAt": 100.0,
        }
        memory["claudeLaneRegistrySnapshot"] = {"at": 100.0}
        disk["claudeLaneBindings"][home] = {
            "digest": "b" * 64, "email": "handoff@example.test",
            "organizationUuid": "handoff-org", "at": 200.0,
        }
        handle = subswitchd.acquire_control_lock()
        try:
            subswitchd._merge_late_control_state(memory, handle, disk)
        finally:
            subswitchd.release_control_lock(handle)

        self.assertEqual("b" * 64, memory["claudeLaneBindings"][home]["digest"])

    def test_unchanged_registry_reconciliation_converges(self):
        """Stable token evidence does not churn the credential proof clock."""
        home = str(self.a.resolve())
        admin = {"organizationUuid": "org-admin", "email": "admin@example.test"}
        digest = subswitchd.account_digest(admin["organizationUuid"], admin["email"])
        state = subswitchd.default_state()
        subswitchd._ensure_claude_lane_state(state)
        state["claudeLaneVerifiedProfiles"]["1"] = {
            **admin, "digest": digest,
            "accessTokenDigest": hashlib.sha256(b"a-token").hexdigest(),
            "at": 100.0,
        }

        self.assertGreater(subswitchd.reconcile_claude_lane_registry(
            self.config["claude"], state, 100.0,
        ), 0)
        first = dict(state["claudeLaneBindings"][home])
        self.assertEqual(0, subswitchd.reconcile_claude_lane_registry(
            self.config["claude"], state, 101.0,
        ))

        self.assertEqual(first, state["claudeLaneBindings"][home])

    def test_control_capability_distinguishes_held_from_state_rebased(self):
        state = subswitchd.default_state()
        handle = subswitchd.acquire_control_lock()
        try:
            self.assertTrue(subswitchd._has_control_lock(handle))
            self.assertFalse(handle.state_was_merged(state))
            subswitchd._merge_late_control_state(state, handle)
            self.assertTrue(handle.state_was_merged(state))
        finally:
            subswitchd.release_control_lock(handle)

    def test_observational_incident_never_retries_delivery(self):
        state = subswitchd.default_state()
        first = subswitchd.open_incident(
            state, "claude", "observed", "lane-bootstrap-missing-account",
            "unusable", "first", "status", None, 1000.0, _Log(),
            notifications_enabled=False,
        )
        attempted = state["incidents"][first]["attemptedAt"]
        second = subswitchd.open_incident(
            state, "claude", "observed", "lane-bootstrap-missing-account",
            "unusable", "second", "status", None, 3000.0, _Log(),
            notifications_enabled=False,
        )
        self.assertEqual(first, second)
        self.assertEqual(attempted, state["incidents"][first]["attemptedAt"])
        self.assertTrue(state["incidents"][first]["deliverySuppressed"])

    def test_lane_state_persistence_with_tick_lock_keeps_complete_tick_state(self):
        state = subswitchd.default_state()
        state["currentTickProof"] = {"fresh": True}
        written = []
        handle = object()
        with patch.object(subswitchd, "_has_control_lock", return_value=True), \
                patch.object(
                    subswitchd, "_write_control_state",
                    side_effect=lambda value: written.append(
                        json.loads(json.dumps(value))
                    ),
                ), patch.object(
                    subswitchd, "acquire_control_lock",
                    side_effect=AssertionError("must not reacquire"),
                ):
            subswitchd._persist_claude_lane_state(state, handle)
        self.assertTrue(written[0]["currentTickProof"]["fresh"])






    def test_scan_claude_panes_persists_digest_on_the_hit_fingerprint(self):
        state = subswitchd.default_state()
        state["claudeLaneBindings"] = {
            str(self.a.resolve()): {"digest": "d" * 64},
        }
        stdout = "%1\t10\tclaude\t1\ts\tw\t/tmp\t@1\n"
        with patch.object(subswitchd, "run_command", side_effect=[
            (0, stdout, ""), (0, "You've hit your session limit · resets 12:00 (Europe/Berlin)\n/usage-credits to finish what you're working on.\n❯\n", ""),
        ]), patch.object(subswitchd, "_pane_claude_info", return_value={
            "home": str(self.a), "claudePid": "10", "pids": ["10"],
            "sessionId": "", "sessionIdSource": "",
        }):
            hits = subswitchd.scan_claude_panes(state, 1_780_300_000.0, _Log())
        self.assertEqual("d" * 64, hits[0]["accountDigest"])
        self.assertEqual("d" * 64, state["claudePanes"]["%1"]["accountDigest"])

        state["claudeLaneBindings"][str(self.a.resolve())]["digest"] = "e" * 64
        with patch.object(subswitchd, "run_command", side_effect=[
            (0, stdout, ""), (0, "You've hit your session limit · resets 12:00 (Europe/Berlin)\n/usage-credits to finish what you're working on.\n❯\n", ""),
        ]), patch.object(subswitchd, "_pane_claude_info", return_value={
            "home": str(self.a), "claudePid": "10", "pids": ["10"],
            "sessionId": "", "sessionIdSource": "",
        }):
            repeated = subswitchd.scan_claude_panes(
                state, 1_780_300_001.0, _Log(),
            )
        self.assertEqual("d" * 64, repeated[0]["accountDigest"])

    def test_stored_digest_never_falls_back_to_its_stale_physical_slot(self):
        digest = "d" * 64
        state = subswitchd.default_state()
        state["claudeLaneAccounts"] = {
            digest: {"digest": digest, "slot": "2", "location": "store"},
        }
        snapshot = ProviderSnapshot("claude", "1", (
            AccountSnapshot("1", tuple(), observed_at=1000.0),
            AccountSnapshot("2", tuple(), observed_at=1000.0),
        ))
        hit = {
            "home": str(self.a), "accountDigest": digest,
            "fingerprint": "fp", "wallKind": "usage", "wallStatus": "wall",
            "scannedAt": 1000.0, "resetsAt": 2000.0,
        }
        result = subswitchd.apply_claude_wall_hits(
            snapshot, [hit], self.config["claude"], state, 1000.0,
        )
        by_id = {account.account_id: account for account in result.accounts}
        self.assertFalse(by_id["1"].limit_observed)
        self.assertFalse(by_id["2"].limit_observed)

    def test_drained_roster_slots_are_stored_not_unusable_or_direct_probes(self):
        """A migrated home remains a lane-store candidate, never a dead slot."""

        c = _home(self.root, ".claude-2.parked", "placeholder-c")
        d = _home(self.root, ".claude-5.parked", "placeholder-d")
        for home in (c, d):
            (home / ".credentials.json").write_text(json.dumps({
                "claudeAiOauth": {"accessToken": "", "refreshToken": ""},
            }))
            os.chmod(home / ".credentials.json", 0o600)
        config = {
            "homes": [str(self.a), str(self.b), str(c), str(d)],
            "lanes": [str(self.a), str(self.b)],
            "laneMode": "enforce", "directFallback": True,
            "planGuard": False,
        }
        identities = {
            "3": {"organizationUuid": "org-c", "email": "stored-c@example.test"},
            "4": {"organizationUuid": "org-d", "email": "stored-d@example.test"},
        }
        state = subswitchd.default_state()
        subswitchd._ensure_claude_lane_state(state)
        for slot, home in (("3", c), ("4", d)):
            identity = identities[slot]
            digest = subswitchd.account_digest(
                identity["organizationUuid"], identity["email"],
            )
            state["claudeLaneDrainedHomes"][str(home.resolve())] = {
                **identity, "digest": digest, "status": "drained",
            }
            state["claudeLaneAccounts"][digest] = {
                **identity, "digest": digest, "location": "store",
                "lastUsage": {
                    "fiveHour": {"pct": 12, "resetsAt": "2099-01-01T00:00:00Z"},
                    "sevenDay": {"pct": 23, "resetsAt": "2099-01-08T00:00:00Z"},
                },
                "lastUsageAgeSeconds": 40,
            }
            subswitchd.open_incident(
                state, "claude", slot, "account-unusable", "auth-dead",
                "legacy empty token", "cswap list --json", None, 900.0,
                _Log(), notifications_enabled=False,
            )
        payload = {
            "activeAccountNumber": 1,
            "accounts": [
                {"number": 1, "usageStatus": "ok", "usageAgeSeconds": 0,
                 "usage": {"fiveHour": {"pct": 10, "resetsAt": "2099-01-01T00:00:00Z"},
                           "sevenDay": {"pct": 10, "resetsAt": "2099-01-08T00:00:00Z"}}},
                {"number": 2, "usageStatus": "ok", "usageAgeSeconds": 0,
                 "usage": {"fiveHour": {"pct": 10, "resetsAt": "2099-01-01T00:00:00Z"},
                           "sevenDay": {"pct": 10, "resetsAt": "2099-01-08T00:00:00Z"}}},
                {"number": 3, "usageStatus": "missing", "usageAgeSeconds": 44000},
                {"number": 4, "usageStatus": "missing", "usageAgeSeconds": 44000},
            ],
        }
        for raw in payload["accounts"][:2]:
            raw["accessTokenDigest"] = subswitchd._claude_home_access_token_digest(config, str(raw["number"]))
        state["claudeTelemetry"] = {"at": 1000.0, "payload": payload}
        clock = _Clock()
        with patch.object(
            subswitchd, "_claude_home_access_token",
            side_effect=AssertionError("drained roster homes must not be probed"),
        ):
            snapshot = subswitchd.collect_claude(
                config, 1000.0, _Log(), state, telemetry=False,
                runtime_config={"probing": {"directMinIntervalSeconds": 900}},
                probe_slots=("3", "4"), clock=clock,
                lane_inventory_source=lambda: {},
            )
        subswitchd.guard_claude_identities(state, 1000.0, _Log(), config=config)
        subswitchd.scan_invisible_claude_accounts(
            config, state, snapshot, 1000.0, _Log(), notifications_enabled=False,
            runtime_config={"probing": {"directMinIntervalSeconds": 900}},
        )
        stored = {str(raw["number"]): raw for raw in payload["accounts"]}
        for slot, identity in identities.items():
            self.assertEqual("stored", stored[slot]["usageStatus"])
            self.assertEqual(identity["email"], stored[slot]["email"])
            self.assertEqual(identity["organizationUuid"], stored[slot]["organizationUuid"])
            self.assertEqual(23, stored[slot]["usage"]["sevenDay"]["pct"])
            self.assertEqual(identity["email"], state["claudeIdentities"][slot]["email"])
            incident = state["incidents"][subswitchd.incident_id(
                "claude", slot, "account-unusable",
            )]
            self.assertEqual("resolved", incident["status"])
            self.assertIn("stored-account", incident["detail"])
        self.assertFalse(state.get("claudeInvisible"))
        self.assertFalse(
            state["providers"]["claude"]["auth_dead_accounts"].get("claude"),
        )

        # Store representatives remain eligible policy inputs for a lane
        # handoff, while the enforced launch pointer remains lane A.
        saturated = subswitchd.Window(
            "fiveHour", 100.0, subswitchd.WindowKind.FIVE_HOUR,
            4_102_444_800.0,
        )
        saturated_week = subswitchd.Window(
            "sevenDay", 20.0, subswitchd.WindowKind.WEEKLY,
            4_102_444_800.0,
        )
        exchange_snapshot = subswitchd.ProviderSnapshot("claude", "1", (
            subswitchd.AccountSnapshot("1", (saturated, saturated_week), 1000.0),
            subswitchd.AccountSnapshot("2", (saturated, saturated_week), 1000.0),
            *(account for account in snapshot.accounts if account.account_id in ("3", "4")),
        ))
        policy_result = subswitchd.evaluate(
            exchange_snapshot, subswitchd.PolicyState(), subswitchd.PolicyConfig(), 1000.0,
        )
        switches = [
            item for item in policy_result.decisions
            if isinstance(item, subswitchd.SwitchDecision)
        ]
        self.assertTrue(switches, repr(policy_result))
        decision = switches[0]
        self.assertEqual("3", decision.to_account_id)

    def test_direct_scheduler_prioritizes_lanes_and_stored_candidates(self):
        """Store records share the direct cadence without probing drained homes."""

        stored_a = _home(self.root, ".claude-2.parked", "stored-a")
        stored_b = _home(self.root, ".claude-5.parked", "stored-b")
        extra = _home(self.root, ".claude-extra", "extra-token")
        config = {
            "pollSeconds": 60,
            "probing": {"directMinIntervalSeconds": 900},
            "claude": {
                "homes": [str(self.a), str(self.b), str(stored_a), str(stored_b), str(extra)],
                "lanes": [str(self.a), str(self.b)],
                "laneMode": "enforce",
            },
        }
        state = subswitchd.default_state()
        subswitchd._ensure_claude_lane_state(state)
        for slot, home in (("3", stored_a), ("4", stored_b)):
            digest = subswitchd.account_digest("store-%s" % slot, "%s@example.test" % slot)
            state["claudeLaneDrainedHomes"][str(home.resolve())] = {
                "digest": digest, "status": "drained",
            }
            state["claudeLaneAccounts"][digest] = {
                "digest": digest, "location": "store",
            }
        state["claudeTelemetry"] = {"at": 0.0, "payload": {
            "activeAccountNumber": 5,
            "accounts": [
                {"number": slot, "usageStatus": "missing"}
                for slot in range(1, 6)
            ],
        }}

        class TickClock:
            boot_id = "scheduler-test"
            process_clock_id = "scheduler-test"

            def __init__(self, wall):
                self.wall = wall

            def now_wall(self):
                return self.wall

            def now_mono(self):
                return self.wall

        observed_ticks = {slot: [] for slot in ("1", "2", "3", "4", "5")}
        stored_digests = {
            "3": state["claudeLaneDrainedHomes"][str(stored_a.resolve())]["digest"],
            "4": state["claudeLaneDrainedHomes"][str(stored_b.resolve())]["digest"],
        }
        usage = (
            subswitchd.Window("fiveHour", 10.0, subswitchd.WindowKind.FIVE_HOUR),
            subswitchd.Window("sevenDay", 20.0, subswitchd.WindowKind.WEEKLY),
        )
        for tick in range(30):
            now = float((tick + 1) * 60)
            clock = TickClock(now)
            mode, slots = subswitchd.claude_collection_mode(config, state, now, clock=clock)
            if mode == "telemetry":
                # Model the successful cache-only collection before the next tick.
                state["claudeTelemetry"]["at"] = now
            if slots:
                self.assertEqual(("1", "2", "3", "4"), slots[:4])
            for slot in slots:
                observed_ticks[slot].append(tick)
                subswitchd.record_direct_probe(
                    state, subswitchd._provider_key(
                        "claude", stored_digests.get(slot, slot),
                    ), now,
                    config, "success", usage, clock=clock,
                )
            self.assertIn(mode, ("direct", "telemetry"))

        self.assertEqual([0, 15], observed_ticks["1"])
        self.assertEqual([0, 15], observed_ticks["2"])
        self.assertEqual([0, 15], observed_ticks["3"])
        self.assertEqual([0, 15], observed_ticks["4"])
        self.assertEqual(0, state["probeCounters"]["probes_skipped_budget"])
        self.assertIn(stored_digests["3"], state["probeLedger"]["claude"])
        self.assertIn(stored_digests["4"], state["probeLedger"]["claude"])
        final_tick_at = 30.0 * 60.0
        for slot in ("1", "2"):
            self.assertLessEqual(
                final_tick_at - state["probeLedger"]["claude"][slot]["observed_at"],
                900.0,
            )
        for slot in ("3", "4"):
            self.assertLessEqual(
                final_tick_at - state["probeLedger"]["claude"][stored_digests[slot]]["observed_at"],
                960.0,
            )

    def test_three_hour_direct_cadence_keeps_lanes_and_stored_reserve_admissible(self):
        """A delayed boundary probe cannot briefly evict healthy Claude capacity."""

        stored_a = _home(self.root, ".claude-2.parked", "stored-a")
        stored_b = _home(self.root, ".claude-5.parked", "stored-b")
        config = {
            "pollSeconds": 60,
            "probing": {
                "directMinIntervalSeconds": 900,
                "observationFreshnessSeconds": 900,
            },
            "claude": {
                "homes": [str(self.a), str(self.b), str(stored_a), str(stored_b)],
                "lanes": [str(self.a), str(self.b)],
                "laneMode": "enforce",
            },
        }
        state = subswitchd.default_state()
        subswitchd._ensure_claude_lane_state(state)
        stored_digests = {}
        for slot, home in (("3", stored_a), ("4", stored_b)):
            digest = subswitchd.account_digest(
                "replay-store-%s" % slot, "store-%s@example.test" % slot,
            )
            stored_digests[slot] = digest
            state["claudeLaneDrainedHomes"][str(home.resolve())] = {
                "digest": digest, "status": "drained",
            }
            state["claudeLaneAccounts"][digest] = {
                "digest": digest, "location": "store",
            }
        state["claudeTelemetry"] = {"at": 0.0, "payload": {
            "activeAccountNumber": 1,
            "accounts": [
                {"number": slot, "usageStatus": "missing"}
                for slot in range(1, 5)
            ],
        }}

        class TickClock:
            boot_id = "freshness-replay"
            process_clock_id = "freshness-replay"

            def __init__(self, wall):
                self.wall = wall

            def now_wall(self):
                return self.wall

            def now_mono(self):
                return self.wall

        usage = (
            Window("fiveHour", 10.0, WindowKind.FIVE_HOUR, 4_102_444_800.0),
            Window("sevenDay", 20.0, WindowKind.WEEKLY, 4_103_049_600.0),
            Window("scoped:Fable", 10.0, WindowKind.WEEKLY, 4_103_049_600.0),
        )
        policy = subswitchd.policy_config(config["claude"], config, "claude")
        policy_state = subswitchd.PolicyState()
        stale_reasons = []
        reserve_sets = []
        probe_ticks = {slot: [] for slot in ("1", "2", "3", "4")}

        # First probe is at :00.  The following direct pass is delayed one
        # tick past its exact 900-second boundary, reproducing the live
        # scheduler ordering: policy sees the old reading before the delayed
        # successful pass records its replacement.
        for tick in range(1, 181):
            now = float(tick * 60 + (1 if tick >= 16 else 0))
            accounts = []
            for slot in ("1", "2", "3", "4"):
                ledger_slot = stored_digests.get(slot, slot)
                entry = state["probeLedger"]["claude"].get(ledger_slot, {})
                observed_at = entry.get("observed_at")
                accounts.append(AccountSnapshot(
                    slot, usage if observed_at is not None else tuple(), observed_at,
                    probe_succeeded_at=observed_at,
                    credential_usable=True,
                ))
            result = subswitchd.evaluate(
                ProviderSnapshot("claude", "1", tuple(accounts)), policy_state,
                policy, now,
            )
            policy_state = result.next_state
            stale_reasons.extend(
                account.unknown_reason for account in result.accounts
                if (account.unknown_reason or "").startswith("stale usage")
            )
            if tick > 1:
                reserve_sets.append(subswitchd.fable_reserve(result)[1])

            mode, slots = subswitchd.claude_collection_mode(
                config, state, now, force=True, clock=TickClock(now),
            )
            self.assertIn(mode, ("direct", "telemetry"))
            for slot in slots:
                probe_ticks[slot].append(tick)
                subswitchd.record_direct_probe(
                    state, subswitchd._provider_key(
                        "claude", stored_digests.get(slot, slot),
                    ), now, config, "success", usage, clock=TickClock(now),
                )

        self.assertEqual([], stale_reasons)
        self.assertEqual({("1", "2", "3", "4")}, set(reserve_sets))
        self.assertEqual(
            {slot: [1, 16, 31, 46, 61, 76, 91, 106, 121, 136, 151, 166]
             for slot in ("1", "2", "3", "4")},
            probe_ticks,
        )

    def test_stored_usage_uses_digest_ledger_and_is_a_handoff_target(self):
        """A store record is read directly; its drained home is never touched."""

        parked = _home(self.root, ".claude-parked", "placeholder")
        (parked / ".credentials.json").write_text(json.dumps({
            "claudeAiOauth": {"accessToken": "", "refreshToken": ""},
        }), encoding="utf-8")
        os.chmod(parked / ".credentials.json", 0o600)
        config = {
            "homes": [str(self.a), str(self.b), str(parked)],
            "lanes": [str(self.a), str(self.b)], "laneMode": "enforce",
            "directFallback": True, "planGuard": False,
        }
        digest = subswitchd.account_digest("stored-org", "stored@example.test")
        state = subswitchd.default_state()
        subswitchd._ensure_claude_lane_state(state)
        state["claudeLaneDrainedHomes"][str(parked.resolve())] = {
            "digest": digest, "email": "stored@example.test",
            "organizationUuid": "stored-org", "status": "drained",
        }
        state["claudeLaneAccounts"][digest] = {
            "digest": digest, "email": "stored@example.test",
            "organizationUuid": "stored-org", "location": "store",
        }
        store = self.config_root / "claude-store"
        store.mkdir(mode=0o700)
        record = store / (digest + ".json")
        record.write_text(json.dumps({
            "schemaVersion": 1, "digest": digest,
            "email": "stored@example.test", "organizationUuid": "stored-org",
            "claudeAiOauth": {"accessToken": "store-token", "refreshToken": "refresh"},
            "exclusiveOwnership": {
                "state": "store", "operationKind": "handoff",
                "operationId": "stored-usage", "sourceHome": str(parked),
            },
        }), encoding="utf-8")
        os.chmod(record, 0o600)
        payload = {"activeAccountNumber": 1, "accounts": [
            {"number": 1, "usageStatus": "ok", "usageAgeSeconds": 0,
             "usage": {"fiveHour": {"pct": 100, "resetsAt": "2099-01-01T00:00:00Z"},
                       "sevenDay": {"pct": 20, "resetsAt": "2099-01-08T00:00:00Z"}}},
            {"number": 2, "usageStatus": "ok", "usageAgeSeconds": 0,
             "usage": {"fiveHour": {"pct": 100, "resetsAt": "2099-01-01T00:00:00Z"},
                       "sevenDay": {"pct": 20, "resetsAt": "2099-01-08T00:00:00Z"}}},
            {"number": 3, "usageStatus": "missing", "usageAgeSeconds": 53_000},
        ]}
        for raw in payload["accounts"][:2]:
            raw["accessTokenDigest"] = subswitchd._claude_home_access_token_digest(config, str(raw["number"]))
        state["claudeTelemetry"] = {"at": 1000.0, "payload": payload}
        fresh = (
            Window("fiveHour", 0.0, WindowKind.FIVE_HOUR, 4_102_444_800.0),
            Window("sevenDay", 10.0, WindowKind.WEEKLY, 4_103_049_600.0),
            Window("scoped:Fable", 3.0, WindowKind.WEEKLY, 4_103_049_600.0),
        )
        with patch.object(
            subswitchd, "_claude_home_access_token",
            side_effect=AssertionError("drained home must not be probed"),
        ), patch.object(subswitchd, "_claude_direct_windows", return_value=fresh):
            snapshot = subswitchd.collect_claude(
                config, 1000.0, _Log(), state, telemetry=False,
                runtime_config={"probing": {"directMinIntervalSeconds": 900}},
                probe_slots=("3",), clock=_Clock(), lane_inventory_source=lambda: {},
            )

        stored = next(account for account in snapshot.accounts if account.account_id == "3")
        self.assertTrue(stored.valid_observation)
        self.assertEqual(1000.0, state["probeLedger"]["claude"][digest]["observed_at"])
        self.assertEqual("stored", payload["accounts"][2]["usageStatus"])
        self.assertEqual(0.0, payload["accounts"][2]["usageAgeSeconds"])
        result = subswitchd.evaluate(
            snapshot, subswitchd.PolicyState(), subswitchd.PolicyConfig(), 1000.0,
        )
        self.assertEqual("3", next(
            decision.to_account_id for decision in result.decisions
            if isinstance(decision, SwitchDecision)
        ))

    def test_unbound_store_record_replaces_drained_slot_and_bootstraps_digest_ledger(self):
        """Every store record is scheduled, even when a stale drained binding disagrees."""

        hi_home = _home(self.root, ".claude-hi-parked", "placeholder-hi")
        stale_home = _home(self.root, ".claude-stale-parked", "placeholder-stale")
        for home in (hi_home, stale_home):
            credentials = json.loads((home / ".credentials.json").read_text())
            credentials["claudeAiOauth"] = {"accessToken": "", "refreshToken": ""}
            (home / ".credentials.json").write_text(json.dumps(credentials))
            os.chmod(home / ".credentials.json", 0o600)
        config = {
            "pollSeconds": 60,
            "probing": {"directMinIntervalSeconds": 900},
            "claude": {
                "homes": [str(self.a), str(self.b), str(hi_home), str(stale_home)],
                "lanes": [str(self.a), str(self.b)], "laneMode": "enforce",
                "directFallback": True, "planGuard": False,
            },
        }
        state = subswitchd.default_state()
        subswitchd._ensure_claude_lane_state(state)
        identities = {
            "hi": {"organizationUuid": "hi-org", "email": "hi@example.test"},
            "admin": {"organizationUuid": "admin-org", "email": "admin@example.test"},
        }
        digests = {
            name: subswitchd.account_digest(value["organizationUuid"], value["email"])
            for name, value in identities.items()
        }
        # The live shape: hi has a real drained-store binding; the other
        # physical slot still points at a drained digest now owned by a lane.
        state["claudeLaneDrainedHomes"] = {
            str(hi_home.resolve()): {"digest": digests["hi"], **identities["hi"], "status": "drained"},
            str(stale_home.resolve()): {
                "digest": "lane-digest", "organizationUuid": "old-lane-org",
                "email": "old-lane@example.test", "status": "drained",
            },
        }
        state["claudeLaneAccounts"] = {
            digests["hi"]: {"digest": digests["hi"], **identities["hi"], "location": "store", "slot": None},
            digests["admin"]: {"digest": digests["admin"], **identities["admin"], "location": "store", "slot": None},
            "lane-digest": {"digest": "lane-digest", "location": "lane", "slot": "1"},
        }
        state["claudeIdentities"] = {"3": {"org": "hi-org", "email": "hi@example.test"}}
        store = self.config_root / "claude-store"
        store.mkdir(mode=0o700)
        for name, identity in identities.items():
            (store / (digests[name] + ".json")).write_text(json.dumps({
                "schemaVersion": 1, "digest": digests[name], **identity,
                "claudeAiOauth": {"accessToken": name + "-token", "refreshToken": name + "-refresh"},
                "exclusiveOwnership": {"state": "store", "operationKind": "handoff", "sourceHome": str(self.a)},
            }))
            os.chmod(store / (digests[name] + ".json"), 0o600)
        # hi was last successfully observed 90 minutes ago; admin has never
        # had a digest-keyed ledger entry. Both must be due now.
        state["probeLedger"]["claude"][digests["hi"]] = {
            "source": "direct", "direct_reason": "success", "observed_at": 1000.0,
            "last_usage_probe_at": 1000.0,
            "windows": [
                {"name": "fiveHour", "used_percent": 100.0, "kind": "five_hour", "resets_at": 10000.0},
                {"name": "sevenDay", "used_percent": 80.0, "kind": "weekly", "resets_at": 20000.0},
            ],
        }
        payload = {"activeAccountNumber": 1, "accounts": [
            {"number": 1, "usageStatus": "ok", "usageAgeSeconds": 0},
            {"number": 2, "usageStatus": "ok", "usageAgeSeconds": 0},
            {"number": 3, "usageStatus": "missing", "usageAgeSeconds": 5400},
            {"number": 4, "usageStatus": "missing", "usageAgeSeconds": 118320},
        ]}
        state["claudeTelemetry"] = {"at": 6400.0, "payload": payload}
        fresh = (
            Window("fiveHour", 0.0, WindowKind.FIVE_HOUR, 10100.0),
            Window("sevenDay", 10.0, WindowKind.WEEKLY, 20100.0),
            Window("scoped:Fable", 0.0, WindowKind.WEEKLY, 20100.0),
        )
        class TickClock:
            boot_id = "unbound-store"
            process_clock_id = "unbound-store"

            def now_wall(self):
                return 6400.0

            def now_mono(self):
                return 6400.0

        clock = TickClock()
        repaired = subswitchd.reconcile_claude_lane_registry(
            config["claude"], state, 6400.0,
        )
        self.assertEqual(3, repaired)
        self.assertEqual(digests["hi"], state["claudeLaneDrainedHomes"][str(hi_home.resolve())]["digest"])
        self.assertEqual(digests["admin"], state["claudeLaneDrainedHomes"][str(stale_home.resolve())]["digest"])
        self.assertEqual(3, state["operationalCounters"]["claude_registry_reconciled"])
        resolved = subswitchd._stored_claude_roster_account(config, state, "4")
        self.assertIsNotNone(resolved)
        self.assertEqual(digests["admin"], resolved["digest"])
        with patch.object(subswitchd, "_claude_direct_windows", return_value=fresh) as direct:
            mode, slots = subswitchd.claude_collection_mode(
                config, state, 6400.0, force=True, clock=clock,
            )
            self.assertEqual("direct", mode)
            self.assertTrue({"3", "4"}.issubset(slots))
            subswitchd.collect_claude(
                config["claude"], 6400.0, _Log(), state, telemetry=False,
                runtime_config=config, probe_slots=("3", "4"), clock=clock,
                lane_inventory_source=lambda: {},
            )
        self.assertEqual(2, direct.call_count)
        for slot, name in (("3", "hi"), ("4", "admin")):
            raw = payload["accounts"][int(slot) - 1]
            self.assertEqual("stored", raw["usageStatus"])
            self.assertEqual(identities[name]["email"], raw["email"])
            self.assertEqual(6400.0, state["probeLedger"]["claude"][digests[name]]["observed_at"])

    def test_lane_direct_observation_updates_roster_cache_in_the_same_tick(self):
        """A fresh lane ledger observation cannot wait for the next roster pass."""

        cache_path = self.config_root / "claude-usage-cache.json"
        cache_path.write_text(json.dumps({str(self.a.resolve()): {
            "observedAt": 1.0,
            "usage": {"fiveHour": {"pct": 99, "resetsAt": "2099-01-01T00:00:00Z"}},
        }}), encoding="utf-8")
        os.chmod(cache_path, 0o600)
        config = {
            "homes": [str(self.a), str(self.b)],
            "lanes": [str(self.a), str(self.b)],
            "laneMode": "enforce", "directFallback": True, "planGuard": False,
        }
        state = subswitchd.default_state()
        subswitchd._ensure_claude_lane_state(state)
        payload = {"activeAccountNumber": 1, "accounts": [{
            "number": 1, "usageStatus": "missing",
            "email": "lane@example.test", "organizationUuid": "lane-org",
        }]}
        state["claudeTelemetry"] = {"at": 1000.0, "payload": payload}
        fresh_usage = (
            subswitchd.Window("fiveHour", 12.0, subswitchd.WindowKind.FIVE_HOUR, 4_102_444_800.0),
            subswitchd.Window("sevenDay", 23.0, subswitchd.WindowKind.WEEKLY, 4_103_049_600.0),
        )
        response = MagicMock()
        response.read.return_value = json.dumps({"account": {
            "email": "lane@example.test", "organizationUuid": "lane-org",
        }}).encode()
        response.__enter__.return_value = response
        with patch.object(subswitchd.urllib.request, "urlopen", return_value=response), \
                patch.object(subswitchd, "_claude_direct_windows", return_value=fresh_usage):
            subswitchd.collect_claude(
                config, 1000.0, _Log(), state, telemetry=False,
                runtime_config={"probing": {"directMinIntervalSeconds": 900}},
                probe_slots=("1",), clock=_Clock(), lane_inventory_source=lambda: {},
            )

        cache = json.loads(cache_path.read_text(encoding="utf-8"))
        entry = cache[str(self.a.resolve())]
        self.assertEqual(1000.0, entry["observedAt"])
        self.assertEqual(12.0, entry["usage"]["fiveHour"]["pct"])

    def test_real_ticks_do_not_reopen_auth_dead_for_drained_roster_slots(self):
        """A late state merge cannot resurrect a stored slot's dead-auth latch."""

        parked = _home(self.root, ".claude-parked", "placeholder")
        (parked / ".credentials.json").write_text(json.dumps({
            "claudeAiOauth": {"accessToken": "", "refreshToken": ""},
        }))
        os.chmod(parked / ".credentials.json", 0o600)
        config = {
            "enforce": False, "notify": False,
            "claude": {
                "enabled": True,
                "homes": [str(self.a), str(self.b), str(parked)],
                "lanes": [str(self.a), str(self.b)], "laneMode": "enforce",
                "directFallback": False, "identityGuard": False,
                "planGuard": False,
            },
            "codex": {"enabled": False},
        }
        state = subswitchd.default_state()
        subswitchd._ensure_claude_lane_state(state)
        digest = subswitchd.account_digest("stored-org", "stored@example.test")
        state["claudeLaneDrainedHomes"][str(parked.resolve())] = {
            "digest": "lane-digest", "email": "old-lane@example.test",
            "organizationUuid": "old-lane-org", "status": "drained",
        }
        state["claudeLaneAccounts"]["lane-digest"] = {
            "digest": "lane-digest", "location": "lane", "slot": "1",
        }
        state["claudeLaneAccounts"][digest] = {
            "digest": digest, "email": "stored@example.test",
            "organizationUuid": "stored-org", "location": "store",
            "lastUsage": {
                "fiveHour": {"pct": 12, "resetsAt": "2099-01-01T00:00:00Z"},
                "sevenDay": {"pct": 23, "resetsAt": "2099-01-08T00:00:00Z"},
            },
            "lastUsageAgeSeconds": 1,
        }
        store = self.config_root / "claude-store"
        store.mkdir(mode=0o700)
        record = store / (digest + ".json")
        record.write_text(json.dumps({
            "schemaVersion": 1, "digest": digest,
            "email": "stored@example.test", "organizationUuid": "stored-org",
            "claudeAiOauth": {"accessToken": "stored-token", "refreshToken": "stored-refresh"},
            "exclusiveOwnership": {
                "state": "store", "operationKind": "handoff",
                "operationId": "stale-state", "sourceHome": str(self.a),
            },
        }), encoding="utf-8")
        os.chmod(record, 0o600)
        state["providers"]["claude"]["auth_dead_accounts"] = {"claude": {"3": True}}
        state["providers"]["claude"]["auth_dead_at"] = {"claude": {"3": 900.0}}
        incident = subswitchd.open_incident(
            state, "claude", "3", "account-unusable", "auth-dead", "legacy",
            "cswap list --json", None, 900.0, _Log(), notifications_enabled=False,
        )
        subswitchd.resolve_incident(
            state, "claude", "3", "account-unusable", 999.0, _Log(),
            notifications_enabled=False, detail="stored-account",
        )
        state_path = self.config_root / "state.json"
        log_path = self.config_root / "logs" / "subswitchd.log"
        log_path.parent.mkdir(mode=0o700)
        state_path.write_text(json.dumps(state), encoding="utf-8")
        snapshot = ProviderSnapshot("claude", "1", (
            AccountSnapshot("1", tuple(), observed_at=1000.0),
            AccountSnapshot("2", tuple(), observed_at=1000.0),
            AccountSnapshot("3", tuple(), observed_at=1000.0),
        ))
        with contextlib.ExitStack() as stack:
            for name, value in (
                ("CONFIG_ROOT", self.config_root), ("STATE_PATH", state_path),
                ("CONTROL_LOCK_PATH", self.config_root / "control.lock"),
                ("LOG_PATH", log_path),
            ):
                stack.enter_context(patch.object(subswitchd, name, value))
            stack.enter_context(patch.object(subswitchd, "scan_claude_panes", return_value=[]))
            stack.enter_context(patch.object(subswitchd, "collect_claude", return_value=snapshot))
            stack.enter_context(patch.object(subswitchd, "request_claude_expiry_refreshes", return_value=set()))
            stack.enter_context(patch.object(subswitchd, "execute_pending_claude_keepalive_refreshes", return_value=None))
            stack.enter_context(patch.object(subswitchd, "execute_inactive_claude_store_keepalives", return_value=None))
            for _ in range(3):
                subswitchd.tick(
                    config, state, False, subswitchd.Log(log_path), clock=_Clock(),
                    inventory_source=lambda: {}, notifications_enabled=False,
                    bootstrap_probes=False,
                )
        self.assertNotIn("event=OPEN incident=%s" % incident, log_path.read_text())
        self.assertEqual("resolved", state["incidents"][incident]["status"])
        self.assertIn("stored-account", state["incidents"][incident]["detail"])
        self.assertNotIn(
            "3", state["providers"]["claude"]["auth_dead_accounts"].get("claude", {}),
        )
        self.assertEqual(digest, state["claudeLaneDrainedHomes"][str(parked.resolve())]["digest"])
        self.assertEqual(0, state["operationalCounters"]["claude_drained_entry_repaired"])

    def test_real_ticks_open_a_nonstored_dead_slot_once(self):
        """The stored-slot exclusion must not suppress an actual dead account."""

        config = {
            "enforce": False, "notify": False,
            "claude": {
                "enabled": True, "homes": [str(self.a), str(self.b)],
                "lanes": [str(self.a), str(self.b)], "laneMode": "enforce",
                "directFallback": False, "identityGuard": False, "planGuard": False,
            },
            "codex": {"enabled": False},
        }
        state = subswitchd.default_state()
        state_path = self.config_root / "state.json"
        log_path = self.config_root / "logs" / "subswitchd.log"
        log_path.parent.mkdir(mode=0o700)
        state_path.write_text(json.dumps(state), encoding="utf-8")
        snapshot = ProviderSnapshot("claude", "1", (
            AccountSnapshot("1", tuple(), observed_at=1000.0),
            AccountSnapshot(
                "2", tuple(), observed_at=1000.0,
                error="credentials-empty", probe_error="credentials-empty",
                credential_usable=False,
            ),
        ))
        incident = subswitchd.incident_id("claude", "2", "account-unusable")
        with contextlib.ExitStack() as stack:
            for name, value in (
                ("CONFIG_ROOT", self.config_root), ("STATE_PATH", state_path),
                ("CONTROL_LOCK_PATH", self.config_root / "control.lock"),
                ("LOG_PATH", log_path),
            ):
                stack.enter_context(patch.object(subswitchd, name, value))
            stack.enter_context(patch.object(subswitchd, "scan_claude_panes", return_value=[]))
            stack.enter_context(patch.object(subswitchd, "collect_claude", return_value=snapshot))
            stack.enter_context(patch.object(subswitchd, "request_claude_expiry_refreshes", return_value=set()))
            stack.enter_context(patch.object(subswitchd, "execute_pending_claude_keepalive_refreshes", return_value=None))
            stack.enter_context(patch.object(subswitchd, "execute_inactive_claude_store_keepalives", return_value=None))
            for _ in range(3):
                subswitchd.tick(
                    config, state, False, subswitchd.Log(log_path), clock=_Clock(),
                    inventory_source=lambda: {}, notifications_enabled=False,
                    bootstrap_probes=False,
                )
        self.assertEqual("open", state["incidents"][incident]["status"])
        self.assertEqual(1, log_path.read_text().count("event=OPEN incident=%s" % incident))

    def test_disk_reconciliation_replaces_drifted_lane_registry_once(self):
        """Added homes, hand edits, and drained moves cannot retain slot truth."""
        added = _home(self.root, ".claude-added", "unknown-token")
        parked = _home(self.root, ".claude-parked", "placeholder")
        parked_payload = json.loads((parked / ".credentials.json").read_text())
        parked_payload["claudeAiOauth"] = {"accessToken": "", "refreshToken": ""}
        (parked / ".credentials.json").write_text(json.dumps(parked_payload))
        os.chmod(parked / ".credentials.json", 0o600)
        identities = {
            "healthy": {"organizationUuid": "org-healthy", "email": "healthy@example.test"},
            "admin": {"organizationUuid": "org-admin", "email": "admin@example.test"},
            "hi": {"organizationUuid": "org-hi", "email": "hi@example.test"},
        }
        for home, token in ((self.a, "healthy-token"), (self.b, "admin-token")):
            payload = json.loads((home / ".credentials.json").read_text())
            payload["claudeAiOauth"].update({"accessToken": token, "refreshToken": token + "-refresh"})
            (home / ".credentials.json").write_text(json.dumps(payload))
            os.chmod(home / ".credentials.json", 0o600)
        digests = {name: subswitchd.account_digest(value["organizationUuid"], value["email"]) for name, value in identities.items()}
        state = subswitchd.default_state()
        subswitchd._ensure_claude_lane_state(state)
        state["claudeLaneVerifiedProfiles"] = {
            "old-healthy": {**identities["healthy"], "digest": digests["healthy"],
                              "accessTokenDigest": hashlib.sha256(b"healthy-token").hexdigest()},
            "old-admin": {**identities["admin"], "digest": digests["admin"],
                            "accessTokenDigest": hashlib.sha256(b"admin-token").hexdigest()},
        }
        # Tonight's shape: hi is still labeled lane, the drained mapping names
        # the healthy credential now in a lane, and added slot 1 has no proof.
        state["claudeLaneBindings"] = {str(self.a): {**identities["hi"], "digest": digests["hi"]}}
        state["claudeLaneAccounts"] = {digests["hi"]: {**identities["hi"], "location": "lane", "slot": "2"}}
        state["claudeLaneDrainedHomes"] = {str(parked): {**identities["healthy"], "digest": digests["healthy"], "status": "drained"}}
        state["probeLedger"]["claude"]["2"] = {
            "cache_identity": subswitchd._identity_digest(subswitchd._claude_usage_identity(identities["hi"]["organizationUuid"], identities["hi"]["email"])),
            "source": "direct", "direct_reason": "success", "observed_at": 900.0,
            "windows": [{"name": "fiveHour", "used_percent": 100.0, "kind": "five_hour", "resets_at": 9_999.0}],
        }
        store = self.config_root / "claude-store"
        store.mkdir(mode=0o700)
        (store / (digests["hi"] + ".json")).write_text(json.dumps({
            "schemaVersion": 1, "digest": digests["hi"], **identities["hi"],
            "claudeAiOauth": {"accessToken": "hi-token", "refreshToken": "hi-refresh"},
            "exclusiveOwnership": {"state": "store", "sourceHome": str(parked)},
        }))
        os.chmod(store / (digests["hi"] + ".json"), 0o600)
        config = {"homes": [str(added), str(self.a), str(self.b), str(parked)],
                  "lanes": [str(self.a), str(self.b)], "laneMode": "enforce"}
        self.assertEqual(3, subswitchd.reconcile_claude_lane_registry(config, state, 1000.0, _Log()))
        self.assertEqual(digests["healthy"], state["claudeLaneBindings"][str(self.a)]["digest"])
        self.assertEqual(digests["admin"], state["claudeLaneBindings"][str(self.b)]["digest"])
        self.assertEqual("store", state["claudeLaneAccounts"][digests["hi"]]["location"])
        self.assertEqual(digests["hi"], state["claudeLaneDrainedHomes"][str(parked)]["digest"])
        self.assertNotIn("1", state["claudeIdentities"])
        self.assertEqual((), subswitchd._ledger_windows(state["probeLedger"]["claude"]["2"]))
        self.assertEqual(0, subswitchd.reconcile_claude_lane_registry(config, state, 1000.0, _Log()))
        self.assertEqual(3, state["operationalCounters"]["claude_registry_reconciled"])

    def test_duplicate_store_record_for_live_lane_never_claims_a_drained_home(self):
        parked = _home(self.root, ".claude-parked", "placeholder")
        (parked / ".credentials.json").write_text(json.dumps({
            "claudeAiOauth": {"accessToken": "", "refreshToken": ""},
        }))
        os.chmod(parked / ".credentials.json", 0o600)
        identity = {"organizationUuid": "live-org", "email": "live@example.test"}
        digest = subswitchd.account_digest(identity["organizationUuid"], identity["email"])
        state = subswitchd.default_state()
        subswitchd._ensure_claude_lane_state(state)
        state["claudeLaneVerifiedProfiles"] = {"1": {
            **identity, "digest": digest,
            "accessTokenDigest": hashlib.sha256(b"a-token").hexdigest(),
        }}
        store = self.config_root / "claude-store"
        store.mkdir(mode=0o700)
        record = store / (digest + ".json")
        record.write_text(json.dumps({
            "schemaVersion": 1, "digest": digest, **identity,
            "claudeAiOauth": {"accessToken": "a-token", "refreshToken": "a-refresh"},
            "exclusiveOwnership": {"state": "store", "sourceHome": str(parked)},
        }))
        os.chmod(record, 0o600)
        config = {"homes": [str(self.a), str(self.b), str(parked)],
                  "lanes": [str(self.a), str(self.b)], "laneMode": "enforce"}
        subswitchd.reconcile_claude_lane_registry(config, state, 1000.0, _Log())
        self.assertEqual("lane", state["claudeLaneAccounts"][digest]["location"])
        self.assertFalse(any(
            entry.get("digest") == digest
            for entry in state["claudeLaneDrainedHomes"].values()
        ))



    def test_reconciliation_assigns_unrepresented_store_records_stably(self):
        """Both reconciliation call sites converge on the same drained registry."""
        parked = [
            _home(self.root, ".claude-%s" % slot, "placeholder-%s" % slot)
            for slot in (2, 6, 7)
        ]
        for home in parked:
            (home / ".credentials.json").write_text(json.dumps({
                "claudeAiOauth": {"accessToken": "", "refreshToken": ""},
            }))
            os.chmod(home / ".credentials.json", 0o600)
        identities = [
            {"organizationUuid": "org-%s" % name, "email": "%s@example.test" % name}
            for name in ("former-teammate", "gus", "admin")
        ]
        digests = [subswitchd.account_digest(item["organizationUuid"], item["email"])
                   for item in identities]
        store = self.config_root / "claude-store"
        store.mkdir(mode=0o700)
        for digest, identity in zip(reversed(digests), reversed(identities)):
            path = store / (digest + ".json")
            path.write_text(json.dumps({
                "schemaVersion": 1, "digest": digest, **identity,
                "claudeAiOauth": {"accessToken": digest, "refreshToken": digest + "-r"},
                "exclusiveOwnership": {"state": "store", "sourceHome": str(self.a)},
            }))
            os.chmod(path, 0o600)
        config = {"homes": [str(self.a), str(self.b)] + [str(home) for home in parked],
                  "lanes": [str(self.a), str(self.b)], "laneMode": "enforce"}
        state = subswitchd.default_state()
        class CapturingLog:
            def __init__(self):
                self.lines = []

            def write(self, line, *_args, **_kwargs):
                self.lines.append(line)

        log = CapturingLog()
        self.assertGreater(subswitchd.reconcile_claude_lane_registry(config, state, 1000.0, log), 0)
        expected = [
            sorted(digests),
            [state["claudeLaneDrainedHomes"][str(home.resolve())]["digest"]
             for home in sorted(parked)],
        ]
        self.assertEqual(*expected)
        # This mirrors a daemon restart on the described stable placement:
        # historical counter/log state is irrelevant to a no-op registry pass.
        state["operationalCounters"]["claude_registry_reconciled"] = 0
        log.lines.clear()
        for _ in range(10):
            # These are the pre-collection and locked-decision call sites.
            self.assertEqual(0, subswitchd.reconcile_claude_lane_registry(config, state, 1001.0, log))
            self.assertEqual(0, subswitchd.reconcile_claude_lane_registry(config, state, 1001.0, log))
        self.assertEqual(0, state["operationalCounters"]["claude_registry_reconciled"])
        self.assertEqual([], log.lines)
        permuted = subswitchd.default_state()
        permuted_config = dict(config, homes=[str(self.a), str(self.b)] + [
            str(home) for home in reversed(parked)
        ])
        subswitchd.reconcile_claude_lane_registry(permuted_config, permuted, 1000.0, _Log())
        self.assertEqual(
            state["claudeLaneDrainedHomes"], permuted["claudeLaneDrainedHomes"],
        )



    def test_2041_candidate_set_selects_only_identity_healthy_target(self):
        """hi/admin/gus are excluded by their own usage, never old slot labels."""
        def account(slot, five, weekly, fable=None):
            windows = [Window("fiveHour", five, WindowKind.FIVE_HOUR, 9_999.0),
                       Window("sevenDay", weekly, WindowKind.WEEKLY, 9_999.0)]
            if fable is not None:
                windows.append(Window("scoped:Fable", fable, WindowKind.WEEKLY, 9_999.0))
            return AccountSnapshot(str(slot), tuple(windows), observed_at=1000.0,
                                   probe_succeeded_at=1000.0, probe_allowed=True)
        config = subswitchd.PolicyConfig(fable_exchange_threshold=95.0)
        pressured = ProviderSnapshot("claude", "1", (
            account(1, 98.0, 10.0, 10.0),  # current lane
            account(2, 100.0, 10.0, 10.0), # hi, session wall
            account(3, 1.0, 10.0, 96.0),   # admin, Fable wall
            account(4, 1.0, 100.0, 10.0),  # gus, weekly wall
            account(5, 1.0, 1.0, 1.0),     # formerly absent healthy identity
        ))
        result = subswitchd.evaluate(pressured, subswitchd.PolicyState(), config, 1000.0)
        switch = next(item for item in result.decisions if isinstance(item, SwitchDecision))
        self.assertEqual("5", switch.to_account_id)
        no_healthy = ProviderSnapshot("claude", "1", pressured.accounts[:-1])
        rejected = subswitchd.evaluate(no_healthy, subswitchd.PolicyState(), config, 1000.0)
        self.assertTrue(any(
            isinstance(item, subswitchd.NoneDecision) and "no Fable-headroom target" in item.reason
            for item in rejected.decisions
        ))


    def test_fable_pressure_without_a_headroom_target_keeps_lane_and_opens_reserve_incident(self):
        snapshot = ProviderSnapshot("claude", "gus", (
            AccountSnapshot("gus", (
                Window("fiveHour", 98.0, WindowKind.FIVE_HOUR),
                Window("sevenDay", 90.0, WindowKind.WEEKLY),
                Window("scoped:Fable", 41.0, WindowKind.WEEKLY),
            ), observed_at=1000.0),
            AccountSnapshot("admin", (
                Window("fiveHour", 10.0, WindowKind.FIVE_HOUR),
                Window("sevenDay", 85.0, WindowKind.WEEKLY),
                Window("scoped:Fable", 96.0, WindowKind.WEEKLY),
            ), observed_at=1000.0),
            AccountSnapshot("hi", (
                Window("fiveHour", 10.0, WindowKind.FIVE_HOUR),
                Window("sevenDay", 85.0, WindowKind.WEEKLY),
                Window("scoped:Fable", 100.0, WindowKind.WEEKLY),
            ), observed_at=1000.0),
        ))
        config = subswitchd.PolicyConfig(fable_exchange_threshold=95.0)
        result = subswitchd.evaluate(snapshot, subswitchd.PolicyState(), config, 1000.0)
        self.assertFalse(any(isinstance(item, SwitchDecision) for item in result.decisions))
        state = subswitchd.default_state()
        log = subswitchd.Log(self.config_root / "fable-reserve.log")
        subswitchd.evaluate_fable_reserve_incident(
            state, result, config, 1000.0, log, False,
        )
        incident = state["incidents"][subswitchd.incident_id("claude", "fleet", "fable-reserve")]
        self.assertEqual("open", incident["status"])
        self.assertIn("no Fable-headroom handoff target", incident["detail"])


class DurableRegistryPersistenceTests(unittest.TestCase):
    def test_newer_snapshot_retains_unchanged_old_entries_and_overrides_stale_placement(self):
        for prior in ({}, {'home': {'digest': 'obsolete', 'at': 8}}):
            memory = {'claudeLaneRegistrySnapshot': {'at': 10}, 'claudeLaneBindings': prior}
            disk = {'claudeLaneRegistrySnapshot': {'at': 20},
                    'claudeLaneBindings': {'home': {'digest': 'current', 'credentialChangedAt': 5}}}
            with patch.object(subswitchd, '_has_control_lock', return_value=True):
                subswitchd._merge_late_control_state(memory, object(), disk)
            self.assertEqual(disk['claudeLaneBindings'], memory['claudeLaneBindings'])

    def test_restart_retains_waits_and_snapshot(self):
        saved = {'claudeQuotaWaits': {'%1': {'observedAt': 12}},
                 'claudeLaneRegistrySnapshot': {'at': 20}}
        loaded = subswitchd.merge_state(saved)
        for key in saved:
            self.assertEqual(saved[key], loaded[key])

    def test_snapshot_clock_and_removed_bindings_survive_late_writers(self):
        for newer_memory in (True, False):
            with self.subTest(newer_memory=newer_memory):
                old = {'claudeLaneRegistrySnapshot': {'at': 10},
                       'claudeLaneBindings': {'removed': {'at': 5}}}
                fresh = {'claudeLaneRegistrySnapshot': {'at': 20}, 'claudeLaneBindings': {}}
                memory, disk = (fresh, old) if newer_memory else (old, fresh)
                with patch.object(subswitchd, '_has_control_lock', return_value=True):
                    subswitchd._merge_late_control_state(memory, object(), disk)
                self.assertEqual({'at': 20}, memory['claudeLaneRegistrySnapshot'])
                self.assertNotIn('removed', memory['claudeLaneBindings'])


class _Log:
    def write(self, *_args, **_kwargs):
        pass


if __name__ == "__main__":
    unittest.main()
