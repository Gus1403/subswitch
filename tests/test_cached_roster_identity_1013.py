"""Cached Claude roster may carry usage only for its current proven token."""

import hashlib
import importlib.util
import json
import sys
import time
from pathlib import Path

from tests.test_subswitchd_unit import SubswitchdTestCase


class CachedRosterIdentity1013Tests(SubswitchdTestCase):
    def setUp(self):
        super().setUp()
        self.home = self.config_root / "claude-home"
        self.home.mkdir(parents=True, mode=0o700)
        self.token = "fixture-current-token"
        self.token_digest = hashlib.sha256(self.token.encode()).hexdigest()
        self.identity_digest = self.d.account_digest("fixture-org", "fixture@example.test")
        (self.home / ".credentials.json").write_text(json.dumps({
            "email": "fixture@example.test", "organizationUuid": "fixture-org",
            "claudeAiOauth": {"accessToken": self.token},
        }))
        (self.home / ".credentials.json").chmod(0o600)
        (self.config_root / "config.json").write_text(json.dumps({
            "claude": {"homes": [str(self.home)], "lanes": []},
        }))
        (self.config_root / "claude-current").write_text(str(self.home) + "\n")
        (self.config_root / "claude-current").chmod(0o600)
        self.now = time.time()
        self.state = {
            "claudeTelemetry": {"homes": [str(self.home)]},
            "claudeLaneBindings": {str(self.home): {
                "digest": self.identity_digest, "email": "fixture@example.test",
                "organizationUuid": "fixture-org",
                "accessTokenDigest": self.token_digest,
                "credentialChangedAt": self.now - 60,
                "accountIdentityChangedAt": self.now - 60,
            }},
            "claudeLaneVerifiedProfiles": {"1": {
                "digest": self.identity_digest, "email": "fixture@example.test",
                "organizationUuid": "fixture-org",
                "accessTokenDigest": self.token_digest, "at": self.now - 60,
            }},
        }
        (self.config_root / "claude-usage-cache.json").write_text(json.dumps({
            str(self.home): {"observedAt": self.now - 10,
                             "email": "fixture@example.test",
                             "organizationUuid": "fixture-org", "usage": {
                "fiveHour": {"pct": 12, "resetsAt": None}, "scoped": [],
            }},
        }))
        spec = importlib.util.spec_from_file_location(
            "cached_roster_1013", Path(__file__).resolve().parents[1] / "bin" / "claude_pointer.py"
        )
        self.pointer = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = self.pointer
        self.addCleanup(sys.modules.pop, spec.name, None)
        spec.loader.exec_module(self.pointer)

    def roster(self):
        (self.config_root / "state.json").write_text(json.dumps(self.state))
        return self.pointer.render_cached_cswap_json()["accounts"][0]

    def test_current_token_proof_serves_cached_usage(self):
        record = self.roster()
        self.assertEqual(self.token_digest, record.get("accessTokenDigest"))
        self.assertEqual("ok", record["usageStatus"])
        self.assertEqual(12, record["usage"]["fiveHour"]["pct"])
        self.assertNotIn(self.token, str(record))

    def test_old_token_or_old_observation_stays_unknown(self):
        self.state["claudeLaneBindings"][str(self.home)]["accessTokenDigest"] = "0" * 64
        record = self.roster()
        self.assertNotIn("accessTokenDigest", record)
        self.assertNotIn("usage", record)
        self.state["claudeLaneBindings"][str(self.home)]["accessTokenDigest"] = self.token_digest
        self.state["claudeLaneBindings"][str(self.home)]["credentialChangedAt"] = self.now - 5
        record = self.roster()
        self.assertNotIn("usage", record)
        self.state["claudeLaneBindings"][str(self.home)]["credentialChangedAt"] = self.now - 60
        self.state["claudeLaneVerifiedProfiles"]["1"]["accessTokenDigest"] = "0" * 64
        record = self.roster()
        self.assertNotIn("accessTokenDigest", record)
        self.assertNotIn("usage", record)

    def test_slot_ledger_merge_requires_current_identity(self):
        (self.config_root / "claude-usage-cache.json").write_text("{}")
        self.state["probeLedger"] = {"claude": {"1": {
            "source": "direct", "direct_reason": "success",
            "observed_at": self.now - 10,
            "cache_identity": self.d._identity_digest(
                "fixture-org|fixture@example.test"
            ),
            "windows": [{"name": "fiveHour", "used_percent": 12,
                         "resets_at": self.now + 3600},
                        {"name": "sevenDay", "used_percent": 18,
                         "resets_at": self.now + 86400}],
        }}}
        record = self.roster()
        self.assertEqual("ok", record["usageStatus"])
        self.assertEqual(self.token_digest, record.get("accessTokenDigest"))
        self.state["probeLedger"]["claude"]["1"]["cache_identity"] = "0" * 64
        (self.config_root / "claude-usage-cache.json").write_text("{}")
        record = self.roster()
        self.assertNotIn("usage", record)


if __name__ == "__main__":
    import unittest
    unittest.main()
