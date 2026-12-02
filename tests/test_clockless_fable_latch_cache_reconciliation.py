#!/usr/bin/env python3
"""A clockless Fable wall must not mask its own later direct proof."""

import hashlib
import json
from pathlib import Path
from unittest.mock import patch

from tests.test_subswitchd_unit import FakeSchedulerClock, SubswitchdTestCase


class ClocklessFableLatchCacheReconciliationTests(SubswitchdTestCase):
    BANNER = (
        "You've reached your Fable limit. Run /usage-credits to continue or "
        "switch models with /model."
    )
    HIT_AT = 1_000.0
    OBSERVED_AT = 1_100.0
    NOW = 1_101.0

    def setUp(self):
        super().setUp()
        self.home = Path(self.tempdir.name) / "claude-sales"
        self.home.mkdir()
        self.token = "sales-fixture-token"
        credential = self.home / ".credentials.json"
        credential.write_text(json.dumps({
            "claudeAiOauth": {"accessToken": self.token},
        }), encoding="utf-8")
        credential.chmod(0o600)
        self.config = {"homes": [str(self.home)], "planGuard": False}
        self.identity = "org-sales|sales@example.test"
        self.account_digest = self.d.account_digest(
            "org-sales", "sales@example.test",
        )
        self.token_digest = hashlib.sha256(self.token.encode()).hexdigest()

    def _state(self):
        state = self.d.default_state()
        state["claudeTelemetry"] = {"at": self.NOW, "payload": {
            "activeAccountNumber": 1,
            "accounts": [{
                "number": 1, "active": True,
                "usageStatus": "identity-unverified",
            }],
        }}
        state["claudeVerifiedProfiles"] = {"1": {
            "email": "sales@example.test", "organizationUuid": "org-sales",
            "accessTokenDigest": self.token_digest,
        }}
        state.setdefault("claudeLaneBindings", {})[str(self.home)] = {
            "digest": self.account_digest,
            "email": "sales@example.test", "organizationUuid": "org-sales",
            "accessTokenDigest": self.token_digest,
        }
        state["providers"]["claude"]["walled"][str(self.home)] = {
            "accountId": "1", "accountDigest": self.account_digest,
            "observedAt": self.HIT_AT, "resetAt": None,
            "reason": "provider-wall", "fingerprint": "historic-fable-wall",
            "wallKind": "fable", "wallStatus": self.BANNER,
            "resetSource": "unknown",
        }
        return state

    def _fresh_fable_windows(self):
        return (
            self.d.Window("fiveHour", 2.0, self.d.WindowKind.FIVE_HOUR, 4_000.0),
            self.d.Window("sevenDay", 2.0, self.d.WindowKind.WEEKLY, 8_000.0),
            self.d.Window("scoped:Fable", 0.0, self.d.WindowKind.WEEKLY, 8_000.0),
        )

    def _seed_direct_usage(self, state, *, observed_at=None, identity=None, windows=None):
        self.d.record_direct_probe(
            state, self.d._provider_key("claude", "1"),
            self.OBSERVED_AT if observed_at is None else observed_at,
            {}, "success", windows if windows is not None else self._fresh_fable_windows(),
            identity=self.identity if identity is None else identity,
            access_token_digest=self.token_digest,
            clock=FakeSchedulerClock(
                self.OBSERVED_AT if observed_at is None else observed_at,
                self.OBSERVED_AT if observed_at is None else observed_at,
            ),
        )

    def test_fresh_matching_cache_clears_unknown_reset_and_consumes_history(self):
        state = self._state()
        self._seed_direct_usage(state)
        account = self.d.AccountSnapshot(
            "1", self._fresh_fable_windows(), observed_at=self.OBSERVED_AT,
            probe_succeeded_at=self.OBSERVED_AT, credential_usable=True,
            probe_started_at=self.OBSERVED_AT, valid_observation=True,
        )
        collected = self.d.ProviderSnapshot("claude", "1", (account,))

        self.d._reconcile_claude_wall_latches(
            collected, state, self.NOW, self.log, config=self.config,
        )

        self.assertNotIn(str(self.home), state["providers"]["claude"]["walled"])
        self.assertFalse(collected.accounts[0].limit_observed)
        self.assertEqual(1, state["operationalCounters"]["claude_wall_latch_auto_cleared_usage"])
        self.assertTrue(self.d._claude_wall_hit_is_tombstoned_hit(state, {
            "home": str(self.home), "wallStatus": self.BANNER,
            "fingerprint": "historic-fable-wall", "scannedAt": self.HIT_AT,
        }, self.NOW))

    def test_departed_identity_remapped_to_current_slot_clears_with_fresh_headroom(self):
        state = self._state()
        departed_home = Path(self.tempdir.name) / "claude-departed"
        departed_home.mkdir()
        config = {"homes": [str(self.home), str(departed_home)], "planGuard": False}
        state["claudeLaneBindings"][str(self.home)]["digest"] = "replacement-account"
        state["claudeLaneBindings"][str(departed_home)] = {
            "digest": self.account_digest,
        }
        account = self.d.AccountSnapshot(
            "2", self._fresh_fable_windows(), observed_at=self.OBSERVED_AT,
            probe_succeeded_at=self.OBSERVED_AT, credential_usable=True,
            probe_started_at=self.OBSERVED_AT, valid_observation=True,
        )

        self.d._reconcile_claude_wall_latches(
            self.d.ProviderSnapshot("claude", "2", (account,)), state,
            self.NOW, self.log, config=config,
        )

        self.assertNotIn(str(self.home), state["providers"]["claude"]["walled"])
        self.assertEqual(1, state["operationalCounters"]["claude_wall_latch_cleared_by_headroom"])

    def test_latched_collection_preserves_mismatched_token_identity_error(self):
        state = self._state()
        self._seed_direct_usage(state)
        (self.home / ".credentials.json").write_text(json.dumps({
            "claudeAiOauth": {"accessToken": "replacement-fixture-token"},
        }), encoding="utf-8")

        collected = self.d.collect_claude(
            self.config, self.NOW, self.log, state, telemetry=False,
            runtime_config={"probing": {"directMinIntervalSeconds": 900}},
            probe_slots=[],
        )

        account = collected.accounts[0]
        self.assertEqual("usageStatus=identity-unverified", account.error)
        self.assertEqual("walled until n/a", account.probe_error)
        self.assertFalse(account.valid_observation)
        self.d._reconcile_claude_wall_latches(
            collected, state, self.NOW, self.log, config=self.config,
        )
        self.assertIn(str(self.home), state["providers"]["claude"]["walled"])

    def test_wrong_account_stale_error_or_non_fable_evidence_cannot_clear(self):
        cases = {
            "wrong-account": {
                "binding_digest": "different-account",
            },
            "stale": {"observed_at": self.NOW - 901.0},
            "identity-error": {"probe_error": "profile digest mismatch"},
            "latched-diagnostic": {"probe_error": "walled until unknown"},
            "non-fable": {"windows": (
                self.d.Window("fiveHour", 2.0, self.d.WindowKind.FIVE_HOUR, 4_000.0),
                self.d.Window("sevenDay", 2.0, self.d.WindowKind.WEEKLY, 8_000.0),
                self.d.Window("scoped:Other", 0.0, self.d.WindowKind.WEEKLY, 8_000.0),
            )},
        }
        for name, changes in cases.items():
            with self.subTest(case=name):
                state = self._state()
                self._seed_direct_usage(
                    state, observed_at=changes.get("observed_at"),
                    windows=changes.get("windows"),
                )
                if "binding_digest" in changes:
                    state["claudeLaneBindings"][str(self.home)]["digest"] = changes["binding_digest"]
                account = self.d.AccountSnapshot(
                    "1", self._fresh_fable_windows(), observed_at=self.OBSERVED_AT,
                    probe_succeeded_at=self.OBSERVED_AT, credential_usable=True,
                    probe_started_at=self.OBSERVED_AT, valid_observation=True,
                    probe_error=changes.get("probe_error"),
                )
                if name == "stale":
                    account = self.d.dataclasses.replace(
                        account, observed_at=self.NOW - 901.0,
                        probe_succeeded_at=self.NOW - 901.0,
                    )
                elif name == "non-fable":
                    account = self.d.dataclasses.replace(account, windows=changes["windows"])

                self.d._reconcile_claude_wall_latches(
                    self.d.ProviderSnapshot("claude", "1", (account,)), state,
                    self.NOW, self.log, config=self.config,
                )

                self.assertIn(str(self.home), state["providers"]["claude"]["walled"])
                self.assertEqual(0, state["operationalCounters"]["claude_wall_latch_cleared_by_headroom"])
