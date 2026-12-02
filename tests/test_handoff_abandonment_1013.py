"""Irrecoverable Claude handoffs become terminal without pane input."""

import time
from pathlib import Path
from unittest.mock import Mock, patch

from tests.test_subswitchd_unit import SubswitchdTestCase


class HandoffAbandonment1013Tests(SubswitchdTestCase):
    def setUp(self):
        super().setUp()
        self.transcript = Path(self.tempdir.name) / "fixture.jsonl"
        self.transcript.write_text('{"type":"summary"}\n')
        stat = self.transcript.stat()
        self.record = {
            "attemptId": "fixture-attempt", "kind": "pane",
            "status": "inplace-handoff-deferred", "originalPaneId": "%17",
            "paneId": "%17", "replacementAgentPid": "22",
            "sessionId": "123e4567-e89b-12d3-a456-426614174000",
            "targetHome": "/fixture/home", "handoffMessage": "Continue the task.",
            "reservedAt": 100, "progressObservation": {
                "status": "prepared", "startedAt": time.time() - 1000,
                "transcriptPath": str(self.transcript), "device": stat.st_dev,
                "inode": stat.st_ino, "offset": stat.st_size,
            },
        }
        self.state = self.d.default_state()
        self.state["claudeReplacementReservations"] = {"fixture-attempt": self.record}

    def reconcile(self):
        with patch.object(self.d, "_persist_claude_replacement_reservations") as persist, \
             patch.object(self.d, "run_command") as command:
            self.d.reconcile_claude_replacement_reservations(
                self.state, self.log, now=time.time(), inventory_source=lambda: {},
            )
        command.assert_not_called()
        return persist

    def test_deferred_checkpoint_abandons_once_and_does_not_retry(self):
        self.reconcile().assert_called()
        self.assertEqual("abandoned", self.record.get("handoffStatus"))
        self.assertEqual("%17", self.record["originalPaneId"])
        self.assertIn("%17", self.log.path.read_text())
        first = self.log.path.read_text()
        self.reconcile()
        self.assertEqual(first, self.log.path.read_text())

    def test_completed_known_unsent_clears_pending_for_prune(self):
        self.record.update(status="completed-with-note", handoffPending=True)
        self.reconcile().assert_called()
        self.assertEqual("abandoned", self.record.get("handoffStatus"))
        self.assertFalse(self.record.get("handoffPending"))
        first = self.log.path.read_text()
        self.reconcile()
        self.assertEqual(first, self.log.path.read_text())
        self.d._prune_claude_replacement_reservations(
            self.state, time.time() + self.d.CLAUDE_REPLACEMENT_RESERVATION_SECONDS + 1,
        )
        self.assertNotIn("fixture-attempt", self.state["claudeReplacementReservations"])

    def test_changed_transcript_abandons_before_pane_input(self):
        self.record["progressObservation"]["startedAt"] = time.time()
        with self.transcript.open("a") as stream:
            stream.write('{"type":"user","sessionId":"123e4567-e89b-12d3-a456-426614174000"}\n')
        self.reconcile().assert_called()
        self.assertEqual("abandoned", self.record.get("handoffStatus"))
        self.assertEqual("transcript-changed", self.record.get("handoffAbandonedReason"))

    def test_changed_text_written_draft_is_terminal(self):
        self.record["handoffStatus"] = "text-written"
        self.record["progressObservation"]["startedAt"] = time.time()
        with self.transcript.open("a") as stream:
            stream.write('{"type":"user","sessionId":"123e4567-e89b-12d3-a456-426614174000"}\n')
        self.reconcile().assert_called()
        self.assertEqual("text-written", self.record["handoffStatus"])
        self.assertEqual("transcript-changed", self.record.get("handoffAbandonedReason"))
        first = self.log.path.read_text()
        self.reconcile()
        self.assertEqual(first, self.log.path.read_text())
        self.assertFalse(self.d._claude_resume_executor_needed([], self.state))

    def test_unreadable_checkpoint_is_retried_not_abandoned(self):
        self.record["progressObservation"]["startedAt"] = time.time()
        self.transcript.unlink()
        self.reconcile()
        self.assertIsNone(self.record.get("handoffStatus"))
        self.assertNotIn("handoffAbandonedAt", self.record)
        self.assertIn("checkpoint unreadable", self.log.path.read_text())

    def test_text_written_pane_can_retry_after_deadline(self):
        self.record["handoffStatus"] = "text-written"
        with patch.object(self.d, "_submit_claude_handoff", return_value=False) as submit:
            self.assertFalse(self.d._claude_prompt_and_message(
                "%17", self.log, reservation=self.record, state=self.state,
                inventory_source=lambda: {},
            ))
        submit.assert_called_once()
        self.assertEqual("text-written", self.record["handoffStatus"])

    def test_fresh_unchanged_checkpoint_reaches_delivery(self):
        self.record["progressObservation"]["startedAt"] = time.time()
        observation = Mock(authorized=True, modal_state="bare-prompt")
        observation.readiness.ready = True
        with patch.object(self.d, "_authorize_claude_action", return_value=observation), \
             patch.object(self.d, "_prepare_claude_replacement_progress", return_value=True), \
             patch.object(self.d, "_persist_claude_replacement_reservations"), \
             patch.object(self.d, "_run_authorized_claude_action",
                          return_value=((0, "", ""), Mock())) as action, \
             patch.object(self.d, "_submit_claude_handoff", return_value=True), \
             patch.object(self.d.time, "sleep"):
            self.assertTrue(self.d._claude_prompt_and_message(
                "%17", self.log, reservation=self.record, state=self.state,
                inventory_source=lambda: {},
            ))
        action.assert_called_once()
        self.assertNotEqual("abandoned", self.record.get("handoffStatus"))


if __name__ == "__main__":
    import unittest
    unittest.main()
