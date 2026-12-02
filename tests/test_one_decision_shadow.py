"""Decision adapter and error accounting for scanned Claude panes."""

from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "daemon"))
import subswitchd as daemon
from claude_moves import Decision


class OneDecisionShadow(unittest.TestCase):
    def test_shadow_error_is_counted_without_escaping(self):
        state = daemon.default_state()
        log = Mock()
        daemon._one_decision_error(state, log, "decide", ValueError("sensitive"))
        self.assertEqual(1, state["operationalCounters"]["one_decision_errors"])
        self.assertEqual(1, log.write.call_count)
        self.assertNotIn("sensitive", log.write.call_args.args[0])
        log.write.side_effect = OSError("log unavailable")
        daemon._one_decision_error(state, log, "compare", RuntimeError())
        self.assertEqual(2, state["operationalCounters"]["one_decision_errors"])

    def test_adapter_distinguishes_idle_evacuation_from_rejected_turn(self):
        now = 1_800_000_000.0
        source, peer = "/tmp/source", "/tmp/peer"
        state = daemon.default_state()
        inventory = {"77": {"sessionRecord": {"pid": 77, "status": "idle"}}}
        pane = {"pane": "%1", "home": source, "agentPid": "77",
                "model": "claude-opus-5-5", "screenCapture": "",
                "resumeInventory": inventory}
        source_blocked = [True]
        def account(_state, _snapshot, _config, home, _now, _model=""):
            return daemon.ClaudeAccountState(
                home == peer or not source_blocked[0],
                now + 7200 if home == source and source_blocked[0] else None,
                "account", "api", now - 10)
        def windows(_snapshot, _config, home, _now):
            return {"sevenday": daemon.Window(
                "sevenday", 100 if home == source and source_blocked[0] else 20,
                daemon.WindowKind.WEEKLY, now + 7200)}
        with patch.object(daemon, "resolve_claude_homes", return_value=[source, peer]), \
             patch.object(daemon, "_lifecycle_active_owners", return_value=set()) as owners, \
             patch.object(daemon, "claude_account_state", side_effect=account), \
             patch.object(daemon, "_claude_fresh_slot_windows", side_effect=windows), \
             patch.object(daemon, "_claude_home_login_dead", return_value=False):
            idle = daemon._one_decision_shadow([pane], None, {}, state, now)["%1"]
            rejected = daemon._one_decision_shadow([
                dict(pane, agentStartEpoch=now - 100,
                     transcriptRejection={"at": now - 10})],
                None, {}, state, now)["%1"]
            source_blocked[0] = False
            auth_dead = daemon._one_decision_shadow(
                [dict(pane, authDead=True)], None, {}, state, now)["%1"]
            duplicate = daemon._one_decision_shadow([
                dict(pane, sessionId="123e4567-e89b-12d3-a456-426614174000"),
                dict(pane, pane="%2", agentPid="88",
                     sessionId="123e4567-e89b-12d3-a456-426614174000")],
                None, {}, state, now)["%1"]
            owners.return_value = {"customer-a"}
            lifecycle = daemon._one_decision_shadow(
                [dict(pane, session="customer-a")], None, {}, state, now)["%1"]
        self.assertEqual(("move", "idle", False),
                         (idle.action, idle.kind, idle.handoff))
        self.assertEqual(("move", "stuck", True),
                         (rejected.action, rejected.kind, rejected.handoff))
        self.assertEqual(("move", "stuck", True),
                         (auth_dead.action, auth_dead.kind, auth_dead.handoff))
        self.assertEqual(("refuse", "other-live-holder"),
                         (duplicate.action, duplicate.reason))
        self.assertEqual(("stay", "lifecycle-owned"),
                         (lifecycle.action, lifecycle.reason))






if __name__ == "__main__":
    unittest.main()
