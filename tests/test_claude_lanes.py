#!/usr/bin/env python3
"""Offline contracts for the exact production Claude lane state machine."""

import copy
import hashlib
import importlib
import json
import os
import random
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


REPO_ROOT = Path(__file__).resolve().parents[1]
DAEMON_DIR = REPO_ROOT / "daemon"
if str(DAEMON_DIR) not in sys.path:
    sys.path.insert(0, str(DAEMON_DIR))

import claude_lanes  # noqa: E402
from claude_lanes import (  # noqa: E402
    EmptyOAuthRecord,
    HandoffStep,
    InjectedCrash,
    InvalidCredential,
    LaneJournalPending,
    LaneError,
    LaneManager,
    LandingMismatch,
    LiveHomeMigrationRefused,
    StoreWriteConflict,
    account_digest,
    configured_lanes,
    read_lane_credential,
    read_store_record,
    refresh_stored_account,
)


def identity(index):
    return {
        "organizationUuid": "org-%d" % index,
        "email": "account-%d@example.test" % index,
    }


IDENTITIES = tuple(identity(index) for index in range(4))
DIGESTS = tuple(
    account_digest(value["organizationUuid"], value["email"])
    for value in IDENTITIES
)


def oauth(index, *, empty=False, generation=0):
    digest = DIGESTS[index]
    suffix = "%s:%d" % (digest, generation)
    return {
        "accessToken": "access:" + suffix if not empty else "",
        "refreshToken": "refresh:" + suffix if not empty else "",
        "expiresAt": 4_102_444_800_000,
    }


def credential(index, *, empty=False):
    return {
        "claudeAiOauth": oauth(index, empty=empty),
        "mcpOAuth": {"fixture": {"token": "home-scoped-mcp"}},
        "theme": "home-scoped",
    }


class LaneFixture(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        self.config_root = root / "config"
        self.config_root.mkdir(mode=0o700)
        self.lanes = (root / ".claude-4", root / ".claude-5")
        for index, home in enumerate(self.lanes):
            home.mkdir(mode=0o700)
            path = home / ".credentials.json"
            path.write_text(json.dumps(credential(index)), encoding="utf-8")
            os.chmod(path, 0o600)
        self.state = {
            "operationalCounters": {},
            "claudeLaneBindings": {
                str(home): {**IDENTITIES[index], "digest": DIGESTS[index]}
                for index, home in enumerate(self.lanes)
            },
            "claudePanes": {},
            "claudeLaneAccounts": {
                DIGESTS[index]: {
                    **IDENTITIES[index], "digest": DIGESTS[index],
                    "location": "lane", "home": str(home),
                    "slot": str(index + 1),
                }
                for index, home in enumerate(self.lanes)
            },
        }
        self.manager = self.make_manager()
        self.seed_store(2)
        self.seed_store(3)
        self.previous_counters = {}
        self.conflict_generation = 10

    def make_manager(
        self, *, crash_before=None, hook=None, verifier=None,
        persist_state=None, migration_source_validator=None,
        after_locked_migration_inventory=None,
    ):
        def verify(access_token, _slot, _control_handle=None):
            if verifier is not None:
                return verifier(access_token)
            for index, digest in enumerate(DIGESTS):
                if access_token.startswith("access:%s:" % digest):
                    return IDENTITIES[index]
            return None

        kwargs = {
            "now": lambda: 1_000.0,
            "crash_before": crash_before,
            "before_store_replace": hook,
            "migration_source_validator": (
                migration_source_validator or (lambda _home: None)
            ),
            "after_locked_migration_inventory": after_locked_migration_inventory,
        }
        if persist_state is not None:
            kwargs["persist_state"] = persist_state
        return LaneManager(self.config_root, self.state, verify, **kwargs)

    def seed_store(self, index, *, empty=False, generation=0):
        self.manager.store_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.manager.store_dir, 0o700)
        source_home = Path(self.temporary.name) / (".drained-%s" % index)
        source_home.mkdir(mode=0o700, exist_ok=True)
        source_credential = source_home / ".credentials.json"
        if not source_credential.exists():
            source_credential.write_text(
                json.dumps(credential(index, empty=True)), encoding="utf-8",
            )
            os.chmod(source_credential, 0o600)
        path = self.manager.store_path(DIGESTS[index])
        path.write_text(json.dumps({
            "schemaVersion": 1,
            "digest": DIGESTS[index],
            **IDENTITIES[index],
            "claudeAiOauth": oauth(index, empty=empty, generation=generation),
            "exclusiveOwnership": {
                "state": "store", "operationKind": "migrate",
                "operationId": "fixture-migrate-%s" % index,
                "sourceHome": str(source_home),
            },
        }), encoding="utf-8")
        os.chmod(path, 0o600)
        self.state.setdefault("claudeLaneAccounts", {})[DIGESTS[index]] = {
            **IDENTITIES[index], "digest": DIGESTS[index],
            "location": "store",
        }
        self.state.setdefault("claudeLaneDrainedHomes", {})[str(source_home)] = {
            **IDENTITIES[index], "digest": DIGESTS[index],
            "status": "drained", "operationId": "fixture-migrate-%s" % index,
            "at": 1_000.0,
        }

    def live_digest(self, home):
        refresh = read_lane_credential(home)["claudeAiOauth"]["refreshToken"]
        return refresh.split(":", 2)[1]

    def store_digests(self):
        if not self.manager.store_dir.exists():
            return set()
        return {path.stem for path in self.manager.store_dir.glob("*.json")}

    def assert_invariants(self):
        live = {self.live_digest(home) for home in self.lanes}
        self.assertEqual(2, len(live))
        stored = self.store_digests()
        self.assertFalse(live.intersection(stored))
        self.assertEqual(set(DIGESTS), live.union(stored))
        self.assertFalse(
            self.manager.journal_path.exists(),
            self.manager.journal_path.read_text(encoding="utf-8")
            if self.manager.journal_path.exists() else "",
        )
        for home in self.lanes:
            payload = read_lane_credential(home)
            self.assertTrue(payload["claudeAiOauth"]["accessToken"])
            self.assertTrue(payload["claudeAiOauth"]["refreshToken"])
            self.assertEqual("home-scoped-mcp", payload["mcpOAuth"]["fixture"]["token"])
            self.assertEqual("home-scoped", payload["theme"])
        counters = self.state["operationalCounters"]
        for name, value in counters.items():
            self.assertGreaterEqual(value, self.previous_counters.get(name, 0), name)
        self.previous_counters = copy.deepcopy(counters)

    def assert_journaled_transient_is_bounded(self):
        journal_text = self.manager.journal_path.read_text(encoding="utf-8")
        self.assertNotIn("accessToken", journal_text)
        self.assertNotIn("refreshToken", journal_text)
        journal = json.loads(journal_text)
        self.assertIn(journal["phase"], {phase.value for phase in HandoffStep})
        live = {self.live_digest(home) for home in self.lanes}
        overlap = live.intersection(self.store_digests())
        self.assertLessEqual(
            overlap, {journal["fromDigest"], journal["toDigest"]}
        )
        for home in self.lanes:
            self.assertTrue(read_lane_credential(home)["claudeAiOauth"]["refreshToken"])

    def handoff_to_random_inactive(self, rng, crash_before=None):
        target = rng.choice(sorted(self.store_digests()))
        lane = rng.randrange(2)
        binding = self.state["claudeLaneBindings"][str(self.lanes[lane])]
        manager = self.make_manager(crash_before=crash_before)
        return manager.handoff(
            self.lanes[lane], binding, target, "seeded", str(lane + 1),
        )

    def resync_bindings(self):
        for home in self.lanes:
            digest = self.live_digest(home)
            index = DIGESTS.index(digest)
            self.state["claudeLaneBindings"][str(home)] = {
                **IDENTITIES[index], "digest": digest,
            }






class PolicyModePaneAndKeepaliveTests(LaneFixture):
    def test_daemon_never_opens_claude_refresh_locks_as_files(self):
        sources = "\n".join(path.read_text(encoding="utf-8") for path in DAEMON_DIR.glob("*.py"))
        self.assertNotRegex(
            sources,
            re.compile(r"(?:os\.)?open\([^\n]*(?:oauth_refresh|credentials\.json\.lock)"),
        )
        self.assertNotIn("fcntl", (DAEMON_DIR / "claude_lanes.py").read_text())

    def test_pending_old_journal_refuses_store_keepalive(self):
        self.manager.journal_path.write_text('{"kind":"handoff","operationId":"old"}')
        before = self.manager.journal_path.read_bytes()
        with self.assertRaises(LaneJournalPending):
            refresh_stored_account(self.manager, DIGESTS[3], lambda *_args: 0)
        self.assertEqual(before, self.manager.journal_path.read_bytes())

    def _non_lane_home(self, index=2):
        home = Path(self.temporary.name) / (".claude-nonlane-%s" % index)
        home.mkdir(mode=0o700)
        path = home / ".credentials.json"
        path.write_text(json.dumps(credential(index)), encoding="utf-8")
        os.chmod(path, 0o600)
        return home














    def test_keepalive_recovery_does_not_credit_a_foreign_store_write(self):
        durable = copy.deepcopy(self.state)
        crashing = self.make_manager(crash_before="post-keepalive-write")

        def runner(home, _environment):
            payload = read_lane_credential(home)
            payload["claudeAiOauth"] = oauth(2, generation=9)
            path = home / ".credentials.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            os.chmod(path, 0o600)
            return 0

        with self.assertRaises(InjectedCrash):
            refresh_stored_account(crashing, DIGESTS[2], runner)
        self.seed_store(2, generation=10)
        self.state = durable
        self.assertTrue(self.make_manager().recover())
        self.assertEqual(0, self.state["operationalCounters"]["claude_store_refreshes"])




    def _lock_paths(self, home):
        credential = home / ".credentials.json"
        return (
            home / ".oauth_refresh.lock",
            Path(str(credential.resolve()) + ".lock"),
        )










    def test_inactive_keepalive_uses_private_home_and_writes_back(self):
        target = DIGESTS[2]
        calls = []

        def runner(home, environment):
            calls.append((home, dict(environment)))
            self.assertNotIn(home, self.lanes)
            payload = read_lane_credential(home)
            payload["claudeAiOauth"] = oauth(2, generation=1)
            path = home / ".credentials.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            os.chmod(path, 0o600)
            return 0

        self.assertTrue(refresh_stored_account(self.manager, target, runner))
        refreshed = read_store_record(self.manager.store_path(target), target)
        self.assertTrue(refreshed["claudeAiOauth"]["refreshToken"].endswith(":1"))
        self.assertEqual(str(calls[0][0]), calls[0][1]["CLAUDE_CONFIG_DIR"])
        self.assertEqual(1, self.state["operationalCounters"]["claude_store_refreshes"])
        self.assert_invariants()

    def test_keepalive_writeback_is_journaled_and_persisted_before_clear(self):
        observed = []

        def persist(_state):
            journal = json.loads(self.manager.journal_path.read_text(encoding="utf-8"))
            observed.append(journal["phase"])

        self.manager = self.make_manager(persist_state=persist)

        def runner(home, _environment):
            payload = read_lane_credential(home)
            payload["claudeAiOauth"] = oauth(2, generation=7)
            path = home / ".credentials.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            os.chmod(path, 0o600)
            return 0

        self.assertTrue(refresh_stored_account(self.manager, DIGESTS[2], runner))
        self.assertIn("persistence", observed)
        self.assertFalse(self.manager.journal_path.exists())
        self.assertEqual(1, self.state["operationalCounters"]["claude_store_refreshes"])

    def test_keepalive_crash_after_writeback_recovers_counter_once(self):
        durable_state = copy.deepcopy(self.state)

        def persist(next_state):
            durable_state.clear()
            durable_state.update(copy.deepcopy(next_state))

        self.manager = self.make_manager(
            crash_before="post-keepalive-write", persist_state=persist,
        )

        def runner(home, _environment):
            payload = read_lane_credential(home)
            payload["claudeAiOauth"] = oauth(2, generation=9)
            path = home / ".credentials.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            os.chmod(path, 0o600)
            return 0

        with self.assertRaises(InjectedCrash):
            refresh_stored_account(self.manager, DIGESTS[2], runner)
        self.assertTrue(self.manager.journal_path.exists())
        self.state = copy.deepcopy(durable_state)
        recovered = self.make_manager(persist_state=persist)
        self.assertTrue(recovered.recover())
        self.assertEqual(1, self.state["operationalCounters"]["claude_store_refreshes"])
        self.assertFalse(recovered.journal_path.exists())

    def test_store_unlink_fsyncs_parent_directory(self):
        path = self.manager.store_path(DIGESTS[2])
        fsyncs = []
        original_fsync = claude_lanes.os.fsync

        def observed_fsync(descriptor):
            fsyncs.append(descriptor)
            return original_fsync(descriptor)

        with patch.object(claude_lanes.os, "fsync", side_effect=observed_fsync):
            self.assertTrue(claude_lanes._durable_unlink(path))
        self.assertFalse(path.exists())
        self.assertEqual(1, len(fsyncs))


class CredentialConfigAndModeTests(LaneFixture):
    def test_digest_uses_org_and_normalized_email_not_tokens(self):
        first = account_digest("org", "User@Example.Test")
        second = account_digest("org", "user@example.test")
        self.assertEqual(first, second)
        self.assertEqual(64, len(first))
        self.assertNotEqual(first, account_digest("other", "user@example.test"))

    def test_store_and_live_modes_are_enforced(self):
        path = self.manager.store_path(DIGESTS[2])
        os.chmod(path, 0o644)
        with self.assertRaises(InvalidCredential):
            read_store_record(path, DIGESTS[2])


class DaemonCollectorPolicyIntegrationTests(LaneFixture):
    def setUp(self):
        super().setUp()
        previous_subswitchd = sys.modules.get("subswitchd")
        sys.modules.pop("subswitchd", None)
        def restore_subswitchd_module():
            sys.modules.pop("subswitchd", None)
            if previous_subswitchd is not None:
                sys.modules["subswitchd"] = previous_subswitchd
        self.addCleanup(restore_subswitchd_module)
        self.environment = patch.dict(
            os.environ, {"SUBSWITCH_CONFIG_HOME": str(self.config_root)}
        )
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.daemon = importlib.import_module("subswitchd")
        self.log = self.daemon.Log(self.config_root / "lane-test.log")


    def test_collector_binding_overrides_stale_home_identity_with_digest_tag(self):
        config = {
            "homes": [str(self.lanes[0]), str(self.lanes[1])],
            "lanes": [str(self.lanes[0]), str(self.lanes[1])],
            "laneMode": "enforce",
        }
        state = self.daemon.default_state()
        state["claudeLaneBindings"] = copy.deepcopy(
            self.state["claudeLaneBindings"]
        )
        payload = {"accounts": [{
            "number": 1, "email": "stale@example.test",
            "organizationUuid": "stale-org",
        }]}
        self.daemon._sync_claude_lane_bindings(config, state, payload, 1_000.0)
        self.assertEqual(IDENTITIES[0]["email"], payload["accounts"][0]["email"])
        self.assertEqual(
            DIGESTS[0], state["claudeLaneAccounts"][DIGESTS[0]]["digest"]
        )


if __name__ == "__main__":
    unittest.main()
