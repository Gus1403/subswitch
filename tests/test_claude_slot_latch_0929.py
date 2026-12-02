"""A roster edit must not give one Claude account another account's wall."""

import contextlib
import hashlib
import io
import json
from datetime import datetime, timezone
from unittest.mock import patch

from tests.test_subswitchd_unit import SubswitchdTestCase


class ClaudeSlotLatchTests(SubswitchdTestCase):
    def setUp(self):
        super().setUp()
        self.homes = []
        self.digests = []
        for name in "ABCD":
            home = (self.config_root / ("home-" + name)).resolve()
            home.mkdir(parents=True)
            self.homes.append(str(home))
            self.digests.append(hashlib.sha256(("account-" + name).encode()).hexdigest())

    def _saved_wall(self, configured):
        state = self.d.default_state()
        # This is the persisted pre-edit placement proof. The wall and its
        # compact exhausted companion were both written while C was slot 3.
        state["claudeLaneBindings"] = {
            home: {"digest": digest} for home, digest in zip(self.homes, self.digests)
        }
        state["providers"]["claude"]["walled"][self.homes[2]] = {
            "accountId": "3", "accountDigest": self.digests[2],
            "observedAt": 1000.0, "resetAt": 2000.0,
            "reason": "provider-wall", "wallKind": "usage",
        }
        state["providers"]["claude"]["exhausted"]["3"] = {
            "observedAt": 1000.0, "resetAt": 2000.0,
            "reason": "provider-wall", "lastResortConfirmed": True,
        }
        config = {"claude": {"enabled": True, "homes": configured, "lanes": []},
                  "codex": {"enabled": False}, "notify": False}
        self.d.atomic_write(self.d.CONFIG_PATH, json.dumps(config))
        self.d.atomic_write(self.d.STATE_PATH, json.dumps(state))
        return state, config["claude"]

    def _assert_reconciled(self, configured, expected_slot):
        state, config = self._saved_wall(configured)
        snapshot = self.d.ProviderSnapshot("claude", "", ())
        self.d.apply_claude_wall_hits(snapshot, (), config, state, 1100.0)
        expected = {expected_slot} if expected_slot else set()
        self.assertEqual(expected, set(state["providers"]["claude"]["exhausted"]))
        self.assertEqual(expected_slot or "", state["providers"]["claude"]["walled"][self.homes[2]]["accountId"])
        if expected_slot:
            self.assertEqual(self.homes[2], configured[int(expected_slot) - 1])
            self.assertNotIn("3", state["providers"]["claude"]["exhausted"])
            self.assertTrue(state["providers"]["claude"]["exhausted"][expected_slot]["lastResortConfirmed"])
        else:
            self.assertNotIn("3", state["providers"]["claude"]["exhausted"])

        # --status loads the persisted state independently of the daemon tick;
        # external consumers read this JSON before a new observation arrives.
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(0, self.d.main(["--status"]))
        exported = json.loads(output.getvalue())
        self.assertEqual(expected, set(exported["providers"]["claude"]["exhausted"]))
        self.assertEqual(expected_slot or "", exported["providers"]["claude"]["walled"][self.homes[2]]["accountId"])

    def test_removing_earlier_home_rekeys_wall_to_same_account(self):
        self._assert_reconciled([self.homes[0], self.homes[2], self.homes[3]], "2")

    def test_removing_walled_home_drops_its_slot_latch(self):
        self._assert_reconciled([self.homes[0], self.homes[1], self.homes[3]], None)

    def test_reordering_homes_rekeys_wall_to_same_account(self):
        self._assert_reconciled([self.homes[2], self.homes[1], self.homes[0], self.homes[3]], "1")

    def test_unattributed_slot_latch_is_invalidated(self):
        configured = [self.homes[0], self.homes[2], self.homes[3]]
        state, config = self._saved_wall(configured)
        state["providers"]["claude"]["walled"] = {}
        self.d.atomic_write(self.d.STATE_PATH, json.dumps(state))
        self.d.apply_claude_wall_hits(
            self.d.ProviderSnapshot("claude", "", ()), (), config, state, 1100.0,
        )
        self.assertEqual({}, state["providers"]["claude"]["exhausted"])
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(0, self.d.main(["--status"]))
        self.assertEqual({}, json.loads(output.getvalue())["providers"]["claude"]["exhausted"])

    def test_global_latch_follows_recorded_account_home(self):
        configured = [self.homes[0], self.homes[2], self.homes[3]]
        state, config = self._saved_wall(configured)
        state["providers"]["claude"]["walled"] = {}
        state["providers"]["claude"]["exhausted"]["3"].update({
            "reason": "usage-limit", "home": self.homes[2],
            "accountDigest": self.digests[2],
        })
        self.d.atomic_write(self.d.STATE_PATH, json.dumps(state))
        self.d.apply_claude_wall_hits(
            self.d.ProviderSnapshot("claude", "", ()), (), config, state, 1100.0,
        )
        self.assertEqual({"2"}, set(state["providers"]["claude"]["exhausted"]))
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(0, self.d.main(["--status"]))
        self.assertEqual({"2"}, set(json.loads(output.getvalue())["providers"]["claude"]["exhausted"]))

    def test_compact_home_latch_uses_wall_digest_after_account_exchange(self):
        configured = [self.homes[3], self.homes[2], self.homes[0]]
        state, config = self._saved_wall(configured)
        state["claudeLaneBindings"][self.homes[2]]["digest"] = self.digests[3]
        state["claudeLaneBindings"][self.homes[3]]["digest"] = self.digests[2]
        state["providers"]["claude"]["exhausted"]["3"]["home"] = self.homes[2]
        self.d.atomic_write(self.d.STATE_PATH, json.dumps(state))
        self.d.apply_claude_wall_hits(
            self.d.ProviderSnapshot("claude", "", ()), (), config, state, 1100.0,
        )
        exhausted = state["providers"]["claude"]["exhausted"]
        self.assertEqual({"1"}, set(exhausted))
        self.assertEqual(self.digests[2], exhausted["1"]["accountDigest"])
        self.assertEqual("1", state["providers"]["claude"]["walled"][self.homes[2]]["accountId"])
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(0, self.d.main(["--status"]))
        self.assertEqual({"1"}, set(json.loads(output.getvalue())["providers"]["claude"]["exhausted"]))

    def test_restart_persists_rekey_before_first_policy_tick(self):
        self._saved_wall([self.homes[0], self.homes[2], self.homes[3]])
        original_stop = self.d.STOP_REQUESTED
        self.addCleanup(setattr, self.d, "STOP_REQUESTED", original_stop)
        self.d.STOP_REQUESTED = False

        def stop_after_startup(*_args, **_kwargs):
            self.d.STOP_REQUESTED = True
            return {"decisions": []}

        with patch.object(self.d, "reconcile_claude_replacement_reservations"), \
                patch.object(self.d, "next_poll_delay", return_value=0), \
                patch.object(self.d, "tick", side_effect=stop_after_startup):
            self.assertEqual(0, self.d.main([]))
        persisted = self.d.merge_state(self.d.load_json(self.d.STATE_PATH, {}))
        self.assertEqual({"2"}, set(persisted["providers"]["claude"]["exhausted"]))

    def test_unresolved_pane_digest_cannot_reuse_old_slot_number(self):
        state, config = self._saved_wall([self.homes[0], self.homes[2], self.homes[3]])
        state["claudePanes"]["%5"] = {"wallFingerprint": "same-banner", "wallAccountId": "3"}
        hit = {
            "pane": "%5", "home": self.homes[3], "fingerprint": "same-banner",
            "accountDigest": "f" * 64, "wallKind": "usage",
            "scannedAt": 1100.0, "resetsAt": 2000.0,
        }
        self.d.apply_claude_wall_hits(
            self.d.ProviderSnapshot("claude", "", ()), (hit,), config, state, 1100.0,
        )
        self.assertNotIn(self.homes[3], state["providers"]["claude"]["walled"])
        self.assertEqual({"2"}, set(state["providers"]["claude"]["exhausted"]))

    def test_removed_numbered_home_hit_cannot_wall_its_former_slot(self):
        removed = str((self.config_root / ".claude-2").resolve())
        config = {"homes": [self.homes[0], self.homes[2], self.homes[3]]}
        state = self.d.default_state()
        hit = {
            "pane": "%6", "home": removed, "fingerprint": "old-wall",
            "wallKind": "usage", "scannedAt": 1100.0, "resetsAt": 2000.0,
        }
        self.d.apply_claude_wall_hits(
            self.d.ProviderSnapshot("claude", "", ()), (hit,), config, state, 1100.0,
        )
        self.assertEqual({}, state["providers"]["claude"]["walled"])

    def test_digestless_wall_follows_its_companion_after_account_exchange(self):
        state, config = self._saved_wall([self.homes[3], self.homes[2], self.homes[0]])
        state["claudeLaneBindings"][self.homes[2]]["digest"] = self.digests[3]
        state["claudeLaneBindings"][self.homes[3]]["digest"] = self.digests[2]
        state["providers"]["claude"]["walled"][self.homes[2]].pop("accountDigest")
        state["providers"]["claude"]["exhausted"]["3"].update({
            "home": self.homes[2], "accountDigest": self.digests[2],
        })

        self.d._reconcile_claude_slot_latches(config, state)

        wall = state["providers"]["claude"]["walled"][self.homes[2]]
        self.assertEqual(self.digests[2], wall["accountDigest"])
        self.assertEqual("1", wall["accountId"])
        self.assertEqual({"1"}, set(state["providers"]["claude"]["exhausted"]))
        self.assertNotIn("2", self.d._claude_walled_slots(config, state, 1100.0))

    def test_account_record_keeps_digest_wall_when_binding_is_missing(self):
        state, config = self._saved_wall([self.homes[0], self.homes[2], self.homes[3]])
        state["claudeLaneBindings"].pop(self.homes[2])
        state.setdefault("claudeLaneAccounts", {})[self.digests[2]] = {
            "digest": self.digests[2], "location": "home",
            "home": self.homes[2], "slot": "3",
        }

        self.d._reconcile_claude_slot_latches(config, state)

        self.assertEqual({"2"}, set(state["providers"]["claude"]["exhausted"]))
        self.assertEqual("2", state["providers"]["claude"]["walled"][self.homes[2]]["accountId"])

    def test_digest_wall_stays_on_home_without_registry_records(self):
        state, config = self._saved_wall([self.homes[0], self.homes[2], self.homes[3]])
        state["claudeLaneBindings"].pop(self.homes[2])

        self.d._reconcile_claude_slot_latches(config, state)

        exhausted = state["providers"]["claude"]["exhausted"]
        self.assertEqual({"2"}, set(exhausted))
        self.assertEqual(self.digests[2], exhausted["2"]["accountDigest"])
        self.assertEqual({"2": self.homes[2]}, self.d._claude_walled_slots(config, state, 1100.0))

    def test_stale_account_record_cannot_wall_another_bound_peer(self):
        state = self.d.default_state()
        config = {"homes": [self.homes[0], self.homes[1]]}
        state["claudeLaneBindings"] = {
            self.homes[0]: {"digest": self.digests[2]},
            self.homes[1]: {"digest": self.digests[1]},
        }
        state["claudeLaneAccounts"] = {self.digests[0]: {
            "digest": self.digests[0], "location": "home",
            "home": self.homes[1], "slot": "1",
        }}
        state["providers"]["claude"]["walled"] = {self.homes[0]: {
            "accountId": "1", "accountDigest": self.digests[0],
            "reason": "provider-wall", "observedAt": 1000.0, "resetAt": 2000.0,
        }}

        self.d._reconcile_claude_slot_latches(config, state)

        self.assertEqual("", state["providers"]["claude"]["walled"][self.homes[0]]["accountId"])
        self.assertEqual({}, self.d._claude_walled_slots(config, state, 1100.0))

    def test_retained_latch_cannot_acquire_a_later_occupant_digest(self):
        state = self.d.default_state()
        home = self.homes[0]
        config = {"homes": [home]}
        state["claudeLaneBindings"] = {home: {
            "digest": self.digests[1], "accessTokenDigest": "a" * 64,
        }}
        prior = {"home": home, "reason": "provider-wall",
                 "observedAt": 1000.0, "resetAt": 2000.0}
        state["providers"]["claude"]["exhausted"] = {"1": dict(prior)}
        with patch.object(self.d, "_claude_home_access_token_digest",
                          return_value="a" * 64):
            self.d.apply_result_state(
                state, "claude", self.d.PolicyState(exhausted={"1": dict(prior)}), config,
            )
            self.assertNotIn("accountDigest", state["providers"]["claude"]["exhausted"]["1"])
            later = dict(prior, observedAt=1100.0)
            self.d.apply_result_state(
                state, "claude", self.d.PolicyState(exhausted={"1": later}), config,
            )
        self.assertEqual(self.digests[1], state["providers"]["claude"]["exhausted"]["1"]["accountDigest"])

    def test_control_wall_uses_only_binding_for_current_credential(self):
        now = datetime(2026, 9, 3, 18, 40, tzinfo=timezone.utc).timestamp()
        banner = "You've hit your session limit · resets 10:30pm (Europe/Berlin)"
        home = self.homes[2]
        for matches, current_token_digest in ((False, "b" * 64), (True, "a" * 64)):
            with self.subTest(matches=matches):
                state, config = self._saved_wall([self.homes[0], home, self.homes[3]])
                state["providers"]["claude"]["walled"] = {}
                state["providers"]["claude"]["exhausted"] = {}
                state["claudeLaneBindings"][home]["accessTokenDigest"] = "a" * 64
                self.d.atomic_write(self.d.STATE_PATH, json.dumps(state))
                output = io.StringIO()
                with patch.object(self.d.time, "time", return_value=now), \
                        patch.object(self.d, "_claude_home_access_token_digest",
                                     return_value=current_token_digest), \
                        contextlib.redirect_stdout(output):
                    self.assertEqual(0, self.d.control_main([
                        "wall-hit", "--provider", "claude", "--home", home,
                        "--banner", banner, "--source", "keepalive",
                    ]))
                self.assertTrue(json.loads(output.getvalue())["recorded"])
                persisted = self.d.merge_state(self.d.load_json(self.d.STATE_PATH, {}))
                wall = persisted["providers"]["claude"]["walled"][home]
                compact = persisted["providers"]["claude"]["exhausted"]["2"]
                self.assertEqual(matches, "accountDigest" in wall)
                self.assertEqual(matches, "accountDigest" in compact)
                with patch.object(self.d, "_claude_home_access_token_digest",
                                  return_value=current_token_digest):
                    self.d.apply_result_state(
                        persisted, "claude", self.d.PolicyState(exhausted={
                            "2": dict(compact),
                        }), config,
                    )
                self.assertEqual(matches, "accountDigest" in persisted["providers"]["claude"]["exhausted"]["2"])

    def test_legacy_numeric_latch_uses_prior_account_record(self):
        state, config = self._saved_wall([self.homes[0], self.homes[2], self.homes[3]])
        state["providers"]["claude"]["walled"] = {}
        state["providers"]["claude"]["exhausted"]["3"]["reason"] = "usage-limit"
        state.setdefault("claudeLaneAccounts", {})[self.digests[2]] = {
            "digest": self.digests[2], "location": "home",
            "home": self.homes[2], "slot": "3",
        }

        self.d._reconcile_claude_slot_latches(config, state)

        exhausted = state["providers"]["claude"]["exhausted"]
        self.assertEqual({"2"}, set(exhausted))
        self.assertEqual(self.digests[2], exhausted["2"]["accountDigest"])
