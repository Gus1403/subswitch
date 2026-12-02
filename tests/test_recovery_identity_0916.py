"""Focused identity/provenance regressions for the 2026-09-16 Forge repair."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "daemon"))

import claude_lanes
import policy
import subswitchd


class RecoveryIdentityTests(unittest.TestCase):
    def test_provider_proved_same_token_recovers_continuity_after_unknown_observation(self):
        """A probe outage is not a credential-generation change by itself."""
        digest = claude_lanes.account_digest("org-1", "owner@example.test")
        previous = {
            "status": "identity-unknown",
            "digest": digest,
            "organizationUuid": "org-1",
            "email": "owner@example.test",
            "accessTokenDigest": "same-token",
            "accountIdentityChangedAt": 100.0,
        }

        retained = claude_lanes.binding_account_state(
            previous, digest, "same-token", 200.0,
        )

        self.assertEqual(100.0, retained["accountIdentityChangedAt"])

    def test_changed_token_after_unknown_observation_starts_a_new_generation(self):
        digest = claude_lanes.account_digest("org-1", "owner@example.test")
        previous = {
            "status": "identity-unknown",
            "digest": digest,
            "organizationUuid": "org-1",
            "email": "owner@example.test",
            "accessTokenDigest": "old-token",
            "accountIdentityChangedAt": 100.0,
        }

        renewed = claude_lanes.binding_account_state(
            previous, digest, "new-token", 200.0,
        )

        self.assertEqual(200.0, renewed["accountIdentityChangedAt"])

    def test_owned_refresh_receipt_requires_exact_proved_transition(self):
        digest = claude_lanes.account_digest("org-1", "owner@example.test")
        previous = {
            "digest": digest,
            "organizationUuid": "org-1",
            "email": "owner@example.test",
            "accessTokenDigest": "a" * 64,
            "accountIdentityChangedAt": 100.0,
        }
        receipt = {
            "fromAccessTokenDigest": "a" * 64,
            "toAccessTokenDigest": "b" * 64,
            "digest": digest,
            "organizationUuid": "org-1",
            "email": "owner@example.test",
            "accountIdentityChangedAt": 100.0,
            "completedAt": 150.0,
        }
        retained = claude_lanes.owned_refresh_provenance(previous, receipt, "b" * 64, 200.0)
        self.assertEqual(100.0, retained["accountIdentityChangedAt"])
        self.assertEqual(150.0, retained["credentialChangedAt"])
        for changed_previous, changed_receipt, token in (
            ({**previous, "accessTokenDigest": "c" * 64}, receipt, "b" * 64),
            (previous, None, "b" * 64),
            (previous, receipt, "c" * 64),
            (previous, {**receipt, "completedAt": 201.0}, "b" * 64),
            (previous, {**receipt, "digest": "d" * 64}, "b" * 64),
        ):
            with self.subTest(token=token, receipt=bool(changed_receipt)):
                self.assertIsNone(claude_lanes.owned_refresh_provenance(
                    changed_previous, changed_receipt, token, 200.0,
                ))

    def test_credential_receipt_never_proves_a_missing_or_foreign_landing(self):
        digest = claude_lanes.account_digest("org-1", "owner@example.test")
        previous = {
            "digest": digest,
            "organizationUuid": "org-1",
            "email": "owner@example.test",
            "accessTokenDigest": "a" * 64,
            "accountIdentityChangedAt": 100.0,
        }
        receipt = {
            "fromAccessTokenDigest": "a" * 64,
            "toAccessTokenDigest": "b" * 64,
            "digest": digest,
            "organizationUuid": "org-1",
            "email": "owner@example.test",
            "accountIdentityChangedAt": 100.0,
            "completedAt": 150.0,
        }
        retained = claude_lanes.owned_refresh_provenance(previous, receipt, "b" * 64, 200.0)
        self.assertEqual(100.0, retained["accountIdentityChangedAt"])
        for source, landed in (
            (previous, "a" * 64),
            (previous, "c" * 64),
            ({**previous, "accessTokenDigest": "c" * 64}, "b" * 64),
        ):
            with self.subTest(landed=landed, source=source.get("status", "known")):
                self.assertIsNone(claude_lanes.owned_refresh_provenance(
                    source, receipt, landed, 200.0,
                ))

    def test_owned_receipt_retains_exact_known_tuple_through_probe_unknown(self):
        digest = claude_lanes.account_digest("org-1", "owner@example.test")
        previous = {
            "status": "identity-unknown", "digest": digest,
            "organizationUuid": "org-1", "email": "owner@example.test",
            "accessTokenDigest": "a" * 64, "accountIdentityChangedAt": 100.0,
        }
        receipt = {
            "fromAccessTokenDigest": "a" * 64, "toAccessTokenDigest": "b" * 64,
            "digest": digest, "organizationUuid": "org-1", "email": "owner@example.test",
            "accountIdentityChangedAt": 100.0, "completedAt": 150.0,
        }
        retained = claude_lanes.owned_refresh_provenance(previous, receipt, "b" * 64, 200.0)
        self.assertEqual(100.0, retained["accountIdentityChangedAt"])

    def test_launcher_and_daemon_use_shared_claude_freshness_policy(self):
        import importlib.util
        from pathlib import Path

        spec = importlib.util.spec_from_file_location(
            "claude_pointer_freshness_0916",
            Path(__file__).parents[1] / "bin" / "claude_pointer.py",
        )
        pointer = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(pointer)

        cases = (
            ({}, 1200.0),
            ({"pollSeconds": "bad", "probing": {
                "directMinIntervalSeconds": float("inf"),
                "observationFreshnessSeconds": float("nan"),
            }}, 1200.0),
            ({"pollSeconds": 30, "probing": {
                "directMinIntervalSeconds": 1200,
                "observationFreshnessSeconds": 1250,
            }}, 1500.0),
            ({"pollSeconds": 3601, "probing": {
                "directMinIntervalSeconds": 1800,
                "observationFreshnessSeconds": 10000,
            }}, 10000.0),
            # Existing float coercion treats bool as a finite number before
            # the direct/poll/freshness clamps; retain that exact behavior.
            ({"pollSeconds": True, "probing": {
                "directMinIntervalSeconds": True,
                "observationFreshnessSeconds": True,
            }}, 1200.0),
        )
        for config, expected in cases:
            with self.subTest(config=config):
                self.assertEqual(expected, policy.claude_observation_freshness_seconds(config))
                self.assertEqual(expected, subswitchd.observation_freshness_seconds(config, "claude"))
                self.assertEqual(expected, pointer._observation_freshness_seconds(config))


if __name__ == "__main__":
    unittest.main()
