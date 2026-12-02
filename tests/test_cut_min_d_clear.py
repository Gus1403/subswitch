"""A cleared usage-read latch stays cleared when the tick merges the control file."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "daemon"))
import subswitchd as d

NOW = 1795359600.0
HOME = "/fixture/claude-12"
DIGEST = "a" * 64


class ClearedReadLatch(unittest.TestCase):
    def latch(self, reset):
        return dict(accountId="1", accountDigest=DIGEST, home=HOME, observedAt=NOW - 600,
                    resetAt=reset, wallKind="usage", reason="provider-wall", resetSource="api",
                    usageRead=True, fingerprint="usage:%s:%s" % (DIGEST, NOW - 600), sessions=[])

    def state(self, reset, observed=None, percent=20):
        state = d.default_state()
        provider = state["providers"].setdefault("claude", {})
        provider["walled"] = {HOME: self.latch(reset)}
        provider["exhausted"] = {"1": self.latch(reset)}
        state["claudeLaneBindings"] = {HOME: dict(
            digest=DIGEST, slot=1, email="fixture@example.test",
            organizationUuid="fixture-org", accessTokenDigest="b" * 64)}
        accounts = ()
        if observed is not None:
            accounts = (d.AccountSnapshot("1", (
                d.Window("fivehour", 20, d.WindowKind.FIVE_HOUR, NOW + 3600),
                d.Window("sevenday", percent, d.WindowKind.WEEKLY, NOW + 86400)),
                observed_at=observed, probe_started_at=observed - 1,
                probe_succeeded_at=observed, credential_usable=True),)
            d._probe_ledger(state, "claude")[DIGEST] = dict(
                source="direct", direct_reason="success", observed_at=observed,
                cache_identity=d._identity_digest(d._claude_usage_identity(
                    "fixture-org", "fixture@example.test")))
        return state, d.ProviderSnapshot("claude", "1", accounts)

    def reconcile(self, state, snapshot):
        original = (d._claude_hit_account_id, d._claude_signal_after_identity_change)
        d._claude_hit_account_id = lambda *a, **k: "1"
        d._claude_signal_after_identity_change = lambda *a, **k: True
        try:
            d._reconcile_claude_read_latches(snapshot, state, {"homes": [HOME]}, NOW)
        finally:
            d._claude_hit_account_id, d._claude_signal_after_identity_change = original

    def merge_with_disk(self, state, reset):
        disk = d.default_state()
        provider = disk["providers"].setdefault("claude", {})
        provider["walled"] = {HOME: self.latch(reset)}
        provider["exhausted"] = {"1": self.latch(reset)}
        d._merge_control_walled(state, disk)
        return state["providers"]["claude"]["walled"]

    def test_reset_clearance_survives_the_merge(self):
        state, snapshot = self.state(NOW - 1)
        self.reconcile(state, snapshot)
        self.assertNotIn(HOME, self.merge_with_disk(state, NOW - 1))

    def test_headroom_clearance_survives_the_merge(self):
        state, snapshot = self.state(NOW + 86400, observed=NOW - 5)
        self.reconcile(state, snapshot)
        self.assertNotIn(HOME, self.merge_with_disk(state, NOW + 86400))

    def test_a_later_exhausted_read_latches_again(self):
        state, snapshot = self.state(NOW + 86400, observed=NOW - 5, percent=100)
        self.reconcile(state, snapshot)
        self.assertEqual(NOW - 5, self.merge_with_disk(state, NOW + 86400)[HOME]["observedAt"])


if __name__ == "__main__":
    unittest.main()
