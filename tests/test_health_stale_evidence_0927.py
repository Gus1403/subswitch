"""A retained Claude wall is an outage only when work or fleet capacity needs it."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from daemon import health

sys.path.insert(0, str(Path(health.__file__).resolve().parent))
import subswitchd as daemon
import mac_health


class StaleWallEvidenceTests(unittest.TestCase):
    now = 2000

    def fixture(self, root):
        homes = [str(root / "claude-a"), str(root / "claude-b")]
        for home in homes:
            Path(home).mkdir()
        digest = "a" * 64
        state = {
            "updatedAt": self.now,
            "claudeLaneBindings": {homes[0]: {"digest": digest},
                                   homes[1]: {"digest": "b" * 64}},
            "claudeLaneAccounts": {digest: {"slot": "1", "home": homes[0]},
                                   "b" * 64: {"slot": "2", "home": homes[1]}},
            "claudeLaneVerifiedProfiles": {"1": {"digest": digest},
                                           "2": {"digest": "b" * 64}},
            "providers": {"claude": {"walled": {homes[0]: {
                "accountDigest": digest, "accountId": "1", "wallKind": "weekly",
                "observedAt": 100, "pane": "%old"}}}},
            "snapshots": {"claude": {"accounts": [
                {"account_id": str(slot), "observed_at": self.now,
                 "probe_succeeded_at": self.now, "valid_observation": True,
                 "credential_usable": True, "reset_evidence_complete": True,
                 "limit_observed": slot == 1,
                 "windows": [{"name": "fiveHour", "kind": "five_hour",
                              "used_percent": 10, "resets_at": 3000},
                             {"name": "sevenDay", "kind": "weekly",
                              "used_percent": 100 if slot == 1 else 10,
                              "resets_at": 3000}]}
                for slot in (1, 2)]}},
        }
        config = {"claude": {"homes": homes,
                             "thresholds": {"fiveHour": 95, "weekly": 95}}}
        return state, config, homes

    def report(self, root, state, config, live):
        (root / "state.json").write_text(json.dumps(state))
        (root / "config.json").write_text(json.dumps(config))
        return health.run(root, self.now, liveness=live)

    def test_direct_limit_remains_current_through_probe_tick_margin(self):
        with tempfile.TemporaryDirectory() as tmp:
            state, _, homes = self.fixture(Path(tmp))
            latch = state["providers"]["claude"]["walled"][homes[0]]
            state["probeLedger"] = {"claude": {"1": {
                "observed_at": self.now - 950, "source": "direct",
                "reason": "success", "direct_reason": "success",
                "direct_original_duration": 900,
                "call_outcomes": {"direct": {"reason": "success"}},
                "windows": [{"name": "fiveHour", "used_percent": 10,
                             "resets_at": 3000},
                            {"name": "sevenDay", "used_percent": 100,
                             "resets_at": 3000}],
            }}}
            self.assertEqual(self.now - 950,
                             health._current_bound_wall_limit_at(
                                 state, homes[0], latch, self.now, 300))

    def test_matching_direct_read_stamps_capacity_without_moving_wall_hit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state, config, homes = self.fixture(root)
            state["snapshots"]["claude"]["accounts"][0].update(
                observed_at=1950, probe_succeeded_at=1950)
            state["probeLedger"] = {"claude": {"1": {
                "observed_at": 1950, "source": "direct",
                "reason": "success", "direct_reason": "success",
                "call_outcomes": {"direct": {"reason": "success"}},
            }}}
            latch = state["providers"]["claude"]["walled"][homes[0]]
            snapshot = daemon._persisted_provider_snapshot(state, "claude", "")
            daemon._reconcile_claude_wall_latches(
                snapshot, state, self.now, config=config)
            self.assertEqual(100, latch["observedAt"])
            self.assertEqual(1950, latch["capacityObservedAt"])

    def test_later_probe_throttle_keeps_fresh_successful_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            state, _, homes = self.fixture(Path(tmp))
            state["probeLedger"] = {"claude": {"1": {
                "observed_at": 1950, "source": "direct",
                "reason": "http-429", "direct_reason": "success",
                "direct_original_duration": 900,
                "call_outcomes": {"direct": {"reason": "http-429"}},
                "windows": [{"name": "fiveHour", "used_percent": 10,
                             "resets_at": 3000},
                            {"name": "sevenDay", "used_percent": 100,
                             "resets_at": 3000}],
            }}}
            latch = state["providers"]["claude"]["walled"][homes[0]]
            self.assertEqual(1950, health._current_bound_wall_limit_at(
                state, homes[0], latch, self.now, 300))

    def test_stale_idle_wall_with_fleet_capacity_is_informational(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state, config, homes = self.fixture(root)
            report = self.report(root, state, config, health.Liveness(set(), {}, set()))
            self.assertTrue(report["healthy"], report["issues"])
            self.assertEqual([], report["issues"])
            self.assertEqual("claude-capacity-evidence-stale", report["capacity"][0]["kind"])
            self.assertEqual(1900, report["capacity"][0]["ageSeconds"])

    def test_backoff_deferred_idle_wall_stays_capacity_information(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state, config, homes = self.fixture(root)
            state["operationalEvents"] = [{"id": "throttle", "type": "http_429",
                                           "provider": "claude", "at": 1500}]
            state["probeLedger"] = {"claude": {"1": {
                "reason": "http-429", "backoff_until_wall": 5100,
                "last_outcome_clock": {"wall": 1500},
            }}}
            report = self.report(root, state, config,
                                 health.Liveness(set(), {}, set()))
            self.assertEqual(["provider-throttled"],
                             [item["kind"] for item in report["issues"]])
            self.assertIn("claude-capacity-evidence-stale",
                          [item["kind"] for item in report["capacity"]])

    def test_stale_wall_with_live_process_is_issue(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state, config, homes = self.fixture(root)
            report = self.report(root, state, config,
                                 health.Liveness(set(), {}, {homes[0]}))
            self.assertFalse(report["healthy"])
            self.assertIn("claude-capacity-evidence-stale",
                          [item["kind"] for item in report["issues"]])

    def test_stale_wall_with_bound_live_pane_is_issue(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state, config, homes = self.fixture(root)
            state["claudePanes"] = {"%live": {"boundHome": homes[0]}}
            report = self.report(root, state, config,
                                 health.Liveness({"%live"}, {}, set()))
            self.assertFalse(report["healthy"])
            self.assertIn("claude-capacity-evidence-stale",
                          [item["kind"] for item in report["issues"]])

    def test_live_recorded_pane_without_binding_detail_is_issue(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state, config, _ = self.fixture(root)
            report = self.report(root, state, config,
                                 health.Liveness({"%old"}, {}, set()))
            self.assertFalse(report["healthy"])
            self.assertIn("claude-capacity-evidence-stale",
                          [item["kind"] for item in report["issues"]])

    def test_stale_wall_without_fleet_capacity_is_issue(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state, config, _ = self.fixture(root)
            state["snapshots"]["claude"]["accounts"][1]["limit_observed"] = True
            report = self.report(root, state, config, health.Liveness(set(), {}, set()))
            self.assertFalse(report["healthy"])
            self.assertIn("claude-capacity-evidence-stale",
                          [item["kind"] for item in report["issues"]])

    def test_pre_rebind_snapshot_cannot_prove_spare_fleet_capacity(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state, config, homes = self.fixture(root)
            state["claudeLaneBindings"][homes[1]]["credentialChangedAt"] = self.now + 1
            report = self.report(root, state, config, health.Liveness(set(), {}, set()))
            self.assertFalse(report["healthy"])
            self.assertIn("claude-capacity-evidence-stale",
                          [item["kind"] for item in report["issues"]])

    def test_unknown_holder_evidence_is_issue(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state, config, _ = self.fixture(root)
            report = self.report(root, state, config,
                                 health.Liveness(None, {}, None))
            self.assertFalse(report["healthy"])
            self.assertIn("claude-capacity-evidence-stale",
                          [item["kind"] for item in report["issues"]])

    def test_mac_adapter_uses_same_idle_stale_classification(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state, config, _ = self.fixture(root)
            (root / "state.json").write_text(json.dumps(state))
            (root / "config.json").write_text(json.dumps(config))
            with patch.object(mac_health, "collect_liveness",
                              return_value=health.Liveness(set(), {}, set())):
                report = mac_health.observe(root, self.now)
            self.assertTrue(report["healthy"], report["issues"])

    def test_mac_unknown_holder_keeps_capacity_category(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state, config, _ = self.fixture(root)
            (root / "state.json").write_text(json.dumps(state))
            (root / "config.json").write_text(json.dumps(config))
            with patch.object(mac_health, "collect_liveness",
                              return_value=health.Liveness(None, {}, None)):
                report = mac_health.observe(root, self.now)
            self.assertFalse(report["healthy"])
            self.assertEqual("claude-capacity-evidence-stale", report["issues"][0]["kind"])


if __name__ == "__main__":
    unittest.main()
