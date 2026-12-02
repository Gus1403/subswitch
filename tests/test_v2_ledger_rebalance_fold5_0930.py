"""Regressions for the round-5 (ceiling) wall ledger and rebalance review."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from tests import test_v2_ledger_rebalance_0930 as base
from tests import test_v2_wall_fallback as fallback

d = base.d
UUID = base.UUID


class WallRoundFive(unittest.TestCase):
    def setUp(self):
        base.WallLedger.setUp(self)

    def events(self):
        return base.WallLedger.events(self)

    def test_dispatched_replacement_that_vanishes_alerts_before_closing(self):
        d._wall_ledger_reconcile([self.hit], self.state, 1000, self.log)
        episode = self.state["claudePanes"]["%1"]["wallEpisode"]
        episode["dispatchedAt"] = 1010
        episode["attemptId"] = "a" * 32
        with patch.object(d, "run_command", return_value=(0, "", "")):
            d.scan_claude_panes(self.state, 1020, self.log, config={})
        self.assertFalse(episode.get("closed"))
        self.assertIn("%1", self.state["claudePanes"])
        alerts = []
        d._wall_ledger_reconcile([], self.state, 1030, self.log, alert_queue=alerts)
        self.assertEqual(["pane-gone-unresolved"], [alert["reason"] for alert in alerts])
        self.assertFalse(any(row.get("reason") == "pane-gone" for row in self.events()))




class RebalanceHandoffRoundFive(unittest.TestCase):
    def setUp(self):
        self.fx = fallback.V2WallFallback("test_healthy_busy_pane_is_never_cut_over")
        self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)

    def start(self, manifest):
        capture = "\n".join(("─" * 40, "❯ ", "─" * 40,
                             "  Opus 5.5 | ctx: 1k/1000k (1%) | main",
                             "  ⏵⏵ bypass permissions on"))
        hit = dict(self.fx.hit(capture), rebalance=True, session="customer-a")
        reservation = {"attemptId": "r" * 32, "sessionId": fallback.UUID,
                       "originalPaneId": hit["pane"], "fingerprint": "rebalance"}
        with patch.object(d, "_claim_claude_resume", return_value=(reservation, "")), \
             patch.object(d, "_persist_claude_replacement_reservations"), \
             patch.object(d, "_claude_rearm_manifest", return_value=manifest), \
             patch.object(d, "_run_authorized_claude_action",
                          return_value=(None, Mock(reason="owner refused state=busy predicates=ready",
                                                   capture=capture))), \
             patch.object(d, "_claude_source_process_still_alive", return_value=True), \
             patch.object(d, "_claude_inplace_placeholder", return_value=False), \
             patch.object(d, "_release_claude_resume_attempt"), \
             patch.object(d, "_inventory_claude_process_argv", return_value=self.fx.info):
            d._start_claude_inplace_move(hit, fallback.UUID, str(self.fx.target), {},
                                         {}, 1000.0, Mock(), lambda: {})
        return reservation

    def test_idle_rebalance_without_background_work_sends_no_handoff(self):
        self.assertEqual("", self.start([])["handoffMessage"])

    def test_stale_manifest_is_handed_off_when_live_owner_refuses(self):
        reservation = self.start([{"name": "Monitor", "parameters": {"command": "tail -f x"}}])
        self.assertIn("tail -f x", reservation["handoffMessage"])
        self.assertTrue(reservation["sourceUntouched"])
        self.assertEqual("owner refused state=busy predicates=ready",
                         reservation["sourceExitError"])


class LedgerTornLineRoundFive(unittest.TestCase):
    def test_torn_previous_line_does_not_swallow_next_record(self):
        from daemon import wall_ledger
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "walls.jsonl"
            path.write_text('{"event":"torn"')
            self.assertTrue(wall_ledger.append(path, {"event": "a"}))
            self.assertTrue(wall_ledger.append(path, {"event": "b"}))
            self.assertEqual(["a", "b"], [row["event"] for row in wall_ledger.read(path)])


if __name__ == "__main__":
    unittest.main()
