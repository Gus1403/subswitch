"""Regressions for the first review fold of the v2 wall bridge."""
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "daemon"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import subswitchd as d
import test_v2_wall_fallback as previous

UUID = previous.UUID
FIXTURES = previous.FIXTURES


class WallFallbackFold1(unittest.TestCase):
    def setUp(self):
        self.fx = previous.V2WallFallback("test_healthy_busy_pane_is_never_cut_over")
        self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)
        self.state_file = self.fx.root / "state.json"
        self.enterContext(patch.object(d, "STATE_PATH", self.state_file))
        self.enterContext(patch.object(d, "acquire_control_lock", return_value=object()))
        self.enterContext(patch.object(d, "release_control_lock"))

    def _claim(self, state, pane="%4313", target=None, session_id=UUID):
        return d._claim_claude_resume(
            state, pane, session_id, "wall-1", "pane", "program", "work", 1000.0,
            original={"pane": pane, "pid": "77", "agentPid": "77",
                      "agentStartedAt": 900.0, "home": str(self.fx.source)},
            urgent_wall=True, urgent_target=str(target or self.fx.target))

    def test_owner_refusal_retries_same_target_and_dispatches_move(self):
        state = d.default_state()
        hit = self.fx.hit((FIXTURES / "pane-4313.txt").read_text())
        dispatched = []

        def move(_hit, target, fallback):
            reservation, reason = self._claim(state, target=target)
            if reservation is None:
                return False
            reservation["targetHome"] = target
            if not fallback:
                reservation.update(status="inplace-refused",
                                   sourceExitError="owner refused state=busy predicates=ready",
                                   sourceUntouched=True)
                d._release_claude_resume_attempt(
                    reservation, state, commit_replacement=True)
                return False
            dispatched.append(target)
            return True

        moved, calls, _ = self.fx.resume([hit], state, move=move)
        self.assertEqual([False, True], [fallback for _, _, fallback in calls])
        self.assertEqual([str(self.fx.target)], dispatched)
        self.assertEqual(1, len(moved))

    def test_terminal_self_reservation_is_ignored_but_live_self_is_not(self):
        state = d.default_state()
        first, reason = self._claim(state)
        self.assertIsNotNone(first, reason)
        first.update(targetHome=str(self.fx.target), status="inplace-refused",
                     sourceExitError="owner refused state=busy predicates=ready",
                     sourceUntouched=True)
        d._release_claude_resume_attempt(first, state, commit_replacement=True)
        retry, reason = self._claim(state)
        self.assertIsNotNone(retry, reason)
        blocked, reason = self._claim(state, target=self.fx.root / "target-3")
        self.assertIsNone(blocked)
        self.assertEqual("existing-active-reservation", reason)

    def test_live_other_pane_reservation_does_not_become_self_exemption(self):
        state = d.default_state()
        other, reason = self._claim(
            state, pane="%4558", session_id="223e4567-e89b-12d3-a456-426614174000")
        self.assertIsNotNone(other, reason)
        other.update(targetHome=str(self.fx.target), status="inplace-source-exit-pending")
        d._persist_claude_replacement_reservations(state, None)
        own, reason = self._claim(state)
        self.assertIsNotNone(own, reason)

    def test_final_ambiguous_draft_saved_before_respawn(self):
        capture = (FIXTURES / "pane-4313.txt").read_text()
        final = capture.replace("❯\u00a0", "❯ first line\n  second line")
        hit = self.fx.hit(capture)
        state = {}
        reservation = {"attemptId": "a" * 32, "sessionId": UUID,
                       "originalPaneId": hit["pane"], "fingerprint": "wall-1"}
        dispatched = []

        def action(*_args, **kwargs):
            before = kwargs.get("before_dispatch")
            if before:
                refusal = before(Mock(capture=final))
                if refusal:
                    return None, Mock(reason=refusal, capture=final)
            path = Path(reservation.get("inplaceDraftPath") or "")
            dispatched.append(path.is_file() and path.read_text() == final)
            return (0, "", ""), Mock(reason="", capture=final)

        with patch.object(d, "CONFIG_ROOT", self.fx.root / "config"), \
             patch.object(d, "_claim_claude_resume", return_value=(reservation, "")), \
             patch.object(d, "_persist_claude_replacement_reservations"), \
             patch.object(d, "_run_authorized_claude_action", side_effect=action), \
             patch.object(d, "_finish_claude_inplace_move", return_value=True), \
             patch.object(d, "_claude_source_process_exited", return_value=True), \
             patch.object(d, "_inventory_claude_process_argv", return_value=self.fx.info):
            moved = d._start_claude_inplace_move(
                hit, UUID, str(self.fx.target), {"watcher": {"resumeMode": "enforce"}},
                state, 1000.0, Mock(), lambda: {}, fallback=True)
        self.assertTrue(moved)
        self.assertEqual([True], dispatched)
        self.assertIn("inplaceDraftPath", reservation)

    def test_final_draft_save_failure_refuses_before_respawn(self):
        capture = (FIXTURES / "pane-4313.txt").read_text()
        final = capture.replace("❯\u00a0", "❯ first line\n  second line")
        hit = self.fx.hit(capture)
        state = {}
        reservation = {"attemptId": "a" * 32, "sessionId": UUID,
                       "originalPaneId": hit["pane"], "fingerprint": "wall-1"}
        dispatched = []

        def action(*_args, **kwargs):
            before = kwargs.get("before_dispatch")
            if before:
                refusal = before(Mock(capture=final))
                if refusal:
                    return None, Mock(reason=refusal, capture=final)
            dispatched.append(True)
            return (0, "", ""), Mock(reason="", capture=final)

        with patch.object(d, "_claim_claude_resume", return_value=(reservation, "")), \
             patch.object(d, "_persist_claude_replacement_reservations"), \
             patch.object(d, "_run_authorized_claude_action", side_effect=action), \
             patch.object(d, "_save_claude_ambiguous_draft", side_effect=OSError("full")), \
             patch.object(d, "_claude_source_process_still_alive", return_value=True), \
             patch.object(d, "_claude_inplace_placeholder", return_value=False), \
             patch.object(d, "_claude_source_process_exited", return_value=True), \
             patch.object(d, "_finish_claude_inplace_move", return_value=True), \
             patch.object(d, "_release_claude_resume_attempt"), \
             patch.object(d, "_inventory_claude_process_argv", return_value=self.fx.info):
            moved = d._start_claude_inplace_move(
                hit, UUID, str(self.fx.target), {"watcher": {"resumeMode": "enforce"}},
                state, 1000.0, Mock(), lambda: {}, fallback=True)
        self.assertFalse(moved)
        self.assertEqual([], dispatched)
        self.assertEqual("draft-final-capture-save-failed",
                         state["claudePanes"][hit["pane"]]["resumeDeferredReason"])
        self.assertTrue(reservation["sourceUntouched"])

    def test_final_capture_callback_precedes_authorized_command(self):
        authority = d.ClaudeActionAuthorization(
            True, time.monotonic(), "wall-fallback-cutover", "", "", Mock(),
            capture="fresh draft")
        events = []

        def before(final):
            events.append(("preserve", final.capture))
            return ""

        def command(*_args, **_kwargs):
            events.append(("respawn", ""))
            return 0, "", ""

        with patch.object(d, "_authorize_claude_action", return_value=authority), \
             patch.object(d, "_claude_action_state", return_value=()), \
             patch.object(d, "run_command", side_effect=command):
            result, _ = d._run_authorized_claude_action(
                ["tmux", "respawn-pane"], "%4313", None,
                "wall-fallback-cutover", expected={}, inventory_source=lambda: {},
                before_dispatch=before)
        self.assertEqual((0, "", ""), result)
        self.assertEqual([("preserve", "fresh draft"), ("respawn", "")], events)

    def test_move_updates_live_pane_and_new_wall_gets_new_budget(self):
        hit = self.fx.hit((FIXTURES / "pane-4313.txt").read_text())
        state = d.default_state()
        state["claudePanes"][hit["pane"]] = {
            "wallFallbackFirstObserved": {"sessionId": UUID, "at": 990.0},
            "resumeDeferredReason": "prior-refusal"}

        def move(_hit, _target, fallback):
            state["claudePanes"][hit["pane"]] = dict(state["claudePanes"][hit["pane"]])
            return True

        moved, _, _ = self.fx.resume([hit], state, move=move)
        self.assertEqual(1, len(moved))
        self.assertNotIn("resumeDeferredReason", state["claudePanes"][hit["pane"]])
        self.assertNotIn("wallFallbackFirstObserved", state["claudePanes"][hit["pane"]])

        healthy = dict(hit, screenCapture="healthy", wallStatus="")
        self.fx.resume([healthy], state)
        self.assertNotIn("wallFallbackFirstObserved", state["claudePanes"][hit["pane"]])
        _, calls, _ = self.fx.resume([hit], state)
        self.assertEqual(False, calls[0][2])

    def test_wall_clearing_resets_budget_without_prior_move(self):
        hit = self.fx.hit((FIXTURES / "pane-4313.txt").read_text())
        state = d.default_state()
        state["claudePanes"][hit["pane"]] = {
            "wallFallbackFirstObserved": {"sessionId": UUID, "at": 800.0}}
        healthy = dict(hit, screenCapture="healthy", wallStatus="")
        self.fx.resume([healthy], state)
        self.assertNotIn("wallFallbackFirstObserved", state["claudePanes"][hit["pane"]])
        _, calls, _ = self.fx.resume([hit], state)
        self.assertEqual(False, calls[0][2])

    def test_fallback_defaults_unknown_model(self):
        capture = (FIXTURES / "pane-4313.txt").read_text()
        capture = "\n".join(line for line in capture.splitlines()
                            if "Opus 5.5 | ctx:" not in line)
        hit = self.fx.hit(capture)
        info = (["/usr/bin/claude", "--resume", UUID,
                 "--permission-mode", "bypassPermissions"], str(self.fx.source))
        with patch.object(d, "_inventory_claude_process_argv", return_value=info), \
             patch.object(d, "_claim_claude_resume", return_value=(None, "claimed")) as claim, \
             patch.object(d, "_claude_last_transcript_model", return_value=None):
            d._start_claude_inplace_move(
                hit, UUID, str(self.fx.target), {}, {}, 1000.0, Mock(),
                lambda: {}, fallback=True)
        # Reaching the claim proves argv recovery admitted the unknown model.
        claim.assert_called_once()

    def test_empty_usage_dialog_does_not_create_draft_dump(self):
        capture = (Path(__file__).parent / "fixtures" /
                   "claude-usage-limit-dialog-four-option-1028.txt").read_text()
        hit = self.fx.hit(capture)
        with patch.object(d, "_claude_recovery_argv", return_value=self.fx.info[0]), \
             patch.object(d, "_save_claude_ambiguous_draft") as save:
            # A footer receipt for this holder (else the dialog gets Esc first).
            moved, reservation, _ = self.fx.start(hit, {"claudePanes": {hit["pane"]: {
            "lastFooterPermission": "bypassPermissions", "lastFooterModel": "claude-opus-5-5",
            "lastFooterObservedAt": 990.0, "lastFooterAgentPid": "77",
            "lastFooterAgentStartedAt": 900.0}}})
        self.assertTrue(moved)
        save.assert_not_called()
        self.assertEqual("", reservation["inplaceDraftPath"])

    def test_same_tick_reservation_is_counted_once_for_target_spread(self):
        other_target = self.fx.root / "target-2"
        first = self.fx.hit((FIXTURES / "pane-4313.txt").read_text())
        second = dict(first, pane="%4558",
                      sessionId="223e4567-e89b-12d3-a456-426614174000")
        state = d.default_state()
        state["claudeReplacementReservations"]["other-live"] = {
            "kind": "pane", "originalPaneId": "%other",
            "sessionId": "323e4567-e89b-12d3-a456-426614174000",
            "targetHome": str(other_target), "status": "inplace-launch-dispatched"}

        def move(hit, target, _fallback):
            if hit["pane"] == first["pane"]:
                state["claudeReplacementReservations"]["first-move"] = {
                    "kind": "pane", "originalPaneId": hit["pane"],
                    "sessionId": hit["sessionId"], "targetHome": target,
                    "status": "inplace-launch-dispatched"}
            return True

        moved, calls, _ = self.fx.resume(
            [first, second], state, peers=[self.fx.target, other_target],
            snapshots=True, move=move)
        self.assertEqual(2, len(moved))
        self.assertEqual([str(self.fx.target), str(self.fx.target)],
                         [target for _, target, _ in calls])
