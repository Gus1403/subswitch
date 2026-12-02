"""Retired handoffs and process-bound walls must not mask current outages."""
import json
from pathlib import Path
import tempfile
import unittest

from daemon import health


class StaleRecordsTests(unittest.TestCase):
    now = 2000

    def test_abandoned_text_written_handoff_is_not_reported(self):
        state = {"updatedAt": self.now, "claudeReplacementReservations": {
            "attempt": {"paneId": "%1", "handoffStatus": "text-written",
                        "handoffAbandonedAt": 1500,
                        "progressObservation": {"startedAt": 100}}
        }}
        self.assertEqual([], health.assess(state, None, self.now, self.now))

    def test_unabandoned_old_text_written_handoff_remains_reported(self):
        state = {"updatedAt": self.now, "claudeReplacementReservations": {
            "attempt": {"paneId": "%1", "handoffStatus": "text-written",
                        "progressObservation": {"startedAt": 100}}
        }}
        self.assertEqual(["continuation-unconfirmed"],
                         [issue["kind"] for issue in health.assess(
                             state, None, self.now, self.now)])

    def wall_report(self, birth):
        state = {"updatedAt": self.now, "claudePanes": {"%2": {
            "wallRecoveryObligation": {"status": "open", "sessionId": "uuid",
                                       "agentPid": "44", "agentStartedAt": 9,
                                       "observedAt": 100}}}}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "state.json").write_text(json.dumps(state))
            return health.run(root, self.now, liveness=health.Liveness(
                {"%2"}, {"44": birth}, set()))

    def test_wall_obligation_with_pane_but_dead_agent_is_retired(self):
        report = self.wall_report(("absent", None))
        self.assertEqual([], report["issues"])
        self.assertEqual(["claude-wall-recovery:uuid:44"],
                         [item["key"] for item in report["retired"]])

    def test_wall_obligation_with_same_live_agent_remains_reported(self):
        report = self.wall_report(("present", 9))
        self.assertEqual(["claude-wall-recovery-evidence-stale"],
                         [item["kind"] for item in report["issues"]])
        self.assertEqual([], report["retired"])

    def test_fresh_weekly_only_direct_limit_confirms_bound_wall(self):
        home = "/fixture/claude"
        digest = "a" * 64
        state = {"updatedAt": self.now,
                 "claudeLaneBindings": {home: {"digest": digest,
                                               "credentialChangedAt": 1500}},
                 "claudeLaneAccounts": {digest: {"slot": "1", "home": home}},
                 "claudeLaneVerifiedProfiles": {"1": {"digest": digest}},
                 "providers": {"claude": {"walled": {home: {
                     "accountDigest": digest, "observedAt": 100,
                     "wallKind": "usage-limit-dialog-usage"}}}},
                 "probeLedger": {"claude": {"1": {
                     "observed_at": 1900, "source": "direct",
                     "direct_reason": "success", "direct_original_duration": 900,
                     "windows": [{"name": "sevenDay", "used_percent": 100,
                                  "resets_at": 3000}]}}}}
        capacity = []
        self.assertEqual([], health.assess(state, None, self.now, self.now,
                                           capacity=capacity))
        self.assertEqual(["claude-capacity-exhausted"],
                         [item["kind"] for item in capacity])


if __name__ == "__main__":
    unittest.main()
