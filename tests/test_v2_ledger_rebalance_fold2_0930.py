"""Regressions for review round 2 of wall ledger and rebalance."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from tests import test_v2_ledger_rebalance_0930 as base
from tests import test_v2_ledger_rebalance_fold1_0930 as fold1

d = base.d
UUID = base.UUID


class WallRoundTwo(unittest.TestCase):
    def setUp(self):
        base.WallLedger.setUp(self)

    def events(self):
        return base.WallLedger.events(self)

    def test_alert_keeps_episode_open_for_later_dispatch_and_progress(self):
        d._wall_ledger_reconcile([self.hit], self.state, 1000, self.log)
        episode = self.state["claudePanes"]["%1"]["wallEpisode"]
        with patch.object(d, "_whatsapp_alert", return_value=True):
            d._wall_ledger_reconcile([self.hit], self.state, 1180, self.log)
        self.assertFalse(episode.get("closed"))
        self.state["claudeReplacementReservations"] = {"a": {
            "attemptId": "a", "originalPaneId": "%1", "sessionId": UUID,
            "inplaceSourceHit": self.hit, "wallEpisodeKey": episode["key"],
            "launchDispatchedAt": 1190, "targetHome": "/target",
            "progressObservation": {"status": "confirmed", "progressObservedAt": 1200}}}
        d._wall_ledger_reconcile([self.hit], self.state, 1200, self.log)
        self.assertEqual(["wall-seen", "alert", "move-dispatched", "progress"],
                         [event["event"] for event in self.events()])
        self.assertTrue(episode["closed"])

    def test_tick_drops_queued_alert_after_same_tick_dispatch(self):
        d._wall_ledger_reconcile([self.hit], self.state, 1000, self.log)
        episode = self.state["claudePanes"]["%1"]["wallEpisode"]
        handle = Mock()
        def locked_phase(*args, **_kwargs):
            args[-3].append({"provider": "claude", "hits": [], "result": None,
                             "snapshot": None, "config": {}, "now": 1180,
                             "enforce": True, "landedAccount": None})
            args[-2].append({"pane": "%1", "episode": episode["key"],
                             "at": 1180, "reason": "late", "message": "alert"})
            return {}
        def dispatch(*args, **kwargs):
            episode["dispatchedAt"] = 1180
            return ["moved"]
        with patch.object(d, "acquire_control_lock", return_value=handle), \
             patch.object(d, "_tick_post_acquisition", side_effect=locked_phase), \
             patch.object(d, "resume_claude_panes", side_effect=dispatch), \
             patch.object(d, "_whatsapp_alert") as alert, \
             patch.object(d, "_persist_wall_ledger_state"):
            d._tick_under_control_lock({}, self.state, 1180, True, {}, [], [], [], [],
                                       {}, {}, Mock(), False, self.log, lambda: {}, False)
            alert.assert_not_called()
            d._wall_ledger_reconcile([self.hit], self.state, 1480, self.log)
            self.assertEqual(1, alert.call_count)

    def test_duplicate_holder_requires_exact_source_exit_proof(self):
        self.hit.update(claudePid="88", agentStartedAt=900)
        d._wall_ledger_reconcile([self.hit], self.state, 1000, self.log)
        with patch.object(d, "_live_claude_processes_with_uuid", return_value=["99"]), \
             patch.object(d, "_inventory_claude_process_argv", return_value=(["claude"], "/other")), \
             patch.object(d, "_inventory_process_start_time", side_effect=[900, 901]):
            inventory = lambda: {"88": {}, "99": {}}
            d._wall_ledger_reconcile([], self.state, 1010, self.log, inventory)
            self.assertEqual([], [e for e in self.events() if e["event"] == "resolved-other"])
            d._wall_ledger_reconcile([], self.state, 1020, self.log, inventory)
        self.assertEqual("manual-move", self.events()[-1]["reason"])

    def test_clear_capture_does_not_resolve_without_source_exit(self):
        self.hit.update(claudePid="88", agentStartedAt=900)
        d._wall_ledger_reconcile([self.hit], self.state, 1000, self.log)
        clear = dict(self.hit, wallStatus="", screenCapture="healthy")
        with patch.object(d, "_inventory_process_start_time", return_value=900):
            d._wall_ledger_reconcile([clear], self.state, 1010, self.log,
                                     lambda: {"88": {}})
        self.assertFalse(self.state["claudePanes"]["%1"]["wallEpisode"].get("closed"))
        self.assertEqual(["wall-seen"], [event["event"] for event in self.events()])
        d._wall_ledger_reconcile([self.hit], self.state, 1020, self.log)
        self.assertEqual(1, [event["event"] for event in self.events()].count("wall-seen"))

    def test_failed_append_retries_dispatch_and_progress(self):
        reservation = {"rebalance": True, "attemptId": "r", "originalPaneId": "%1",
                       "sessionId": UUID, "inplaceSourceHit": self.hit,
                       "launchDispatchedAt": 1010, "targetHome": "/target",
                       "progressObservation": {"status": "confirmed", "progressObservedAt": 1020}}
        self.state["claudeReplacementReservations"] = {"r": reservation}
        with patch.object(d, "append_wall_event", return_value=False):
            d._wall_ledger_reconcile([], self.state, 1030, self.log)
        self.assertFalse(reservation.get("rebalanceLedgerDispatched"))
        self.assertFalse(reservation.get("rebalanceLedgerProgress"))
        d._wall_ledger_reconcile([], self.state, 1040, self.log)
        self.assertEqual(["rebalance-dispatched", "progress"],
                         [e["event"] for e in self.events()])

    def test_invalid_utf8_and_partial_lines_do_not_break_reader_or_report(self):
        path = self.root / "walls.jsonl"
        path.write_bytes(b'{"event":"wall-seen","episode":"a","at":999}\n'
                         b'\xff\n{"event":"progress"')
        self.assertEqual(["wall-seen"], [e["event"] for e in d.read_wall_events(path)])
        result = subprocess.run([sys.executable, str(base.ROOT / "bin/walls-report"),
                                 "--config-home", str(self.root), "--since", "24h"],
                                capture_output=True, text=True)
        self.assertEqual(0, result.returncode, result.stderr)

    def test_stale_rebalance_is_recorded_once_and_stops_polling(self):
        reservation = {"rebalance": True, "attemptId": "r", "originalPaneId": "%1",
                       "sessionId": UUID, "inplaceSourceHit": self.hit,
                       "launchDispatchedAt": 1000, "targetHome": "/target"}
        self.state["claudeReplacementReservations"] = {"r": reservation}
        with patch.object(d, "acquire_control_lock", return_value=Mock()), \
             patch.object(d, "_tick_post_acquisition", return_value={}), \
             patch.object(d, "reconcile_claude_replacement_reservations") as reconcile, \
             patch.object(d, "_persist_wall_ledger_state") as persist:
            for now in (1901, 1902):
                d._tick_under_control_lock({}, self.state, now, True,
                    {"claude": Mock()}, [], [], [], [], {}, {}, Mock(), False,
                    self.log, lambda: {}, False)
        reconcile.assert_not_called()
        self.assertEqual(1, persist.call_count)
        self.assertEqual(1, [e["event"] for e in self.events()].count("rebalance-unconfirmed"))
