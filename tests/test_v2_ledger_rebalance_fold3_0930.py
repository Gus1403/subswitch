"""Round-three regressions for wall outcomes and rebalance selection."""
import copy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from tests import test_v2_ledger_rebalance_0930 as base

d = base.d
UUID = base.UUID


class WallRoundThree(unittest.TestCase):
    def setUp(self):
        base.WallLedger.setUp(self)

    def events(self):
        return base.WallLedger.events(self)

    def test_unconfigured_and_failed_alerts_warn_and_retry(self):
        d._wall_ledger_reconcile([self.hit], self.state, 1000, self.log)
        with patch.dict(os.environ, {"SUBSWITCH_ALERT_COMMAND": ""}):
            d._wall_ledger_reconcile([self.hit], self.state, 1180, self.log)
        self.assertFalse(self.state["claudePanes"]["%1"]["wallEpisode"].get("alerted"))
        self.assertIn("Claude wall alert undelivered", self.log.write.call_args.args[0])
        self.assertEqual("WARN", self.log.write.call_args.args[1])
        with patch.dict(os.environ, {"SUBSWITCH_ALERT_COMMAND": "/bin/false"}), \
             patch.object(d, "run_command", return_value=(1, "", "failed")):
            d._wall_ledger_reconcile([self.hit], self.state, 1780, self.log)
        self.assertFalse(self.state["claudePanes"]["%1"]["wallEpisode"].get("alerted"))
        self.assertEqual(["wall-seen"], [event["event"] for event in self.events()])
        with patch.dict(os.environ, {"SUBSWITCH_ALERT_COMMAND": "/bin/true"}), \
             patch.object(d, "run_command", return_value=(0, "", "")):
            d._wall_ledger_reconcile([self.hit], self.state, 2380, self.log)
        self.assertEqual(1, [event["event"] for event in self.events()].count("alert"))
        self.assertTrue(self.state["claudePanes"]["%1"]["wallEpisode"]["alerted"])

    def test_installed_daemon_unit_has_alert_delivery_command(self):
        unit = (base.ROOT / "systemd/subswitchd.service").read_text()
        self.assertIn("Environment=SUBSWITCH_ALERT_COMMAND=@REPO@/bin/coord-alert", unit)

    def test_late_dispatch_does_not_repeat_delivered_alert(self):
        d._wall_ledger_reconcile([self.hit], self.state, 1000, self.log)
        with patch.object(d, "_whatsapp_alert", return_value=True) as deliver:
            d._wall_ledger_reconcile([self.hit], self.state, 1180, self.log)
            episode = self.state["claudePanes"]["%1"]["wallEpisode"]
            self.state["claudeReplacementReservations"] = {"late": {
                "attemptId": "late", "originalPaneId": "%1", "sessionId": UUID,
                "inplaceSourceHit": self.hit, "wallEpisodeKey": episode["key"],
                "launchDispatchedAt": 1800, "targetHome": "/target",
                "progressObservation": {"status": "prepared"}}}
            d._wall_ledger_reconcile([self.hit], self.state, 1800, self.log)
        self.assertEqual(1, deliver.call_count)
        self.assertEqual(1, [event["event"] for event in self.events()].count("alert"))

    def test_post_lock_write_skips_newer_episode_and_version(self):
        d._wall_ledger_reconcile([self.hit], self.state, 1000, self.log)
        old = copy.deepcopy(self.state["claudePanes"]["%1"]["wallEpisode"])
        self.state["claudePanes"]["%1"]["rebalanceShadowAt"] = 200
        newer = dict(old, key="newer", seenAt=1100, version=5, alerted=True)
        disk = d.default_state()
        disk["claudePanes"]["%1"] = {"wallEpisode": newer, "rebalanceShadowAt": 300}
        path = self.root / "state.json"
        path.write_text(json.dumps(disk))
        with patch.object(d, "STATE_PATH", path), \
             patch.object(d, "acquire_control_lock", return_value=Mock()), \
             patch.object(d, "release_control_lock"):
            d._persist_wall_ledger_state(self.state)
            self.assertEqual("newer", json.loads(path.read_text())["claudePanes"]["%1"]["wallEpisode"]["key"])
            self.assertEqual(300, json.loads(path.read_text())["claudePanes"]["%1"]["rebalanceShadowAt"])
            disk["claudePanes"]["%1"]["wallEpisode"] = dict(old, version=5, alerted=True)
            path.write_text(json.dumps(disk))
            d._persist_wall_ledger_state(self.state)
            self.assertTrue(json.loads(path.read_text())["claudePanes"]["%1"]["wallEpisode"]["alerted"])
            disk["claudePanes"].pop("%1")
            path.write_text(json.dumps(disk))
            d._persist_wall_ledger_state(self.state)
            self.assertNotIn("%1", json.loads(path.read_text())["claudePanes"])

    def test_wall_clear_closes_after_two_ticks_without_unread_marker(self):
        d._wall_ledger_reconcile([self.hit], self.state, 1000, self.log)
        clear = dict(self.hit, wallStatus="", screenCapture="healthy")
        d._wall_ledger_reconcile([clear], self.state, 1010, self.log, lambda: {})
        self.assertFalse(self.state["claudePanes"]["%1"]["wallEpisode"].get("closed"))
        d._wall_ledger_reconcile([self.hit], self.state, 1020, self.log, lambda: {})
        d._wall_ledger_reconcile([clear], self.state, 1030, self.log, lambda: {})
        d._wall_ledger_reconcile([clear], self.state, 1040, self.log, lambda: {})
        self.assertEqual("wall-cleared", self.events()[-1]["reason"])
        self.assertEqual("resolved-other", self.events()[-1]["event"])
        pane = self.state["claudePanes"]["%1"]
        self.assertTrue(pane["wallEpisode"]["closed"])
        self.assertFalse(any("unread" in key.lower() for key in pane))
        d._wall_ledger_reconcile([self.hit], self.state, 1050, self.log)
        pending = self.state["claudePanes"]["%1"]["wallEpisode"]
        self.state["claudeReplacementReservations"] = {"pending": {
            "attemptId": "pending", "originalPaneId": "%1", "sessionId": UUID,
            "inplaceSourceHit": self.hit, "wallEpisodeKey": pending["key"],
            "status": "inplace-source-exit-pending"}}
        d._wall_ledger_reconcile([clear], self.state, 1060, self.log, lambda: {})
        d._wall_ledger_reconcile([clear], self.state, 1070, self.log, lambda: {})
        self.assertFalse(pending.get("closed"))

    def test_same_refusal_in_new_episode_records_once(self):
        d._wall_ledger_reconcile([self.hit], self.state, 1000, self.log)
        d._claude_wall_move_refusal(self.state, self.log, "%1", UUID, "no-target")
        self.state["claudePanes"]["%1"]["wallEpisode"]["closed"] = True
        d._wall_ledger_reconcile([self.hit], self.state, 1010, self.log)
        d._claude_wall_move_refusal(self.state, self.log, "%1", UUID, "no-target")
        d._claude_wall_move_refusal(self.state, self.log, "%1", UUID, "no-target")
        refused = [event for event in self.events() if event["event"] == "refused"]
        self.assertEqual(2, len(refused))
        self.assertNotEqual(refused[0]["episode"], refused[1]["episode"])
        self.assertEqual("no-target", self.state["claudePanes"]["%1"]["wallEpisode"]["lastRefusalReason"])

    def test_disappeared_panes_alert_then_close_and_drop_with_or_without_tmux_server(self):
        # Round-5 contract: an unresolved wall on a vanished pane is alerted
        # first, then closed as pane-gone, then dropped.
        for result in ((0, "", ""), (1, "", "no server running")):
            with self.subTest(result=result):
                self.state = d.default_state()
                d._wall_ledger_reconcile([self.hit], self.state, 1000, self.log)
                with patch.object(d, "run_command", return_value=result):
                    d.scan_claude_panes(self.state, 1010, self.log, config={})
                episode = self.state["claudePanes"]["%1"]["wallEpisode"]
                self.assertFalse(episode.get("closed"))
                alerts = []
                d._wall_ledger_reconcile([], self.state, 1020, self.log, alert_queue=alerts)
                self.assertEqual("pane-gone-unresolved", alerts[0]["reason"])
                with patch.dict(os.environ, {"SUBSWITCH_ALERT_COMMAND": "/bin/true"}), \
                     patch.object(d, "_whatsapp_alert", return_value=True):
                    d._deliver_wall_alerts(self.state, alerts, self.log)
                d._wall_ledger_reconcile([], self.state, 1030, self.log)
                self.assertTrue(episode.get("closed"))
                self.assertEqual("pane-gone", self.events()[-1]["reason"])
                with patch.object(d, "run_command", return_value=result):
                    d.scan_claude_panes(self.state, 1040, self.log, config={})
                self.assertNotIn("%1", self.state["claudePanes"])

    def test_inventory_is_loaded_once_for_multiple_cleared_episodes(self):
        second = dict(self.hit, pane="%2")
        d._wall_ledger_reconcile([self.hit, second], self.state, 1000, self.log)
        inventory = Mock(return_value={})
        d._wall_ledger_reconcile([], self.state, 1010, self.log, inventory)
        self.assertEqual(1, inventory.call_count)
        inventory = Mock(side_effect=OSError("unavailable"))
        d._wall_ledger_reconcile([], self.state, 1020, self.log, inventory)
        self.assertEqual(1, inventory.call_count)
