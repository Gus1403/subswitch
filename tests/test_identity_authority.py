#!/usr/bin/env python3
"""Regression coverage for Claude credential identity authority.

Every case uses a temporary Claude home and the suite-wide network guard.  The
only provider double is ``urlopen`` at the HTTP boundary; collection and the
ledger code under test are real.
"""

import contextlib
import hashlib
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
DAEMON_DIR = ROOT / "daemon"
if str(DAEMON_DIR) not in sys.path:
    sys.path.insert(0, str(DAEMON_DIR))


def _load_daemon():
    source = os.environ.get("SUBSWITCHD_MODULE_PATH")
    if not source:
        import subswitchd
        return subswitchd
    name = "identity_authority_subswitchd_%s" % hashlib.sha256(
        source.encode("utf-8")
    ).hexdigest()
    spec = importlib.util.spec_from_file_location(name, source)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


daemon = _load_daemon()


class _Response:
    def __init__(self, payload):
        self.payload = json.dumps(payload).encode("utf-8")

    def read(self):
        return self.payload

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class _Clock:
    boot_id = "identity-authority"
    process_clock_id = "identity-authority"

    def __init__(self, now):
        self.now = now

    def now_wall(self):
        return self.now

    def now_mono(self):
        return self.now


class _Log:
    def __init__(self):
        self.lines = []

    def write(self, text, *_args, **_kwargs):
        self.lines.append(text)


class IdentityAuthorityTests(unittest.TestCase):
    NOW = 1_800_000_000.0

    def setUp(self):
        # The network guard resolves the selected module by its canonical name,
        # including when reproducing this exact test against an exported base.
        module_patch = patch.dict(sys.modules, {"subswitchd": daemon})
        module_patch.start()
        self.addCleanup(module_patch.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config_root = self.root / "config"
        self.config_root.mkdir(mode=0o700)
        self.home = self._home(".claude-1", "token-x")
        self.other = self._home(".claude-2", "token-y")
        self.config = {
            "enforce": False, "notify": False, "codex": {"enabled": False},
            "claude": {
                "homes": [str(self.home), str(self.other)],
                "lanes": [str(self.home), str(self.other)],
                "laneMode": "enforce", "directFallback": True,
                "staleRefreshSeconds": 0, "planGuard": False,
                "identityGuard": True, "enabled": True,
            },
            "probing": {"directMinIntervalSeconds": 60},
        }
        self.paths = patch.multiple(
            daemon, CONFIG_ROOT=self.config_root,
            STATE_PATH=self.config_root / "state.json",
            CONTROL_LOCK_PATH=self.config_root / "control.lock",
            LOG_PATH=self.config_root / "subswitchd.log",
        )
        self.paths.start()
        self.addCleanup(self.paths.stop)
        self.env = patch.dict(os.environ, {"HOME": str(self.root),
            "SUBSWITCH_CONFIG_HOME": str(self.config_root), "CONFIG_ROOT": str(self.config_root)})
        self.env.start()
        self.addCleanup(self.env.stop)
        daemon._CLAUDE_PROFILE_CACHE.clear()
        daemon._CLAUDE_UNREACHABLE.clear()
        self.transport_calls = []

    def _home(self, name, token):
        home = self.root / name
        home.mkdir(mode=0o700)
        credential = home / ".credentials.json"
        credential.write_text(json.dumps({"claudeAiOauth": {
            "accessToken": token, "refreshToken": "refresh-" + token,
            "expiresAt": int((self.NOW + 3600) * 1000),
        }}), encoding="utf-8")
        credential.chmod(0o600)
        return home

    @staticmethod
    def _profile(email, organization):
        return {"account": {"email": email, "organizationUuid": organization},
                "organization": {"uuid": organization}}

    @staticmethod
    def _usage(pct=12):
        return {"five_hour": {"utilization": pct, "resets_at": "2030-01-01T00:00:00Z"},
                "seven_day": {"utilization": pct, "resets_at": "2030-01-08T00:00:00Z"}}

    def _collect(self, state, roster, responses, now=None, slots=("1",)):
        now = self.NOW if now is None else now
        state["claudeTelemetry"] = {"at": now, "payload": roster}
        log = _Log()

        def transport(request, timeout=10):
            del timeout
            url = request.full_url
            self.transport_calls.append(url)
            return _Response(responses["profile"] if url.endswith("/profile") else responses["usage"])

        with patch.object(daemon.urllib.request, "urlopen", side_effect=transport):
            snapshot = daemon.collect_claude(
                self.config["claude"], now, log, state, telemetry=False,
                runtime_config=self.config, force_probes=True, probe_slots=slots,
                clock=_Clock(now),
            )
        return snapshot, log

    def _roster(self):
        return {"activeAccountNumber": 1, "accounts": [
            {"number": n, "email": "stale@example.test", "organizationUuid": "stale-org",
             "usageStatus": "unavailable", "usageAgeSeconds": 901} for n in (1, 2)]}

    def _tick(self, state, now=None, roster=None):
        now = self.NOW if now is None else now
        roster = self._roster() if roster is None else roster
        state["claudeTelemetry"] = {"at": now, "payload": roster}
        daemon.STATE_PATH.write_text(json.dumps(state))
        (self.config_root / "claude-current").write_text(str(self.home) + "\n")
        calls = []
        def transport(request, timeout=10):
            token = request.get_header("Authorization").split()[-1]
            calls.append((token, request.full_url))
            if request.full_url.endswith("/profile"):
                return _Response(self._profile(token + "@example.test", "org-" + token))
            return _Response(self._usage())
        def executable(arguments, **kwargs):
            if ("list" in arguments or "roster" in arguments) and "--json" in arguments:
                return 0, json.dumps(roster), ""
            return 0, "", ""
        log = _Log()
        with patch.object(daemon.urllib.request, "urlopen", side_effect=transport), \
             patch.object(daemon, "run_command", side_effect=executable):
            daemon.tick(self.config, state, False, log, force_probes=False,
                        clock=_Clock(now), inventory_source=lambda: {},
                        notifications_enabled=False, bootstrap_probes=True)
        self.assertTrue((self.config_root / "control.lock").exists())
        return json.loads(daemon.STATE_PATH.read_text()), log, calls

    def test_seeded_block_is_cleared_by_actual_profile_and_usage_tick(self):
        state = daemon.default_state()
        digest = hashlib.sha256(b"token-x").hexdigest()
        state["probeLedger"]["claude"]["1"] = {
            "blocked_access_token_digest": digest,
            "blocked_access_token_identity": "org-token-x|token-x@example.test",
            "blocked_access_token_reason": "HTTP 401",
            "blocked_access_token_at": self.NOW - 1,
            "call_outcomes": {"identity": {"reason": "success"}},
        }
        persisted, log, calls = self._tick(state)
        entry = persisted["probeLedger"]["claude"]["1"]
        self.assertNotIn("blocked_access_token_digest", entry)
        self.assertIsNotNone(entry.get("observed_at"))
        self.assertEqual("1", persisted["snapshots"]["claude"]["active_account_id"])
        self.assertEqual("1", persisted["providers"]["claude"]["unknown_active_accounts"]["claude"])
        self.assertEqual(0, persisted["providers"]["claude"]["unknown_active_ticks"]["claude"])
        self.assertEqual("token-x@example.test", persisted["claudeLaneBindings"][str(self.home)]["email"])
        self.assertTrue(any(url.endswith("/usage") for token, url in calls))

    def test_home_token_overrides_stale_roster_identity_without_refusal(self):
        state = daemon.default_state()
        old_digest = hashlib.sha256(b"token-y").hexdigest()
        state["claudeLaneVerifiedProfiles"] = {"1": {
            "email": "y@example.test", "organizationUuid": "org-y",
            "accessTokenDigest": old_digest, "at": self.NOW - 10,
        }}
        roster = {"activeAccountNumber": 1, "accounts": [{
            "number": 1, "email": "y@example.test", "organizationUuid": "org-y",
            "usageStatus": "ok", "usageAgeSeconds": 0, "usage": {
                "fiveHour": {"pct": 99}, "sevenDay": {"pct": 99},
            },
        }]}
        _snapshot, log = self._collect(state, roster, {
            "profile": self._profile("x@example.test", "org-x"), "usage": self._usage(8),
        })
        profile = state["claudeLaneVerifiedProfiles"]["1"]
        self.assertEqual("x@example.test", profile["email"])
        self.assertEqual(hashlib.sha256(b"token-x").hexdigest(), profile["accessTokenDigest"])
        self.assertEqual({"org": "org-x", "email": "x@example.test"}, state["claudeIdentities"]["1"])
        self.assertFalse(any("refusing to attribute usage" in line for line in log.lines))

    def test_roster_usage_older_than_freshness_is_not_policy_usage(self):
        self.config["claude"]["directFallback"] = False
        digest = hashlib.sha256(b"token-x").hexdigest()
        for age in (900, 901):
            with self.subTest(age=age):
                state = daemon.default_state()
                state["claudeLaneVerifiedProfiles"] = {"1": {
                    "email": "x@example.test", "organizationUuid": "org-x",
                    "accessTokenDigest": digest,
                }}
                roster = {"activeAccountNumber": 1, "accounts": [{
                    "number": 1, "email": "x@example.test", "organizationUuid": "org-x",
                    "accessTokenDigest": digest, "usageStatus": "ok", "usageAgeSeconds": age,
                    "usage": {"fiveHour": {"pct": 1, "resetsAt": "2030-01-01T00:00:00Z"},
                              "sevenDay": {"pct": 1, "resetsAt": "2030-01-08T00:00:00Z"}},
                }]}
                snapshot, _ = self._collect(state, roster, {})
                self.assertEqual(age == 900, bool(snapshot.accounts[0].windows))
                if age == 901:
                    self.assertFalse(snapshot.accounts[0].valid_observation)

    def test_profile_cache_is_bound_to_token_digest_not_slot(self):
        for mode in ("enforce", "shadow", "off"):
            with self.subTest(mode=mode):
                self.config["claude"]["lanes"] = [] if mode == "off" else [str(self.home), str(self.other)]
                self.config["claude"]["laneMode"] = "shadow" if mode == "shadow" else "enforce"
                state = daemon.default_state()
                daemon._CLAUDE_PROFILE_CACHE.clear()
                for index, token in enumerate(("token-a", "token-b")):
                    self._replace(self.home, token)
                    snapshot, _ = self._collect(state, self._roster(), {
                        "profile": self._profile(token + "@example.test", "org-" + token),
                        "usage": self._usage(10 + index),
                    }, now=self.NOW + index)
                    profile = state["claudeVerifiedProfiles"]["1"]
                    self.assertEqual(token + "@example.test", profile["email"])
                    self.assertEqual(hashlib.sha256(token.encode()).hexdigest(), profile["accessTokenDigest"])
                    self.assertEqual(10 + index, snapshot.accounts[0].windows[0].used_percent)

    def _replace(self, home, token):
        path = home / ".credentials.json"
        path.write_text(json.dumps({"claudeAiOauth": {"accessToken": token,
            "refreshToken": "refresh-" + token, "expiresAt": int((self.NOW + 7200) * 1000)}}))
        path.chmod(0o600)

    def test_legacy_or_expired_block_recovers_without_a_provider_call(self):
        state = daemon.default_state()
        digest = hashlib.sha256(b"token-x").hexdigest()
        entry = state["probeLedger"]["claude"].setdefault("1", {})
        entry["blocked_access_token_digest"] = digest  # pre-metadata legacy state
        self.assertFalse(daemon._claude_direct_token_is_blocked(
            state, "1", digest, self.NOW,
        ))
        self.assertNotIn("blocked_access_token_digest", state["probeLedger"]["claude"]["1"])
        entry = state["probeLedger"]["claude"]["1"]
        entry.update({
            "blocked_access_token_digest": digest,
            "blocked_access_token_identity": "org-x|x@example.test",
            "blocked_access_token_at": self.NOW - daemon.CLAUDE_BLOCKED_TOKEN_TTL_SECONDS - 1,
        })
        self.assertFalse(daemon._claude_direct_token_is_blocked(
            state, "1", digest, self.NOW,
        ))
        self.assertNotIn("blocked_access_token_digest", state["probeLedger"]["claude"]["1"])

    def test_only_provider_auth_failure_creates_a_token_block(self):
        state = daemon.default_state()
        key = daemon._provider_key("claude", "1")
        digest = hashlib.sha256(b"token-x").hexdigest()
        daemon.record_direct_probe(
            state, key, self.NOW, self.config, "no-usable-token",
            access_token_digest=digest, clock=_Clock(self.NOW),
        )
        self.assertNotIn("blocked_access_token_digest", state["probeLedger"]["claude"]["1"])
        daemon.record_direct_probe(
            state, key, self.NOW + 1, self.config, "HTTP 401",
            access_token_digest=digest, identity="org-x|x@example.test", clock=_Clock(self.NOW + 1),
        )
        entry = state["probeLedger"]["claude"]["1"]
        self.assertEqual(digest, entry["blocked_access_token_digest"])
        self.assertEqual("org-x|x@example.test", entry["blocked_access_token_identity"])
        self.assertEqual("HTTP 401", entry["blocked_access_token_reason"])
        self.assertEqual(self.NOW + 1, entry["blocked_access_token_at"])

    def test_unresolved_reconcile_preserves_last_direct_cache_and_reason(self):
        state = daemon.default_state()
        identity = daemon._identity_digest("org-x|x@example.test")
        state["probeLedger"]["claude"]["1"] = {
            "cache_identity": identity, "reason": "success", "source": "direct",
            "direct_reason": "success", "observed_at": self.NOW - 10,
            "windows": [{"name": "fiveHour", "used_percent": 3.0,
                         "kind": "five_hour", "resets_at": self.NOW + 3600}],
        }
        daemon.reconcile_claude_lane_registry(self.config["claude"], state, self.NOW, _Log())
        entry = state["probeLedger"]["claude"]["1"]
        self.assertEqual("success", entry["reason"])
        self.assertTrue(daemon._ledger_windows(entry))

    def test_each_live_slot_profile_digest_matches_its_home_after_direct_tick(self):
        state = daemon.default_state()
        for index, tokens in enumerate((("token-x", "token-y"), ("token-y", "token-x"), ("token-z", "token-w"))):
            for home, token in zip((self.home, self.other), tokens):
                self._replace(home, token)
            state, _, _ = self._tick(state, self.NOW + index * 901)
            for slot, token in zip(("1", "2"), tokens):
                profile = state["claudeLaneVerifiedProfiles"][slot]
                self.assertEqual(hashlib.sha256(token.encode()).hexdigest(), profile["accessTokenDigest"])
                self.assertEqual(token + "@example.test", profile["email"])
                self.assertEqual(token + "@example.test", state["claudeIdentities"][slot]["email"])

    def test_fresh_roster_cannot_replace_live_identity_or_seed_wrong_usage(self):
        for prior in (None, "token-x", "token-y"):
            for roster_token, roster_owner in (("token-y", "y"), ("token-y", "x"), (None, "x")):
                with self.subTest(prior=prior, roster_token=roster_token, owner=roster_owner):
                    state = daemon.default_state()
                    daemon._CLAUDE_PROFILE_CACHE.clear()
                    if prior:
                        owner = prior[-1]
                        state["claudeLaneVerifiedProfiles"] = {"1": {
                            "email": owner + "@example.test", "organizationUuid": "org-" + owner,
                            "accessTokenDigest": hashlib.sha256(prior.encode()).hexdigest(),
                        }}
                    raw = {"number": 1, "email": roster_owner + "@example.test",
                           "organizationUuid": "org-" + roster_owner,
                           "usageStatus": "ok", "usageAgeSeconds": 0,
                           "usage": {"fiveHour": {"pct": 99}, "sevenDay": {"pct": 99}}}
                    if roster_token:
                        raw["accessTokenDigest"] = hashlib.sha256(roster_token.encode()).hexdigest()
                    snapshot, log = self._collect(state, {"activeAccountNumber": 1, "accounts": [raw]}, {
                        "profile": self._profile("x@example.test", "org-x"), "usage": self._usage(8),
                    })
                    self.assertEqual(8, snapshot.accounts[0].windows[0].used_percent)
                    self.assertEqual("x@example.test", state["claudeIdentities"]["1"]["email"])
                    digest = daemon.account_digest("org-x", "x@example.test")
                    self.assertEqual(8, state["probeLedger"]["claude"][digest]["windows"][0]["used_percent"])
                    daemon.guard_claude_identities(state, self.NOW, log, config=self.config["claude"])
                    self.assertEqual("x@example.test", state["claudeIdentities"]["1"]["email"])
                    self.assertFalse(any("refusing to attribute usage" in line for line in log.lines))

    def test_direct_tick_missing_configured_home_does_not_turn_stale_roster_label_into_duplicate(self):
        """An absent configured home is UNKNOWN, not a second roster identity."""

        absent_three = self.root / ".claude-3.parked"
        absent_four = self.root / ".claude-4.parked"
        config = dict(self.config["claude"])
        config["homes"] = [
            str(self.home), str(self.other), str(absent_three), str(absent_four),
        ]
        token_digest = hashlib.sha256(b"token-x").hexdigest()
        state = daemon.default_state()
        state["claudeLaneVerifiedProfiles"] = {"1": {
            "email": "admin@example.test", "organizationUuid": "org-admin",
            "accessTokenDigest": token_digest,
        }}
        payload = {"activeAccountNumber": 1, "accounts": [
            {
                "number": 1, "email": "admin@example.test",
                "organizationUuid": "org-admin", "accessTokenDigest": token_digest,
                "usageStatus": "ok", "usageAgeSeconds": 0,
                "usage": {"fiveHour": {"pct": 10}, "sevenDay": {"pct": 10}},
            },
            {
                # This is the stale cached label reported by cSwap for the
                # configured but credential-less slot during a direct tick.
                "number": 4, "email": "admin@example.test",
                "organizationUuid": "org-admin", "usageStatus": "ok",
                "usageAgeSeconds": 0,
                "usage": {"fiveHour": {"pct": 10}, "sevenDay": {"pct": 10}},
            },
        ]}
        state["claudeTelemetry"] = {"at": self.NOW, "payload": payload}
        snapshot = daemon.collect_claude(
            config, self.NOW, _Log(), state, telemetry=False,
            runtime_config=self.config, probe_slots=(), clock=_Clock(self.NOW),
        )

        # The direct collector intentionally preserves the roster shape; the
        # guard must therefore distinguish its unverified label from identity.
        self.assertEqual("admin@example.test", payload["accounts"][1]["email"])
        self.assertEqual(["1", "4", "2"], [account.account_id for account in snapshot.accounts])
        daemon.guard_claude_identities(state, self.NOW, _Log(), config=config)

        self.assertEqual({"1": {"org": "org-admin", "email": "admin@example.test"}},
                         state["claudeIdentities"])
        self.assertEqual({}, state.get("identityCollisions", {}))

    def test_guard_still_reports_duplicate_current_token_profiles(self):
        """Two provider-verified current homes remain a genuine duplicate."""

        first_digest = hashlib.sha256(b"token-x").hexdigest()
        second_digest = hashlib.sha256(b"token-y").hexdigest()
        state = daemon.default_state()
        state["claudeLaneVerifiedProfiles"] = {
            "1": {"email": "admin@example.test", "organizationUuid": "org-admin",
                  "accessTokenDigest": first_digest},
            "2": {"email": "admin@example.test", "organizationUuid": "org-admin",
                  "accessTokenDigest": second_digest},
        }
        state["claudeTelemetry"] = {"at": self.NOW, "payload": {"accounts": [
            {"number": 1, "email": "old-one@example.test", "organizationUuid": "old"},
            {"number": 2, "email": "old-two@example.test", "organizationUuid": "old"},
        ]}}

        daemon.guard_claude_identities(state, self.NOW, _Log(), config=self.config["claude"])

        self.assertIn("claude-org:org-admin:2", state.get("identityCollisions", {}))

    def test_duplicate_slot_is_not_a_policy_candidate(self):
        self._replace(self.other, "token-x")
        state = daemon.default_state()
        snapshot, _ = self._collect(state, self._roster(), {
            "profile": self._profile("x@example.test", "org-x"), "usage": self._usage(8),
        }, slots=("1", "2"))
        # Force real policy to seek an alternative to the saturated active slot.
        import dataclasses
        active = dataclasses.replace(snapshot.accounts[0], windows=(
            daemon.Window("fiveHour", 100, daemon.WindowKind.FIVE_HOUR, self.NOW + 3600),
            daemon.Window("sevenDay", 100, daemon.WindowKind.WEEKLY, self.NOW + 7200),
        ))
        snapshot = dataclasses.replace(snapshot, accounts=(active, snapshot.accounts[1]))
        result = daemon.evaluate(snapshot, daemon.PolicyState(),
                                 daemon.policy_config(self.config["claude"], self.config, "claude"), self.NOW)
        self.assertFalse(snapshot.accounts[1].credential_usable)
        self.assertFalse(any(a.account_id == "2" and a.healthy for a in result.accounts))
        self.assertFalse(any(isinstance(d, daemon.SwitchDecision) and d.to_account_id == "2"
                             for d in result.decisions))

    def test_stale_roster_pointer_cannot_exclude_canonical_lane_a(self):
        self._replace(self.other, "token-x")
        roster = self._roster()
        roster["activeAccountNumber"] = 2
        state, _, _ = self._tick(daemon.default_state(), roster=roster)
        snapshot = state["snapshots"]["claude"]
        accounts = {account["account_id"]: account for account in snapshot["accounts"]}
        self.assertEqual("2", snapshot["active_account_id"])
        self.assertTrue(accounts["1"]["credential_usable"])
        self.assertTrue(accounts["1"]["valid_observation"])
        self.assertTrue(accounts["1"]["windows"])
        self.assertFalse(accounts["2"]["credential_usable"])
        self.assertNotIn("claude|1", state["providers"]["claude"]["unknown_active_ticks"])

    def test_block_retires_on_identity_token_ttl_clock_and_success_then_stays_retired(self):
        digest = hashlib.sha256(b"token-x").hexdigest()
        identity = "org-x|x@example.test"
        for change in ("identity", "token", "ttl", "clock", "success", "profile"):
            with self.subTest(change=change):
                state = daemon.default_state()
                block = {"blocked_access_token_digest": digest,
                         "blocked_access_token_identity": identity,
                         "blocked_access_token_reason": "HTTP 401",
                         "blocked_access_token_at": self.NOW}
                state["probeLedger"]["claude"]["1"] = dict(block)
                self.assertTrue(daemon._claude_direct_token_is_blocked(state, "1", digest, self.NOW + 1, identity))
                if change == "success":
                    state["probeLedger"]["claude"]["1"]["call_outcomes"] = {"identity": {"reason": "success"}}
                if change == "profile":
                    daemon._clear_claude_direct_token_block(state, "1", digest)
                self.assertFalse(daemon._claude_direct_token_is_blocked(
                    state, "1", "other" if change == "token" else digest,
                    self.NOW - 1 if change == "clock" else self.NOW + 3601 if change == "ttl" else self.NOW + 1,
                    "org-y|y@example.test" if change == "identity" else identity))
                cleared = state["probeLedger"]["claude"]["1"]
                for memory, disk in ((cleared, block), (block, cleared)):
                    self.assertNotIn("blocked_access_token_digest", daemon._merge_probe_entry(memory, disk))

    def test_suppression_never_renews_block_across_collectors(self):
        state = daemon.default_state()
        digest = hashlib.sha256(b"token-x").hexdigest()
        identity = "org-x|x@example.test"
        state["claudeLaneVerifiedProfiles"] = {"1": {
            "email": "x@example.test", "organizationUuid": "org-x", "accessTokenDigest": digest}}
        state["probeLedger"]["claude"]["1"] = {
            "blocked_access_token_digest": digest, "blocked_access_token_identity": identity,
            "blocked_access_token_reason": "HTTP 401", "blocked_access_token_at": self.NOW}
        for now in (self.NOW + 1, self.NOW + 2):
            self._collect(state, self._roster(), {}, now=now)
            self.assertEqual([], self.transport_calls)
            self.assertEqual(self.NOW, state["probeLedger"]["claude"]["1"]["blocked_access_token_at"])

    def test_online_reconcile_429_keeps_normal_backoff_and_locked_pass_offline(self):
        state = daemon.default_state()
        calls = []
        def transport(request, timeout=10):
            calls.append(request.full_url)
            raise daemon.urllib.error.HTTPError(request.full_url, 429, "limited", {}, None)
        with patch.object(daemon.urllib.request, "urlopen", side_effect=transport):
            for now in (self.NOW, self.NOW + 1):
                daemon.reconcile_claude_lane_registry(self.config["claude"], state, now, _Log(),
                    runtime_config=self.config, clock=_Clock(now), online=True)
            handle = daemon.acquire_control_lock()
            try:
                daemon.reconcile_claude_lane_registry(self.config["claude"], state, self.NOW + 2,
                    _Log(), runtime_config=self.config, clock=_Clock(self.NOW + 2), control_lock=handle)
            finally:
                daemon.release_control_lock(handle)
        self.assertEqual(2, len(calls))  # one profile per slot, zero usage/retries
        self.assertTrue(all(url.endswith("/profile") for url in calls))
        self.assertEqual("http-429", state["probeLedger"]["claude"]["1"]["reason"])

    def test_unresolved_replacement_removes_old_slot_profile_without_erasing_cache(self):
        state, _, _ = self._tick(daemon.default_state())
        old = dict(state["probeLedger"]["claude"]["1"])
        self._replace(self.home, "unresolved")
        daemon.reconcile_claude_lane_registry(self.config["claude"], state, self.NOW + 1, _Log())
        self.assertNotIn("1", state["claudeLaneVerifiedProfiles"])
        self.assertEqual(old["windows"], state["probeLedger"]["claude"]["1"]["windows"])

    def test_cache_identity_change_clears_direct_failure_even_after_merge(self):
        old = {"cache_identity": daemon._identity_digest("org-y|y@example.test"),
               "reason": "no-usable-token", "call_outcomes": {"direct": {"reason": "no-usable-token"}}}
        changed = dict(old)
        daemon._invalidate_usage_cache(changed, "org-x|x@example.test")
        merged = daemon._merge_probe_entry(changed, old)
        self.assertNotIn("reason", merged)
        self.assertNotIn("direct", merged.get("call_outcomes", {}))

    def test_normal_tick_unresolved_swap_preserves_cache_without_serving_old_usage(self):
        state, _, _ = self._tick(daemon.default_state())
        self._replace(self.home, "new-unresolved")
        state, _, calls = self._tick(state, self.NOW + 1)
        # 2026-11-11 (re-login outage): the slot interval is per credential,
        # so the new token gets its own identity and usage read in this tick
        # instead of waiting 900 s; old usage is never served for it.
        self.assertEqual([("new-unresolved", "https://api.anthropic.com/api/oauth/profile"),
                          ("new-unresolved", "https://api.anthropic.com/api/oauth/usage")], calls)
        self.assertEqual(hashlib.sha256(b"new-unresolved").hexdigest(),
                         state["claudeLaneVerifiedProfiles"]["1"]["accessTokenDigest"])
        active = next(a for a in state["snapshots"]["claude"]["accounts"] if a["account_id"] == "1")
        self.assertTrue(active["valid_observation"])
