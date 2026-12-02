"""Operational health separates account capacity from failed rotation."""
import json
from datetime import datetime, timezone
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from daemon import health

sys.path.insert(0, str(Path(health.__file__).resolve().parent))
import subswitchd as daemon


UUID = "123e4567-49ce-4b43-844d-d3425651b942"


class HealthCapacityTests(unittest.TestCase):
    def fixture(self, root):
        homes = [str(root / "claude-a"), str(root / "claude-b")]
        for home in homes:
            Path(home).mkdir()
        accounts = []
        for slot in (1, 2):
            accounts.append({"account_id": str(slot), "observed_at": 1000,
                             "probe_succeeded_at": 1000, "valid_observation": True,
                             "credential_usable": True, "reset_evidence_complete": True,
                             "limit_observed": slot == 1,
                             "windows": [{"name": "fiveHour", "kind": "five_hour",
                                          "used_percent": 10, "resets_at": 2000},
                                         {"name": "sevenDay", "kind": "weekly",
                                          "used_percent": 100 if slot == 1 else 10,
                                          "resets_at": 2000}]})
        digests = ["a" * 64, "b" * 64]
        state = {"updatedAt": 1000, "claudeLaneBindings": {home: {"digest": digests[i]}
                                                              for i, home in enumerate(homes)},
                 "claudeLaneAccounts": {digests[i]: {"slot": str(i + 1), "home": home}
                                        for i, home in enumerate(homes)},
                 "claudeLaneVerifiedProfiles": {str(i + 1): {"digest": digests[i]}
                                                 for i in range(2)},
                 "snapshots": {"claude": {"accounts": accounts}},
                 "providers": {"claude": {"walled": {
                     homes[0]: {"observedAt": 999, "pane": "%1"}}}}}
        config = {"claude": {"homes": homes, "thresholds": {"fiveHour": 95, "weekly": 95}}}
        return state, config, homes

    def report(self, root, state, config, panes=None):
        (root / "state.json").write_text(json.dumps(state))
        (root / "config.json").write_text(json.dumps(config))
        live = health.Liveness(set() if panes is None else set(panes), {}, set())
        return health.run(root, 1000, liveness=live)

    def test_walled_home_with_working_rotation_is_healthy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state, config, homes = self.fixture(root)
            report = self.report(root, state, config)
            self.assertTrue(report["healthy"], report["issues"])
            self.assertEqual([], report["issues"])
            self.assertEqual([homes[0]], [entry["subject"] for entry in report["capacity"]])

    def test_current_unmoved_wall_beyond_daemon_window_is_unhealthy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state, config, homes = self.fixture(root)
            state["claudePaneScan"] = {"at": 999, "listed": True,
                                       "panes": ["%1"], "capturedPanes": ["%1"]}
            state["claudePanes"] = {"%1": {"boundHome": homes[0], "lastCaptureAt": 999}}
            state["stuckPanes"] = {"claude:%1": {"provider": "claude", "pane": "%1",
                                                  "home": homes[0], "wallCurrent": True,
                                                  "stuckSince": 300}}
            report = self.report(root, state, config, {"%1"})
            self.assertFalse(report["healthy"])
            self.assertIn("claude-wall-rotation-stalled", [x["kind"] for x in report["issues"]])

    def test_all_bound_homes_exhausted_is_unhealthy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state, config, homes = self.fixture(root)
            state["snapshots"]["claude"]["accounts"][1]["limit_observed"] = True
            state["providers"]["claude"]["walled"][homes[1]] = {"observedAt": 999}
            report = self.report(root, state, config)
            self.assertFalse(report["healthy"])
            self.assertIn("claude-fleet-exhausted", [x["kind"] for x in report["issues"]])

    def test_stale_limits_do_not_claim_current_fleet_exhaustion(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state, config, homes = self.fixture(root)
            for account in state["snapshots"]["claude"]["accounts"]:
                account.update(limit_observed=True, observed_at=-10000,
                               probe_succeeded_at=-10000)
            state["providers"]["claude"]["walled"] = {
                home: {"observedAt": -10000} for home in homes}
            report = self.report(root, state, config)
            self.assertNotIn("claude-fleet-exhausted",
                             [item["kind"] for item in report["issues"]])
            self.assertIn("claude-capacity-evidence-stale",
                          [item["kind"] for item in report["issues"]])

    def test_stale_idle_wall_with_other_capacity_is_informational(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state, config, homes = self.fixture(root)
            state["providers"]["claude"]["walled"][homes[0]]["observedAt"] = 300
            report = self.report(root, state, config)
            self.assertTrue(report["healthy"], report["issues"])
            self.assertIn("claude-capacity-evidence-stale", [x["kind"] for x in report["capacity"]])

    def test_old_identity_wall_does_not_exhaust_new_bound_occupant(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state, config, homes = self.fixture(root)
            state["providers"]["claude"]["walled"][homes[1]] = {
                "observedAt": 999, "accountDigest": "a" * 64}
            self.assertNotIn("claude-fleet-exhausted",
                             [item["kind"] for item in self.report(root, state, config)["issues"]])

    def test_fable_only_limits_leave_other_model_capacity(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state, config, homes = self.fixture(root)
            state["providers"]["claude"]["walled"] = {}
            for account in state["snapshots"]["claude"]["accounts"]:
                account.update(limit_observed=True, limit_kind="fable")
            report = self.report(root, state, config)
            self.assertNotIn("claude-fleet-exhausted",
                             [item["kind"] for item in report["issues"]])

    def test_pre_rebind_limit_does_not_exhaust_new_credential(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state, config, homes = self.fixture(root)
            state["providers"]["claude"]["walled"] = {}
            state["snapshots"]["claude"]["accounts"][1]["limit_observed"] = True
            state["claudeLaneBindings"][homes[1]]["credentialChangedAt"] = 1001
            report = self.report(root, state, config)
            self.assertNotIn("claude-fleet-exhausted",
                             [item["kind"] for item in report["issues"]])

    def test_unreadable_fleet_assessment_fails_toward_reporting(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state, config, _ = self.fixture(root)
            with patch.object(daemon, "_coord_usable_homes", side_effect=ValueError("bad roster")):
                report = self.report(root, state, config)
            self.assertFalse(report["healthy"])
            self.assertIn("claude-fleet-capacity-unreadable",
                          [item["key"] for item in report["issues"]])

    def test_bad_config_does_not_hide_state_issues(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "state.json").write_text(json.dumps({"updatedAt": 1000,
                "operationalEvents": [{"type": "http_429", "provider": "claude",
                                       "at": 999, "id": "rate"}]}))
            (root / "config.json").write_text("{bad")
            result = health.run(root, 1000)
            self.assertEqual({"provider-throttled", "state-unreadable"},
                             {item["kind"] for item in result["issues"]})

    def replacement(self, root):
        old, new = root / "old", root / "new"
        for home in (old, new):
            (home / "projects" / "project").mkdir(parents=True)
        old_path = old / "projects" / "project" / (UUID + ".jsonl")
        old_path.write_text("\n")
        new_path = new / "projects" / "project" / (UUID + ".jsonl")
        row = {"type": "assistant", "sessionId": UUID,
               "timestamp": datetime.fromtimestamp(1001, timezone.utc).isoformat(),
               "message": {"role": "assistant", "model": "claude-opus-5-5",
                           "id": "msg_123", "content": [{"type": "text", "text": "continued"}]}}
        new_path.write_text("\n" + json.dumps(row) + "\n")
        info = old_path.stat()
        state = {"updatedAt": 1200, "claudeReplacementReservations": {"one": {
            "sessionId": UUID, "paneId": "%1", "targetHome": str(old),
            "replacementAgentPid": "42", "replacementAgentStartedAt": 10,
            "handoffPending": True, "status": "completed-with-note",
            "progressObservation": {"status": "prepared", "sessionId": UUID,
                                    "startedAt": 800, "transcriptPath": str(old_path),
                                    "device": info.st_dev, "inode": info.st_ino,
                                    "offset": info.st_size}}}}
        inventory = {"43": {"claude": True, "argv": ["/usr/bin/claude", "--resume", UUID],
                            "environment": ["CLAUDE_CONFIG_DIR=" + str(new)],
                            "start_time": 11, "open_paths": [str(new_path)]}}
        return state, inventory, new_path

    def test_continued_uuid_in_other_home_retires_with_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state, inventory, new_path = self.replacement(root)
            (root / "state.json").write_text(json.dumps(state))
            with patch.object(daemon, "_system_claude_inventory_source", return_value=inventory), \
                 patch.object(daemon, "_direct_process_birth", return_value=("present", 11)):
                result = health.run(root, 1200, liveness=health.Liveness({"%1"}, {}, set()))
            self.assertTrue(result["healthy"], result["issues"])
            self.assertEqual([], result["issues"])
            retired = result["retired"][0]
            self.assertEqual("session-continued-elsewhere", retired["reason"])
            self.assertEqual(("43", 11, str(new_path)),
                             (retired["holderPid"], retired["holderBirth"], retired["transcriptPath"]))
            self.assertGreater(retired["byteGrowth"], 0)

    def test_unknown_liveness_does_not_retire_replacement(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state, inventory, _ = self.replacement(root)
            (root / "state.json").write_text(json.dumps(state))
            with patch.object(daemon, "_system_claude_inventory_source", side_effect=OSError("unknown")):
                result = health.run(root, 1200, liveness=health.Liveness({"%1"}, {}, set()))
            self.assertFalse(result["healthy"])
            self.assertEqual("continuation-unconfirmed", result["issues"][0]["kind"])

    def test_two_observed_uuid_holders_stay_unconfirmed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state, inventory, _ = self.replacement(root)
            inventory["44"] = dict(inventory["43"], start_time=12)
            (root / "state.json").write_text(json.dumps(state))
            with patch.object(daemon, "_system_claude_inventory_source", return_value=inventory), \
                 patch.object(daemon, "_direct_process_birth", return_value=("present", 11)):
                report = health.run(root, 1200, liveness=health.Liveness({"%1"}, {}, set()))
            self.assertFalse(report["healthy"])
            self.assertEqual("continuation-unconfirmed", report["issues"][0]["kind"])

    def test_nonmatching_history_prefix_cannot_prove_growth(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state, inventory, new_path = self.replacement(root)
            new_path.write_text("x" + new_path.read_text()[1:])
            (root / "state.json").write_text(json.dumps(state))
            with patch.object(daemon, "_system_claude_inventory_source", return_value=inventory), \
                 patch.object(daemon, "_direct_process_birth", return_value=("present", 11)):
                result = health.run(root, 1200, liveness=health.Liveness({"%1"}, {}, set()))
            self.assertFalse(result["healthy"])
            self.assertEqual("continuation-unconfirmed", result["issues"][0]["kind"])

    def test_unreadable_holder_transcript_stays_unconfirmed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state, inventory, new_path = self.replacement(root)
            new_path.unlink()
            (root / "state.json").write_text(json.dumps(state))
            with patch.object(daemon, "_system_claude_inventory_source", return_value=inventory), \
                 patch.object(daemon, "_direct_process_birth", return_value=("present", 11)):
                result = health.run(root, 1200, liveness=health.Liveness({"%1"}, {}, set()))
            self.assertFalse(result["healthy"])
            self.assertEqual("continuation-unconfirmed", result["issues"][0]["kind"])

    def test_daemon_observer_follows_uuid_into_nonshared_home(self):
        with tempfile.TemporaryDirectory() as tmp:
            state, inventory, new_path = self.replacement(Path(tmp))
            reservation = state["claudeReplacementReservations"]["one"]
            class Log:
                def write(self, *args):
                    pass
            observed = daemon._observe_claude_replacement_external_progress(
                reservation, 1200, inventory, Log())
            self.assertTrue(observed)
            receipt = reservation["handoffReconciliation"]
            self.assertEqual(str(new_path), receipt["transcript"]["path"])
            self.assertFalse(receipt["automaticRecovery"])
            self.assertTrue(daemon._claude_external_progress_observed(reservation))
            self.assertFalse(daemon._observe_claude_replacement_external_progress(
                reservation, 1201, inventory, Log()))

    def test_new_pid_in_same_home_is_terminal_external_progress(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state, inventory, new_path = self.replacement(root)
            reservation = state["claudeReplacementReservations"]["one"]
            old_path = Path(reservation["progressObservation"]["transcriptPath"])
            old_path.write_bytes(new_path.read_bytes())
            inventory["43"]["environment"] = ["CLAUDE_CONFIG_DIR=" + str(old_path.parents[2])]
            inventory["43"]["open_paths"] = [str(old_path)]
            class Log:
                def write(self, *args):
                    pass
            self.assertTrue(daemon._observe_claude_replacement_external_progress(
                reservation, 1200, inventory, Log()))
            self.assertTrue(daemon._claude_external_progress_observed(reservation))
            (root / "state.json").write_text(json.dumps(state))
            with patch.object(daemon, "_system_claude_inventory_source", return_value=inventory), \
                 patch.object(daemon, "_direct_process_birth", return_value=("present", 11)):
                result = health.run(root, 1200, liveness=health.Liveness({"%1"}, {}, set()))
            self.assertTrue(result["healthy"], result["issues"])
            self.assertEqual("43", result["retired"][0]["holderPid"])

    def test_external_move_does_not_credit_daemon_handoff(self):
        with tempfile.TemporaryDirectory() as tmp:
            state, inventory, _ = self.replacement(Path(tmp))
            reservation = state["claudeReplacementReservations"]["one"]
            reservation["handoffStatus"] = "sent"
            class Log:
                def write(self, *args):
                    pass
            self.assertFalse(daemon._confirm_claude_replacement_progress(
                reservation, state, 1200, Log(), inventory))
            self.assertEqual("prepared", reservation["progressObservation"]["status"])


if __name__ == "__main__":
    unittest.main()
