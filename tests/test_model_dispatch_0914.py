"""Regression coverage for launch-time Claude model-aware dispatch."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
import sys
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("model_dispatch_pointer", ROOT / "bin" / "claude_pointer.py")
pointer = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = pointer
spec.loader.exec_module(pointer)


class ModelDispatchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config_root = self.root / "config"
        self.config_root.mkdir(mode=0o700)
        self.now = time.time()
        self.homes = []
        state = {"claudeLaneBindings": {}, "claudeLaneVerifiedProfiles": {},
                 "probeLedger": {"claude": {}}}
        for index in range(2):
            home = self.root / ("home-%d" % index)
            home.mkdir(mode=0o700)
            self.homes.append(home)
            token = "model-dispatch-token-%d" % index
            identity = {"organizationUuid": "org-%d" % index, "email": "a%d@example.test" % index}
            digest = hashlib.sha256((identity["organizationUuid"] + "|" + identity["email"]).encode()).hexdigest()
            credential = {**identity, "claudeAiOauth": {"accessToken": token, "expiresAt": (self.now + 3600) * 1000}}
            (home / ".credentials.json").write_text(json.dumps(credential))
            (home / ".credentials.json").chmod(0o600)
            binding = {**identity, "digest": digest,
                       "accessTokenDigest": hashlib.sha256(token.encode()).hexdigest()}
            state["claudeLaneBindings"][str(home)] = binding
            state["claudeLaneVerifiedProfiles"][str(index + 1)] = binding.copy()
            state["probeLedger"]["claude"][str(index + 1)] = {
                "source": "direct", "direct_reason": "success", "observed_at": self.now,
                "cache_identity": hashlib.sha256((identity["organizationUuid"] + "|" + identity["email"]).encode()).hexdigest(),
                "windows": [
                    {"name": "fiveHour", "used_percent": 0, "resets_at": self.now + 3600},
                    {"name": "sevenDay", "used_percent": 0, "resets_at": self.now + 3600},
                    {"name": "scoped:Fable", "used_percent": 0 if index == 0 else 100, "resets_at": self.now + 3600},
                    {"name": "scoped:Opus", "used_percent": 100 if index == 0 else 0, "resets_at": self.now + 3600},
                ],
            }
        config = {"claude": {"homes": list(map(str, self.homes)), "lanes": list(map(str, self.homes)),
                             "laneMode": "shadow"}, "allocation": {"model": "Fable"}}
        (self.config_root / "config.json").write_text(json.dumps(config))
        (self.config_root / "state.json").write_text(json.dumps(state))
        self.env = patch.dict(os.environ, {"SUBSWITCH_CONFIG_HOME": str(self.config_root)})
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_model_argument_aliases_and_shapes(self):
        cases = {
            ("--model", "opus"): "Opus",
            ("--model=claude-opus-5",): "Opus",
            ("-m", "Opus"): None,
            ("-mclaude-opus-5",): None,
            ("--model", "claude-fable-5-1"): "Fable",
            ("--", "--model", "opus"): None,
        }
        for argv, expected in cases.items():
            with self.subTest(argv=argv):
                self.assertEqual(expected, pointer._requested_launch_model(list(argv)))

    def test_extended_and_unknown_models_do_not_bypass_fable_capacity(self):
        state = json.loads((self.config_root / "state.json").read_text())
        for model in ("fable[1m]", "default", "best", "opusplan", "custom-model"):
            with self.subTest(model=model):
                self.assertIsNone(pointer._launch_weight(
                    self.homes[1], tuple(self.homes), state, self.now, requested_model=model))
        self.assertIsNotNone(pointer._launch_weight(
            self.homes[1], tuple(self.homes), state, self.now, requested_model="opus[1m]"))

    def test_option_values_and_unsupported_short_flags_are_not_models(self):
        self.assertIsNone(pointer._requested_launch_model(["-p", "-mode-switch"] ))
        self.assertIsNone(pointer._requested_launch_model(["--append-system-prompt", "--model", "opus"]))
        self.assertIsNone(pointer._requested_launch_model(["--model", "best"]))

    def test_explicit_opus_uses_opus_cap_not_global_fable(self):
        for mode in ("shadow", "enforce"):
            with self.subTest(mode=mode), patch.object(pointer.time, "time", return_value=self.now):
                config = json.loads((self.config_root / "config.json").read_text())
                config["claude"]["laneMode"] = mode
                (self.config_root / "config.json").write_text(json.dumps(config))
                self.assertEqual(self.homes[0], pointer.select_launch_home())
                self.assertEqual(self.homes[1], pointer.select_launch_home("Opus"))

    def test_missing_opus_cap_is_unknown_not_zero(self):
        import allocation
        windows = [
            {"name": "fiveHour", "used_percent": 10, "resets_at": self.now + 3600},
            {"name": "sevenDay", "used_percent": 10, "resets_at": self.now + 3600},
            {"name": "scoped:Fable", "used_percent": 100, "resets_at": self.now + 3600},
        ]
        self.assertIsNone(allocation.capacity(windows, self.now, self.now, model="Opus"))
        self.assertIsNotNone(allocation.capacity(
            windows, self.now, self.now, model="claude-opus-5", require_model_quota=False))

    def test_explicit_fable_without_its_scoped_cap_is_excluded(self):
        import allocation
        windows = [
            {"name": "fiveHour", "used_percent": 10, "resets_at": self.now + 3600},
            {"name": "sevenDay", "used_percent": 10, "resets_at": self.now + 3600},
            {"name": "scoped:Opus", "used_percent": 0, "resets_at": self.now + 3600},
        ]
        self.assertIsNone(allocation.capacity(
            windows, self.now, self.now, model="claude-fable-5-1",
            require_model_quota=True))
        state = json.loads((self.config_root / "state.json").read_text())
        state["probeLedger"]["claude"]["1"]["windows"] = windows
        (self.config_root / "state.json").write_text(json.dumps(state))
        with patch.object(pointer.time, "time", return_value=self.now):
            self.assertIsNone(pointer._launch_weight(
                self.homes[0], tuple(self.homes), state, self.now,
                requested_model="claude-fable-5-1"))

    def test_missing_binding_uses_current_token_verified_profile(self):
        state = json.loads((self.config_root / "state.json").read_text())
        home = self.homes[0]
        expected_digest = state["claudeLaneBindings"].pop(str(home))["digest"]

        with patch.object(pointer.time, "time", return_value=self.now):
            selected = pointer._launch_weight(
                home, tuple(self.homes), state, self.now,
            )

        self.assertIsNotNone(selected)
        self.assertEqual(expected_digest, selected[0])

    def test_missing_binding_rejects_identity_mismatched_verified_profile(self):
        state = json.loads((self.config_root / "state.json").read_text())
        home = self.homes[0]
        state["claudeLaneBindings"].pop(str(home))
        profile = state["claudeLaneVerifiedProfiles"]["1"]
        profile["email"] = "other@example.test"
        profile["digest"] = hashlib.sha256(
            (profile["organizationUuid"] + "|" + profile["email"]).encode()
        ).hexdigest()

        with patch.object(pointer.time, "time", return_value=self.now):
            self.assertIsNone(pointer._launch_weight(
                home, tuple(self.homes), state, self.now,
            ))

    def test_missing_binding_rejects_verified_profile_for_other_token(self):
        state = json.loads((self.config_root / "state.json").read_text())
        home = self.homes[0]
        state["claudeLaneBindings"].pop(str(home))
        state["claudeLaneVerifiedProfiles"]["1"]["accessTokenDigest"] = "other-token"

        with patch.object(pointer.time, "time", return_value=self.now):
            self.assertIsNone(pointer._launch_weight(
                home, tuple(self.homes), state, self.now,
            ))

    def test_existing_binding_does_not_fall_back_to_unrelated_verified_profile(self):
        state = json.loads((self.config_root / "state.json").read_text())
        home = self.homes[0]
        state["claudeLaneBindings"][str(home)]["accessTokenDigest"] = "stale-token"

        with patch.object(pointer.time, "time", return_value=self.now):
            self.assertIsNone(pointer._launch_weight(
                home, tuple(self.homes), state, self.now,
            ))

    def _install_fable_wall(self, state, index=1):
        home = self.homes[index]
        slot = str(index + 1)
        digest = state["claudeLaneBindings"][str(home)]["digest"]
        state.setdefault("providers", {}).setdefault("claude", {}).update({
            "walled": {str(home): {
                "accountId": slot, "accountDigest": digest,
                "wallKind": "fable", "observedAt": self.now,
                "resetAt": self.now + 3600,
            }},
            "exhausted": {slot: {
                "observedAt": self.now, "resetAt": self.now + 3600,
                "reason": "provider-wall",
            }},
        })

    def test_confirmed_fable_wall_does_not_exclude_explicit_opus(self):
        state = json.loads((self.config_root / "state.json").read_text())
        self._install_fable_wall(state)
        (self.config_root / "state.json").write_text(json.dumps(state))
        # This is a live daemon-shaped wall plus its deliberately kindless
        # exhausted companion, not merely clean quota windows.
        with patch.object(pointer.time, "time", return_value=self.now):
            self.assertEqual(self.homes[1], pointer.select_launch_home("claude-opus-5"))
            self.assertIsNone(pointer._launch_weight(
                self.homes[1], tuple(self.homes), state, self.now,
                requested_model="Fable"))

    def test_dialog_fable_wall_uses_same_requested_model_scope(self):
        state = json.loads((self.config_root / "state.json").read_text())
        self._install_fable_wall(state)
        state["providers"]["claude"]["walled"][str(self.homes[1])]["wallKind"] = "usage-limit-dialog-fable"
        self.assertIsNotNone(pointer._launch_weight(
            self.homes[1], tuple(self.homes), state, self.now, requested_model="opus"))
        self.assertIsNone(pointer._launch_weight(
            self.homes[1], tuple(self.homes), state, self.now, requested_model="fable"))

    def test_digestless_fable_wall_retains_explicit_opus_exception(self):
        for owner in (None, ""):
            with self.subTest(owner=owner):
                state = json.loads((self.config_root / "state.json").read_text())
                self._install_fable_wall(state)
                state["providers"]["claude"]["walled"][str(self.homes[1])]["accountDigest"] = owner
                with patch.object(pointer.time, "time", return_value=self.now):
                    self.assertIsNotNone(pointer._launch_weight(
                        self.homes[1], tuple(self.homes), state, self.now, requested_model="opus"))
                    self.assertIsNone(pointer._launch_weight(
                        self.homes[1], tuple(self.homes), state, self.now, requested_model="fable"))

    def test_unrelated_malformed_home_wall_does_not_block_healthy_identity(self):
        state = json.loads((self.config_root / "state.json").read_text())
        state["providers"] = {"claude": {"walled": {str(self.homes[1]): []}}}
        with patch.object(pointer.time, "time", return_value=self.now):
            self.assertIsNotNone(pointer._launch_weight(
                self.homes[0], tuple(self.homes), state, self.now))

    def test_degraded_fallback_keeps_confirmed_fable_wall_model_scoped(self):
        state = json.loads((self.config_root / "state.json").read_text())
        self._install_fable_wall(state)
        (self.config_root / "state.json").write_text(json.dumps(state))
        # Slightly stale evidence takes the retained-telemetry fallback.  The
        # Fable wall is still current, so this exercises both conditions.
        fallback_now = self.now + 901
        with patch.object(pointer.time, "time", return_value=fallback_now):
            self.assertEqual(self.homes[1], pointer.select_launch_home("opus"))

    def test_ambiguous_wall_and_probe_denial_stay_blocked_for_opus(self):
        state = json.loads((self.config_root / "state.json").read_text())
        slot = "2"
        state["providers"] = {"claude": {"exhausted": {slot: {
            "observedAt": self.now, "resetAt": self.now + 3600,
            "reason": "provider-wall",
        }}}}
        # There is no corresponding wallKind proof, and a direct admission
        # denial has no model identity either.  Neither may be relaxed.
        state["probeLedger"]["claude"][slot]["probe_allowed"] = False
        with patch.object(pointer.time, "time", return_value=self.now):
            self.assertIsNone(pointer._launch_weight(
                self.homes[1], tuple(self.homes), state, self.now,
                requested_model="claude-opus-5"))

    def test_global_latch_stays_blocked_even_beside_a_fable_wall(self):
        state = json.loads((self.config_root / "state.json").read_text())
        self._install_fable_wall(state)
        state["providers"]["claude"]["exhausted"]["2"]["reason"] = "usage-limit"
        state["providers"]["claude"]["exhausted"]["2"]["home"] = str(self.homes[1])
        with patch.object(pointer.time, "time", return_value=self.now):
            self.assertIsNone(pointer._launch_weight(
                self.homes[1], tuple(self.homes), state, self.now,
                requested_model="opus"))

    def test_displaced_home_wall_does_not_exclude_verified_new_occupant(self):
        state = json.loads((self.config_root / "state.json").read_text())
        home = self.homes[1]
        displaced_digest = state["claudeLaneBindings"][str(self.homes[0])]["digest"]
        state["providers"] = {"claude": {"walled": {str(home): {
            "accountId": "1", "accountDigest": displaced_digest,
            "wallKind": "usage", "observedAt": self.now,
            "resetAt": self.now + 3600,
        }}}}
        for window in state["probeLedger"]["claude"]["2"]["windows"]:
            if window["name"] == "scoped:Fable":
                window["used_percent"] = 0
        (self.config_root / "state.json").write_text(json.dumps(state))

        with patch.object(pointer.time, "time", return_value=self.now):
            self.assertEqual(home, pointer.select_launch_home())
            self.assertTrue(self._cached_routing(state)[str(home)]["eligible"])

    def test_old_identity_wall_companion_never_blocks_new_slot_occupant(self):
        state = json.loads((self.config_root / "state.json").read_text())
        home = self.homes[1]
        old_digest = state["claudeLaneBindings"][str(self.homes[0])]["digest"]
        current_digest = state["claudeLaneBindings"][str(home)]["digest"]
        # This is the pair written by the daemon: a durable, identity-owned
        # wall at the physical home and its kindless slot-keyed compact mirror.
        wall = {
            "accountId": "2", "accountDigest": old_digest,
            "reason": "provider-wall", "wallKind": "usage",
            "observedAt": self.now, "resetAt": self.now + 3600,
        }
        companion = {
            "reason": "provider-wall", "observedAt": self.now,
            "resetAt": self.now + 3600,
        }
        for window in state["probeLedger"]["claude"]["2"]["windows"]:
            if window["name"] == "scoped:Fable":
                window["used_percent"] = 0

        cases = (
            ("exact-old-companion", companion, None, True),
            ("zero-pair", {**companion, "observedAt": 0}, None, True),
            ("future-pair", {**companion, "observedAt": self.now + 1}, None, True),
            ("unknown-observed-at", {**companion, "observedAt": "unknown"}, None, True),
            ("newer-companion", {**companion, "observedAt": self.now + 1}, None, True),
            ("conflicting-reset", {**companion, "resetAt": self.now + 7200}, None, True),
            ("global-reason", {**companion, "reason": "usage-limit"}, None, True),
            ("old-home-anchor", {**companion, "home": str(self.homes[0])}, None, True),
            ("old-digest-anchor", {**companion, "accountDigest": old_digest}, None, True),
            ("current-identity-latch", companion, companion, False),
        )
        for name, slot_latch, digest_latch, eligible in cases:
            with self.subTest(name=name):
                candidate = json.loads(json.dumps(state))
                candidate["providers"] = {"claude": {
                    "walled": {str(home): dict(wall)},
                    "exhausted": {"2": dict(slot_latch)},
                }}
                if name.endswith("-pair"):
                    candidate["providers"]["claude"]["walled"][str(home)]["observedAt"] = slot_latch["observedAt"]
                if digest_latch is not None:
                    candidate["providers"]["claude"]["exhausted"][current_digest] = dict(digest_latch)
                with patch.object(pointer.time, "time", return_value=self.now):
                    result = pointer._launch_weight(
                        home, tuple(self.homes), candidate, self.now,
                    )
                self.assertEqual(eligible, result is not None)
                self.assertEqual(
                    eligible,
                    self._cached_routing(candidate)[str(home)]["eligible"],
                )

    def test_malformed_wall_collection_or_nonempty_bad_entry_fails_closed(self):
        state = json.loads((self.config_root / "state.json").read_text())
        home = self.homes[1]
        for window in state["probeLedger"]["claude"]["2"]["windows"]:
            if window["name"] == "scoped:Fable":
                window["used_percent"] = 0
        malformed = ([], [{}], "not-a-wall-map", 1, {str(home): []})
        for walled in malformed:
            with self.subTest(walled=walled):
                candidate = json.loads(json.dumps(state))
                candidate["providers"] = {"claude": {"walled": walled}}
                with patch.object(pointer.time, "time", return_value=self.now):
                    self.assertIsNone(pointer._launch_weight(
                        home, tuple(self.homes), candidate, self.now,
                    ))
                    self.assertEqual("invalid-credential-or-state",
                                     self._cached_routing(candidate)[str(home)]["exclusionReason"])

    def test_owned_wall_at_another_home_still_excludes_its_identity(self):
        state = json.loads((self.config_root / "state.json").read_text())
        owner = self.homes[0]
        owner_digest = state["claudeLaneBindings"][str(owner)]["digest"]
        state["providers"] = {"claude": {"walled": {str(self.homes[1]): {
            "accountId": "1", "accountDigest": owner_digest,
            "wallKind": "usage", "observedAt": self.now,
            "resetAt": self.now + 3600,
        }}}}

        with patch.object(pointer.time, "time", return_value=self.now):
            self.assertIsNone(pointer._launch_weight(
                owner, tuple(self.homes), state, self.now))
            self.assertEqual("exhausted", self._cached_routing(state)[str(owner)]["exclusionReason"])

    def test_unknown_or_malformed_current_home_wall_remains_excluded(self):
        for owner in (None, "", "not-a-digest", " " * 64, "a" * 63, [], {"digest": "unknown"}):
            with self.subTest(owner=owner):
                state = json.loads((self.config_root / "state.json").read_text())
                home = self.homes[1]
                state["providers"] = {"claude": {"walled": {str(home): {
                    "accountId": "2", "accountDigest": owner,
                    "wallKind": "usage", "observedAt": self.now,
                    "resetAt": self.now + 3600,
                }}}}
                for window in state["probeLedger"]["claude"]["2"]["windows"]:
                    if window["name"] == "scoped:Fable":
                        window["used_percent"] = 0

                with patch.object(pointer.time, "time", return_value=self.now):
                    self.assertIsNone(pointer._launch_weight(
                        home, tuple(self.homes), state, self.now,
                        requested_model="opus"))

    def test_broad_owned_wall_cannot_hide_beside_fable_only_wall(self):
        state = json.loads((self.config_root / "state.json").read_text())
        candidate = self.homes[1]
        digest = state["claudeLaneBindings"][str(candidate)]["digest"]
        self._install_fable_wall(state)
        state["providers"]["claude"]["walled"][str(self.homes[0])] = {
            "accountId": "2", "accountDigest": digest,
            "wallKind": "usage", "observedAt": self.now,
            "resetAt": self.now + 3600,
        }
        for window in state["probeLedger"]["claude"]["2"]["windows"]:
            if window["name"] == "scoped:Fable":
                window["used_percent"] = 0

        with patch.object(pointer.time, "time", return_value=self.now):
            self.assertIsNone(pointer._launch_weight(
                candidate, tuple(self.homes), state, self.now,
                requested_model="opus"))
            self.assertEqual("exhausted", self._cached_routing(state)[str(candidate)]["exclusionReason"])

    def _cached_routing(self, state=None):
        return pointer._cached_launch_routing(
            tuple(self.homes),
            state if state is not None else json.loads((self.config_root / "state.json").read_text()),
            self.now,
        )

    def test_cached_routing_explains_reset_weight_and_exhaustion(self):
        config_path = self.config_root / "config.json"
        config = json.loads(config_path.read_text())
        config["claude"]["harvest"] = {"windowHours": 48}
        config_path.write_text(json.dumps(config))
        state = json.loads((self.config_root / "state.json").read_text())
        for window in state["probeLedger"]["claude"]["1"]["windows"]:
            window["resets_at"] = self.now + 3600
        for window in state["probeLedger"]["claude"]["2"]["windows"]:
            window["resets_at"] = self.now + 48 * 3600
            if window["name"] == "scoped:Fable":
                window["used_percent"] = 0

        routing = self._cached_routing(state)
        sooner = routing[str(self.homes[0])]
        later = routing[str(self.homes[1])]
        self.assertTrue(sooner["eligible"])
        self.assertGreater(sooner["weight"], later["weight"])
        self.assertGreater(sooner["resetBonus"], 0)
        self.assertEqual(48 * 3600, sooner["resetHorizonSeconds"])
        self.assertEqual({"fivehour", "sevenday", "scoped:fable"}, {
            row["name"] for row in sooner["dimensions"]
        })

        state["probeLedger"]["claude"]["1"]["windows"][2]["used_percent"] = 100
        exhausted = self._cached_routing(state)[str(self.homes[0])]
        self.assertFalse(exhausted["eligible"])
        self.assertEqual("exhausted", exhausted["exclusionReason"])

    def test_cached_routing_explains_stale_identity_auth_failure_and_duplicate_identity(self):
        state = json.loads((self.config_root / "state.json").read_text())
        state["probeLedger"]["claude"]["1"]["cache_identity"] = "stale"
        stale = self._cached_routing(state)[str(self.homes[0])]
        self.assertFalse(stale["eligible"])
        self.assertEqual("stale-identity", stale["exclusionReason"])

        state = json.loads((self.config_root / "state.json").read_text())
        state["providers"] = {"claude": {"auth_dead_accounts": {"claude": {"1": True}}}}
        auth = self._cached_routing(state)[str(self.homes[0])]
        self.assertFalse(auth["eligible"])
        self.assertEqual("authentication-failure", auth["exclusionReason"])

        state = json.loads((self.config_root / "state.json").read_text())
        for window in state["probeLedger"]["claude"]["2"]["windows"]:
            if window["name"] == "scoped:Fable":
                window["used_percent"] = 0
        first = state["claudeLaneBindings"][str(self.homes[0])]
        duplicate = dict(first)
        duplicate["accessTokenDigest"] = state["claudeLaneBindings"][str(self.homes[1])]["accessTokenDigest"]
        state["claudeLaneBindings"][str(self.homes[1])] = duplicate
        state["claudeLaneVerifiedProfiles"]["2"] = dict(duplicate)
        state["probeLedger"]["claude"]["2"]["cache_identity"] = hashlib.sha256(
            (first["organizationUuid"] + "|" + first["email"]).encode()
        ).hexdigest()
        routing = self._cached_routing(state)
        self.assertTrue(routing[str(self.homes[0])]["eligible"])
        self.assertFalse(routing[str(self.homes[1])]["eligible"])
        self.assertEqual("duplicate-identity", routing[str(self.homes[1])]["exclusionReason"])

    def test_cached_roster_routing_is_nonmutating_and_token_free(self):
        state_path = self.config_root / "state.json"
        state = json.loads(state_path.read_text())
        cache = {}
        for slot, home in enumerate(self.homes, 1):
            usage, observed = pointer._direct_ledger_usage(state, slot)
            cache[str(home)] = {"observedAt": observed, "usage": usage}
        cache_path = self.config_root / "claude-usage-cache.json"
        cache_path.write_text(json.dumps(cache))
        pointer_path = self.config_root / "claude-current"
        pointer_path.write_text(str(self.homes[0]) + "\n")
        pointer_path.chmod(0o600)
        before = {path: path.read_bytes() for path in (state_path, cache_path, pointer_path)}

        with patch.object(pointer, "_provider_request_json", side_effect=AssertionError("unexpected probe")):
            payload = pointer.render_cached_cswap_json()

        rendered = json.dumps(payload)
        self.assertTrue(payload["launchRouting"]["readOnly"])
        self.assertTrue(payload["accounts"][0]["launchEligibility"]["eligible"])
        self.assertNotIn("model-dispatch-token", rendered)
        self.assertEqual(before, {path: path.read_bytes() for path in before})
        self.assertFalse((self.config_root / "claude-selection.lock").exists())
        self.assertFalse((self.config_root / "claude-selection.json").exists())

    def test_launch_argv_context_reaches_existing_selector(self):
        import forge_execution
        selected = []

        def launch(_daemon, launch_pointer, _binary, _argv):
            selected.append(launch_pointer.select_launch_home())

        with patch.object(forge_execution, "launch", side_effect=launch), \
             patch.object(pointer.sys, "argv", ["claude_pointer.py", "launch", "/fixture/claude", "--model=claude-opus-5"]), \
             patch.object(pointer.time, "time", return_value=self.now):
            self.assertEqual(0, pointer.main())
        self.assertEqual([self.homes[1]], selected)


if __name__ == "__main__":
    unittest.main()
