"""Regressions for the final wall ledger and rebalance review fold."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from tests import test_v2_ledger_rebalance_0930 as base

d = base.d
UUID = base.UUID


class WallRoundFour(unittest.TestCase):
    def setUp(self):
        base.WallLedger.setUp(self)

    def events(self):
        return base.WallLedger.events(self)

    def test_listed_pane_with_unresolved_owner_keeps_episode_and_progress(self):
        d._wall_ledger_reconcile([self.hit], self.state, 1000, self.log)
        episode = self.state["claudePanes"]["%1"]["wallEpisode"]
        episode["pendingEvents"] = [{"event": "progress", "episode": episode["key"]}]
        row = "%1\t77\tbash\t0\tprogram\twin\t/work\t@1\t$1\tclaude"
        with patch.object(d, "run_command", return_value=(0, row, "")):
            d.scan_claude_panes(self.state, 1010, self.log,
                                inventory_source=lambda: {}, config={})
        self.assertIs(self.state["claudePanes"]["%1"]["wallEpisode"], episode)
        self.assertFalse(episode.get("closed"))
        self.assertEqual("progress", episode["pendingEvents"][0]["event"])
        with patch.dict(os.environ, {"SUBSWITCH_ALERT_COMMAND": "/bin/true"}), \
             patch.object(d, "_whatsapp_alert", return_value=True) as deliver:
            d._wall_ledger_reconcile([], self.state, 1180, self.log)
        deliver.assert_called_once()
        self.assertFalse(any(row.get("reason") == "pane-gone" for row in self.events()))

    def test_rebalance_receipt_does_not_recreate_retired_pane(self):
        self.state["claudeReplacementReservations"] = {"r": {
            "attemptId": "r", "rebalance": True, "originalPaneId": "%gone",
            "sessionId": UUID, "inplaceSourceHit": self.hit,
            "launchDispatchedAt": 1000, "targetHome": "/target",
            "progressObservation": {"status": "prepared"}}}
        d._wall_ledger_reconcile([], self.state, 1010, self.log)
        self.assertNotIn("%gone", self.state["claudePanes"])

    def test_notify_without_command_keeps_previous_success_semantics(self):
        with patch.dict(os.environ, {"SUBSWITCH_ALERT_COMMAND": ""}):
            self.assertTrue(d.notify("message", "key", self.state, 2000,
                                     self.log, budgeted=False))
        self.assertEqual(2000, self.state["notifications"]["key"])

    def test_wall_alert_without_command_remains_undelivered(self):
        d._wall_ledger_reconcile([self.hit], self.state, 1000, self.log)
        with patch.dict(os.environ, {"SUBSWITCH_ALERT_COMMAND": ""}):
            d._wall_ledger_reconcile([self.hit], self.state, 1180, self.log)
        self.assertFalse(self.state["claudePanes"]["%1"]["wallEpisode"].get("alerted"))
        self.assertIn("undelivered", self.log.write.call_args.args[0])




class LedgerAppendRoundFour(unittest.TestCase):
    def test_short_writes_complete_full_json_line(self):
        from daemon import wall_ledger
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "walls.jsonl"
            real_write = os.write
            def short_write(fd, data):
                return real_write(fd, data[:3])
            with patch.object(wall_ledger.os, "write", side_effect=short_write):
                self.assertTrue(wall_ledger.append(path, {"event": "é"}))
            self.assertEqual([{"event": "é"}], list(wall_ledger.read(path)))

    def test_short_write_then_failure_is_not_recorded(self):
        from daemon import wall_ledger
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "walls.jsonl"
            real_write = os.write
            calls = 0
            def fail_after_short(fd, data):
                nonlocal calls
                calls += 1
                if calls == 1:
                    return real_write(fd, data[:2])
                raise OSError("disk full")
            with patch.object(wall_ledger.os, "write", side_effect=fail_after_short):
                self.assertFalse(wall_ledger.append(path, {"event": "wall"}))


if __name__ == "__main__":
    unittest.main()
