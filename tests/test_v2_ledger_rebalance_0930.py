"""Wall episode outcomes and idle rebalance admission."""
import json
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "daemon"))
import subswitchd as d

UUID = "123e4567-e89b-12d3-a456-426614174000"
WALL = (ROOT / "tests/fixtures/v2-wall-0929/pane-4313.txt").read_text()


class WallLedger(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        config_root_patch = patch.object(d, "CONFIG_ROOT", self.root)
        config_root_patch.start()
        self.addCleanup(config_root_patch.stop)
        self.enterContext(patch.dict(os.environ, {"SUBSWITCH_ALERT_COMMAND": "/bin/true"}))
        self.state = d.default_state()
        self.log = Mock()
        self.hit = {"pane": "%1", "session": "program", "sessionId": UUID,
                    "home": "/source", "screenCapture": WALL, "wallKind": "session",
                    "wallStatus": d._claude_wall_match(WALL).banner}

    def events(self):
        return [json.loads(line) for line in (self.root / "walls.jsonl").read_text().splitlines()]

    def test_wall_dispatch_progress_and_private_stream(self):
        d._wall_ledger_reconcile([self.hit], self.state, 1000, self.log)
        reservation = {"attemptId": "a", "originalPaneId": "%1", "sessionId": UUID,
                       "inplaceSourceHit": self.hit, "launchDispatchedAt": 1100,
                       "targetHome": "/target", "replacementAgentPid": "88",
                       "progressObservation": {"status": "prepared"}}
        self.state["claudeReplacementReservations"] = {"a": reservation}
        d._wall_ledger_reconcile([self.hit], self.state, 1100, self.log)
        reservation["progressObservation"] = {"status": "confirmed", "progressObservedAt": 1140}
        d._wall_ledger_reconcile([], self.state, 1140, self.log)
        d._wall_ledger_reconcile([], self.state, 1200, self.log)
        self.assertEqual(["wall-seen", "move-dispatched", "progress"],
                         [event["event"] for event in self.events()])
        self.assertEqual(0o600, (self.root / "walls.jsonl").stat().st_mode & 0o777)
        self.assertEqual("/target", self.events()[-1]["targetHome"])

    def test_manual_move_and_alert_deadlines_only_once(self):
        self.hit.update(claudePid="88", agentStartedAt=900)
        d._wall_ledger_reconcile([self.hit], self.state, 1000, self.log)
        with patch.object(d, "_whatsapp_alert", return_value=True) as alert, \
             patch.object(d, "_live_claude_processes_with_uuid", return_value=["88"]), \
             patch.object(d, "_inventory_claude_process_argv", return_value=(["claude"], "/source")):
            d._wall_ledger_reconcile([self.hit], self.state, 1180, self.log, lambda: {})
            d._wall_ledger_reconcile([self.hit], self.state, 1200, self.log, lambda: {})
            self.assertEqual(1, alert.call_count)
        self.assertEqual(1, [e["event"] for e in self.events()].count("alert"))
        self.assertIn("pane=%1", alert.call_args.args[0])
        self.assertIn("uuid=" + UUID, alert.call_args.args[0])

        other = dict(self.hit, pane="%2", sessionId="223e4567-e89b-12d3-a456-426614174000")
        d._wall_ledger_reconcile([other], self.state, 1300, self.log)
        with patch.object(d, "_live_claude_processes_with_uuid",
                          side_effect=lambda uuid, *_: ["99"] if uuid == other["sessionId"] else []), \
             patch.object(d, "_inventory_claude_process_argv", return_value=(["claude"], "/other")), \
             patch.object(d, "_claude_source_process_exited", return_value=True):
            d._wall_ledger_reconcile([], self.state, 1310, self.log, lambda: {})
        resolved = [e for e in self.events() if e["event"] == "resolved-other"]
        self.assertEqual(1, len(resolved))
        self.assertEqual(("manual-move", "manual"), (resolved[0]["reason"], resolved[0]["actor"]))

    def test_alert_after_dispatch_without_progress(self):
        d._wall_ledger_reconcile([self.hit], self.state, 1000, self.log)
        self.state["claudeReplacementReservations"] = {"a": {
            "attemptId": "a", "originalPaneId": "%1", "sessionId": UUID,
            "inplaceSourceHit": self.hit, "launchDispatchedAt": 1010,
            "targetHome": "/target", "progressObservation": {"status": "prepared"}}}
        with patch.object(d, "_whatsapp_alert", return_value=True) as alert:
            d._wall_ledger_reconcile([self.hit], self.state, 1309, self.log)
            self.assertEqual(0, alert.call_count)
            d._wall_ledger_reconcile([self.hit], self.state, 1310, self.log)
            d._wall_ledger_reconcile([self.hit], self.state, 1400, self.log)
            self.assertEqual(1, alert.call_count)
        self.assertEqual("progress-unobserved", self.events()[-1]["reason"])

    def test_dispatch_after_wall_budget_still_alerts_once(self):
        d._wall_ledger_reconcile([self.hit], self.state, 1000, self.log)
        self.state["claudeReplacementReservations"] = {"late": {
            "attemptId": "late", "originalPaneId": "%1", "sessionId": UUID,
            "inplaceSourceHit": self.hit, "launchDispatchedAt": 1181,
            "targetHome": "/target", "progressObservation": {"status": "prepared"}}}
        with patch.object(d, "_whatsapp_alert", return_value=True) as alert:
            d._wall_ledger_reconcile([self.hit], self.state, 1200, self.log)
            d._wall_ledger_reconcile([self.hit], self.state, 1300, self.log)
            self.assertEqual(1, alert.call_count)
        self.assertEqual(["wall-seen", "move-dispatched", "alert"],
                         [event["event"] for event in self.events()])
        self.assertEqual("move-dispatched-late", self.events()[-1]["reason"])

    def test_scrollback_is_not_new_wall_and_unknown_uuid_alerts(self):
        historical = dict(self.hit, wallStatus="")
        d._wall_ledger_reconcile([historical], self.state, 1000, self.log)
        self.assertFalse((self.root / "walls.jsonl").exists())
        unknown = dict(self.hit, sessionId="")
        with patch.object(d, "_whatsapp_alert", return_value=True) as alert:
            d._wall_ledger_reconcile([unknown], self.state, 1000, self.log)
            d._wall_ledger_reconcile([unknown], self.state, 1180, self.log)
            d._wall_ledger_reconcile([unknown], self.state, 1200, self.log)
            self.assertEqual(1, alert.call_count)
        self.assertEqual("source-uuid-unavailable", self.events()[-1]["reason"])

    def test_missing_capture_stays_pending_but_complete_exit_resolves(self):
        self.hit.update(claudePid="88", agentStartedAt=900)
        d._wall_ledger_reconcile([self.hit], self.state, 1000, self.log)
        missing = dict(self.hit, wallStatus="", screenCapture="")
        with patch.object(d, "_whatsapp_alert", return_value=True) as alert, \
             patch.object(d, "_inventory_process_start_time", return_value=900):
            d._wall_ledger_reconcile([missing], self.state, 1180, self.log,
                                     lambda: {"88": {}})
            self.assertEqual(1, alert.call_count)
        self.assertEqual(["wall-seen", "alert"],
                         [event["event"] for event in self.events()])

        later = dict(self.hit, pane="%2", sessionId="223e4567-e89b-12d3-a456-426614174000")
        d._wall_ledger_reconcile([later], self.state, 1200, self.log)
        self.state["claudePaneScan"] = {"listed": True, "panes": []}
        with patch.object(d, "_claude_source_process_exited", return_value=True):
            d._wall_ledger_reconcile([], self.state, 1210, self.log, lambda: {})
        exited = [event for event in self.events() if event["event"] == "process-exited"]
        self.assertEqual("source-process-exited", exited[-1]["reason"])

    def test_report_counts_real_episode_timings(self):
        now = time.time()
        rows = [
            {"event": "wall-seen", "episode": "a", "at": now - 500},
            {"event": "move-dispatched", "episode": "a", "at": now - 420},
            {"event": "progress", "episode": "a", "at": now - 400},
            {"event": "wall-seen", "episode": "b", "at": now - 300},
            {"event": "refused", "episode": "b", "at": now - 290, "reason": "no-target"},
            {"event": "resolved-other", "episode": "b", "at": now - 280, "actor": "manual"},
            {"event": "wall-seen", "episode": "c", "at": now - 200},
            {"event": "alert", "episode": "c", "at": now - 20},
        ]
        (self.root / "walls.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
        output = subprocess.run([sys.executable, str(ROOT / "bin/walls-report"),
                                 "--config-home", str(self.root), "--since", "24h"],
                                capture_output=True, text=True, check=True).stdout
        self.assertIn("walls=3 moved=1 moved<120s=1 manual_moves=1 alerts=1", output)
        self.assertIn("wall->move p95=80.0s max=80.0s", output)
        self.assertIn("move->progress p95=20.0s max=20.0s", output)
        self.assertIn("no-target=1", output)

    def test_rebalance_progress_and_daily_metric(self):
        self.state["claudeReplacementReservations"] = {"r": {
            "rebalance": True, "attemptId": "r", "originalPaneId": "%1",
            "sessionId": UUID, "inplaceSourceHit": self.hit,
            "launchDispatchedAt": 1010, "targetHome": "/target",
            "replacementAgentPid": "88",
            "progressObservation": {"status": "confirmed", "progressObservedAt": 1050}}}
        d._wall_ledger_reconcile([], self.state, 1060, self.log)
        d._wall_ledger_reconcile([], self.state, 1070, self.log)
        self.assertEqual(["rebalance-dispatched", "progress"],
                         [event["event"] for event in self.events()])
        d._wall_daily_metric(self.state, 1060, self.log)
        d._wall_daily_metric(self.state, 1070, self.log)
        self.assertEqual(1, self.log.write.call_count)
        self.assertIn("Claude wall metric 24h walls=0 moved_lt120=0 p95=- alerts=0",
                      self.log.write.call_args.args[0])

    def test_daily_zero_metric_starts_without_ledger_in_daemon_loop(self):
        d._wall_daily_metric(self.state, 1000, self.log)
        self.log.write.assert_not_called()
        d._wall_daily_metric(self.state, 1000, self.log, force=True)
        d._wall_daily_metric(self.state, 1100, self.log, force=True)
        self.assertEqual(1, self.log.write.call_count)
        self.assertIn("24h walls=0 moved_lt120=0 p95=- alerts=0",
                      self.log.write.call_args.args[0])
