"""Regressions for wall episode identity, alert delivery, and rebalance pacing."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "daemon"))
import subswitchd as d


def setUpModule():
    # Never the live ~/.config/subswitch: these tests persist and lock through the path globals.
    import tempfile
    from unittest.mock import patch
    global _ISOLATED_CONFIG, _ISOLATED_PATCHES
    _ISOLATED_CONFIG = tempfile.TemporaryDirectory()
    _ISOLATED_PATCHES = [patch.object(d, name, value)
                         for name, value in d.subswitch_paths(_ISOLATED_CONFIG.name).items()]
    for isolated in _ISOLATED_PATCHES:
        isolated.start()


def tearDownModule():
    for isolated in reversed(_ISOLATED_PATCHES):
        isolated.stop()
    _ISOLATED_CONFIG.cleanup()


UUID = "123e4567-e89b-12d3-a456-426614174000"


class LedgerFold(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(patch.object(d, "CONFIG_ROOT", self.root))
        self.enterContext(patch.dict(os.environ, {"SUBSWITCH_ALERT_COMMAND": "/bin/true"}))
        self.state = d.default_state()
        self.log = Mock()
        self.hit = {"pane": "%1", "session": "program", "sessionId": UUID,
                    "home": "/source", "screenCapture": "wall", "wallStatus": "wall",
                    "agentStartedAt": 900}

    def events(self):
        return [json.loads(row) for row in (self.root / "walls.jsonl").read_text().splitlines()]

    def test_failed_alert_retries_after_ten_minutes_and_records_delivery(self):
        with patch.object(d, "_whatsapp_alert", side_effect=[False, True]) as alert:
            for at in (1000, 1180, 1200, 1780):
                d._wall_ledger_reconcile([self.hit], self.state, at, self.log)
        self.assertEqual(2, alert.call_count)
        self.assertEqual(1, [e["event"] for e in self.events()].count("alert"))
        self.assertEqual(1780, self.events()[-1]["at"])
        self.assertTrue(self.state["claudePanes"]["%1"]["wallEpisode"]["alerted"])

    def test_new_episode_cannot_consume_old_dispatch_or_progress(self):
        d._wall_ledger_reconcile([self.hit], self.state, 1000, self.log)
        old = self.state["claudePanes"]["%1"]["wallEpisode"]
        old["closed"] = True
        self.state["claudeReplacementReservations"] = {"old": {
            "attemptId": "old", "originalPaneId": "%1", "sessionId": UUID,
            "inplaceSourceHit": self.hit, "wallEpisodeKey": old["key"],
            "launchDispatchedAt": 1400,
            "progressObservation": {"status": "confirmed", "progressObservedAt": 1410},
            "replacementAgentPid": "90", "replacementAgentStartedAt": 1012}}
        self.state["claudeReplacementReservations"]["legacy"] = {
            "attemptId": "legacy", "originalPaneId": "%1", "sessionId": UUID,
            "inplaceSourceHit": self.hit, "reservedAt": 900,
            "launchDispatchedAt": 1450,
            "progressObservation": {"status": "confirmed", "progressObservedAt": 1460}}
        d._wall_ledger_reconcile([self.hit], self.state, 1300, self.log)
        new = self.state["claudePanes"]["%1"]["wallEpisode"]
        self.assertNotEqual(old["key"], new["key"])
        self.assertFalse(new.get("dispatchedAt"))
        self.assertFalse(new.get("progressAt"))
        self.assertEqual(2, [e["event"] for e in self.events()].count("wall-seen"))

    def test_progress_before_dispatch_does_not_close_episode(self):
        d._wall_ledger_reconcile([self.hit], self.state, 1000, self.log)
        episode = self.state["claudePanes"]["%1"]["wallEpisode"]
        self.state["claudeReplacementReservations"] = {"attempt": {
            "attemptId": "attempt", "originalPaneId": "%1", "sessionId": UUID,
            "inplaceSourceHit": self.hit, "wallEpisodeKey": episode["key"],
            "launchDispatchedAt": 1050,
            "progressObservation": {"status": "confirmed", "progressObservedAt": 1040}}}
        d._wall_ledger_reconcile([self.hit], self.state, 1060, self.log)
        self.assertEqual(["wall-seen", "move-dispatched"],
                         [row["event"] for row in self.events()])
        self.assertFalse(episode.get("closed"))

    def test_unknown_uuid_and_closed_episode_open_fresh_observation(self):
        d._wall_ledger_reconcile([self.hit], self.state, 1000, self.log)
        unknown = dict(self.hit, sessionId="")
        d._wall_ledger_reconcile([unknown], self.state, 1010, self.log)
        self.assertEqual(1, [e["event"] for e in self.events()].count("wall-seen"))
        self.state["claudePanes"]["%1"]["wallEpisode"]["closed"] = True
        d._wall_ledger_reconcile([unknown], self.state, 1020, self.log)
        self.assertEqual(2, [e["event"] for e in self.events()].count("wall-seen"))

    def test_delivered_alert_keeps_same_open_episode(self):
        d._wall_ledger_reconcile([self.hit], self.state, 1000, self.log)
        with patch.object(d, "_whatsapp_alert", return_value=True):
            d._wall_ledger_reconcile([self.hit], self.state, 1180, self.log)
        self.state["claudePanes"]["%1"]["wallFallbackFirstObserved"] = {
            "at": 1200, "sessionId": UUID}
        d._wall_ledger_reconcile([self.hit], self.state, 1210, self.log)
        self.assertEqual(1, [e["event"] for e in self.events()].count("wall-seen"))

    def test_temporary_clear_keeps_open_dispatched_episode(self):
        d._wall_ledger_reconcile([self.hit], self.state, 1000, self.log)
        episode = self.state["claudePanes"]["%1"]["wallEpisode"]
        episode["dispatchedAt"] = 1010
        clear = dict(self.hit, wallStatus="", screenCapture="healthy")
        d._wall_ledger_reconcile([clear], self.state, 1020, self.log)
        d._wall_ledger_reconcile([self.hit], self.state, 1030, self.log)
        self.assertEqual(episode["key"], self.state["claudePanes"]["%1"]["wallEpisode"]["key"])
        self.assertEqual(1, [e["event"] for e in self.events()].count("wall-seen"))

    def test_stale_rebalance_refusal_is_not_wall_alert_reason(self):
        self.state["claudePanes"]["%1"] = {"resumeDeferredReason": "rebalance-refused"}
        d._wall_ledger_reconcile([self.hit], self.state, 1000, self.log)
        with patch.object(d, "_whatsapp_alert", return_value=True):
            d._wall_ledger_reconcile([self.hit], self.state, 1180, self.log)
        self.assertEqual("move-not-dispatched", self.events()[-1]["reason"])

    def test_latch_only_inventory_hit_opens_episode(self):
        self.hit.update(wallStatus="", proactiveWalled=False)
        self.state["claudeLaneBindings"] = {"/source": {"digest": "bound"}}
        with patch.object(d, "_claude_home_wall_latch", return_value={
                "accountDigest": "bound", "resetAt": 5000}):
            d._wall_ledger_reconcile([self.hit], self.state, 1000, self.log)
        self.assertEqual("wall-seen", self.events()[0]["event"])

    def test_refusal_does_not_attach_to_closed_episode(self):
        d._wall_ledger_reconcile([self.hit], self.state, 1000, self.log)
        self.state["claudePanes"]["%1"]["wallEpisode"]["closed"] = True
        d._claude_wall_move_refusal(self.state, self.log, "%1", UUID, "refused")
        self.assertEqual(["wall-seen"], [e["event"] for e in self.events()])

    def test_rebalance_markers_survive_state_reload(self):
        reservation = {"rebalance": True, "attemptId": "r", "originalPaneId": "%1",
                       "sessionId": UUID, "inplaceSourceHit": self.hit,
                       "launchDispatchedAt": 1010, "targetHome": "/target",
                       "progressObservation": {"status": "confirmed", "progressObservedAt": 1020}}
        self.state["claudeReplacementReservations"] = {"r": reservation}
        d._wall_ledger_reconcile([], self.state, 1030, self.log)
        state_path = self.root / "state.json"
        disk = d.default_state()
        disk["claudeReplacementReservations"] = {"r": dict(reservation,
            rebalanceLedgerDispatched=False, rebalanceLedgerProgress=False)}
        state_path.write_text(json.dumps(disk))
        with patch.object(d, "STATE_PATH", state_path):
            d._persist_wall_ledger_state(self.state)
            saved = json.loads(state_path.read_text())
        self.assertTrue(saved["claudeReplacementReservations"]["r"]["rebalanceLedgerDispatched"])
        self.assertTrue(saved["claudeReplacementReservations"]["r"]["rebalanceLedgerProgress"])
        d._wall_ledger_reconcile([], saved, 1040, self.log)
        self.assertEqual(["rebalance-dispatched", "progress"],
                         [row["event"] for row in self.events()])

    def test_tick_delivers_wall_alert_after_control_lock_release(self):
        released = []
        handle = Mock()
        handle.release.side_effect = lambda: released.append(True)
        def locked_phase(*args, **_kwargs):
            args[-2].append({"pane": "%1", "episode": "key", "at": 1180,
                             "reason": "move-not-dispatched", "message": "alert"})
            return {}
        def delivery(*args):
            self.assertEqual([True], released)
        with patch.object(d, "acquire_control_lock", return_value=handle), \
             patch.object(d, "_tick_post_acquisition", side_effect=locked_phase), \
             patch.object(d, "_deliver_wall_alerts", side_effect=delivery) as send, \
             patch.object(d, "_persist_wall_ledger_state"):
            d._tick_under_control_lock({}, self.state, 1180, True, {}, [], [], [], [],
                                       {}, {}, Mock(), False, self.log, lambda: {}, False)
        send.assert_called_once()




if __name__ == "__main__":
    unittest.main()
