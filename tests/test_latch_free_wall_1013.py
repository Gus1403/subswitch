"""A latch-free wall closes only after newer, token-bound direct usage."""

import hashlib
import json
from pathlib import Path

from tests.test_subswitchd_unit import SubswitchdTestCase


class LatchFreeWall1013Tests(SubswitchdTestCase):
    def setUp(self):
        super().setUp()
        self.home = self.config_root / "claude-home"
        self.home.mkdir(parents=True, mode=0o700)
        self.token = "fixture-current-token"
        self.token_digest = hashlib.sha256(self.token.encode()).hexdigest()
        (self.home / ".credentials.json").write_text(json.dumps({
            "claudeAiOauth": {"accessToken": self.token},
        }))
        (self.home / ".credentials.json").chmod(0o600)
        (self.config_root / "config.json").write_text(json.dumps({
            "claude": {"homes": [str(self.home)], "lanes": []},
        }))
        self.state = self.d.default_state()
        self.iid = self.d.incident_id("claude", str(self.home), "walled-account")
        self.state["incidents"][self.iid] = {
            "provider": "claude", "subject": str(self.home),
            "kind": "walled-account", "status": "open",
            "updatedAt": 100.0, "resetAt": None,
        }
        identity = "fixture-org|fixture@example.test"
        digest = self.d.account_digest("fixture-org", "fixture@example.test")
        self.state.setdefault("claudeLaneBindings", {})[str(self.home)] = {
            "digest": digest, "email": "fixture@example.test",
            "organizationUuid": "fixture-org",
            "accessTokenDigest": self.token_digest, "credentialChangedAt": 110.0,
        }
        self.state.setdefault("claudeLaneVerifiedProfiles", {})["1"] = {
            "digest": digest, "email": "fixture@example.test",
            "organizationUuid": "fixture-org", "accessTokenDigest": self.token_digest,
        }
        self.state["probeLedger"]["claude"]["1"] = {
            "source": "direct", "direct_reason": "success", "observed_at": 150.0,
            "cache_identity": self.d._identity_digest(identity),
            "windows": [{"name": "fiveHour", "used_percent": 10,
                         "kind": "five_hour", "resets_at": 500.0}],
        }

    def evaluate(self, hits=None):
        self.d.evaluate_wall_incidents(
            self.state, hits or [], [], 200.0, self.log, False,
        )
        return self.state["incidents"][self.iid]["status"]

    def test_newer_verified_direct_usage_resolves_latch_free_wall(self):
        self.assertEqual("resolved", self.evaluate())
        self.assertIn("newer verified usage", self.state["incidents"][self.iid]["detail"])

    def test_old_or_different_token_evidence_keeps_wall_open(self):
        self.state["probeLedger"]["claude"]["1"]["observed_at"] = 105.0
        self.assertEqual("open", self.evaluate())
        self.state["probeLedger"]["claude"]["1"]["observed_at"] = 150.0
        self.state["claudeLaneVerifiedProfiles"]["1"]["accessTokenDigest"] = "0" * 64
        self.assertEqual("open", self.evaluate())

    def test_present_latch_keeps_wall_open(self):
        self.state["providers"]["claude"]["walled"][str(self.home)] = {
            "observedAt": 99.0, "reason": "provider-wall",
        }
        self.assertEqual("open", self.evaluate())

    def test_current_wall_hit_keeps_wall_open(self):
        self.assertEqual("open", self.evaluate([{
            "home": str(self.home), "accountId": "1", "wallKind": "usage",
        }]))


if __name__ == "__main__":
    import unittest
    unittest.main()
