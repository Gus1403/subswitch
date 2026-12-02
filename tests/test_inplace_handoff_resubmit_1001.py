"""Regression for an in-place Claude handoff left in its real editor."""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "daemon"))
import subswitchd as d


PANE = "%9"
MESSAGE = "[subswitch] The old account hit its wall. Continue the exact task."
BOX = "\n".join(("─" * 80, "❯\xa0[Pasted text #1]", "─" * 80,
                 "  Opus 5.5 | ctx: 1k/1000k (1%) | main"))


class InplaceHandoffResubmitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.log = d.Log(Path(self.tmp.name) / "daemon.log")
        self.record = {"attemptId": "a" * 32, "status": "inplace-handoff-pending",
                       "handoffStatus": "text-written", "handoffMessage": MESSAGE,
                       "originalPaneId": PANE, "replacementAgentPid": "22",
                       "replacementPanePid": "11", "replacementAgentStartedAt": 50.0,
                       "targetHome": "/fixture/claude", "sessionId":
                       "123e4567-e89b-12d3-a456-426614174000",
                       "launchDispatchedAt": 100.0, "inplaceDraft": ""}
        self.state = {"claudeReplacementReservations": {"a": self.record}}

    def test_swallowed_enter_retries_only_our_placeholder_then_completes(self):
        keys = []
        screens = iter((BOX, BOX, "\n".join(("─" * 80, "❯", "─" * 80,
                                            "  Opus 5.5 | ctx: 1k/1000k (1%) | main"))))

        def action(argv, *_args, **_kwargs):
            keys.append(argv)
            return (0, "", ""), Mock(reason="")

        def command(argv, **_kwargs):
            self.assertEqual("capture-pane", argv[1])
            return 0, next(screens), ""

        with patch.object(d, "_run_authorized_claude_action", side_effect=action), \
             patch.object(d, "run_command", side_effect=command), \
             patch.object(d, "_persist_claude_replacement_reservations"):
            self.assertFalse(d._submit_claude_handoff(PANE, self.log, self.record,
                self.state, {}, lambda: {}))
            self.assertEqual("text-written", self.record["handoffStatus"])
            self.record["handoffLastEnterAt"] -= 10
            self.assertTrue(d._submit_claude_handoff(PANE, self.log, self.record,
                self.state, {}, lambda: {}))
            d.reconcile_claude_replacement_reservations(
                self.state, self.log, now=200.0, inventory_source=lambda: {})
        self.assertEqual("sent", self.record["handoffStatus"])
        self.assertEqual("inplace-completed", self.record["status"])
        self.assertEqual(2, len(keys))
        self.assertEqual(1, self.record["handoffResubmitAttempts"])

    def test_changed_screen_before_enter_retries_owned_text_next_tick(self):
        self.record["handoffStatus"] = "text-written"
        self.record["status"] = "inplace-handoff-pending"
        self.record["kind"] = "pane"
        transcript = Path(self.tmp.name) / "session.jsonl"
        transcript.write_bytes(b'earlier checkpoint\n')
        stat = transcript.stat()
        self.record["progressObservation"] = {
            "transcriptPath": str(transcript), "device": stat.st_dev,
            "inode": stat.st_ino, "offset": stat.st_size,
            "startedAt": 100.0,  # the 45-second scan finishes at fake time 145
        }
        transcript.write_bytes(b'earlier checkpoint\n' +
                               b'{"type":"file-history-snapshot","sessionId":"123e4567-e89b-12d3-a456-426614174000"}\n')
        keys = []
        def action(argv, *_args, **_kwargs):
            keys.append(argv)
            return (0, "", ""), Mock(reason="")
        with patch.object(d, "_run_authorized_claude_action", side_effect=action), \
             patch.object(d, "run_command", return_value=(0, BOX, "")), \
             patch.object(d, "_persist_claude_replacement_reservations"), \
             patch.object(d.time, "time", return_value=145.0), \
             patch.object(d.time, "sleep"):
            d.reconcile_claude_replacement_reservations(
                self.state, self.log, now=145.0, inventory_source=lambda: {})
        self.assertEqual(1, len(keys))
        self.assertEqual("send-keys", keys[0][1])
        self.assertEqual("Enter", keys[0][-1])
        self.assertNotIn("handoffAbandonedAt", self.record)

    def test_submitted_handoff_row_never_sends_a_second_enter(self):
        self.record.update(kind="pane", handoffStatus="text-written")
        transcript = Path(self.tmp.name) / "session.jsonl"
        transcript.write_bytes(b'checkpoint\n')
        stat = transcript.stat()
        self.record["progressObservation"] = {
            "transcriptPath": str(transcript), "device": stat.st_dev,
            "inode": stat.st_ino, "offset": stat.st_size,
            "startedAt": 100.0,
        }
        import json
        transcript.write_bytes(b'checkpoint\n' + (json.dumps({
            "type": "user", "sessionId": self.record["sessionId"],
            "message": {"content": MESSAGE},
        }) + "\n").encode())
        with patch.object(d, "_run_authorized_claude_action") as action, \
             patch.object(d, "_persist_claude_replacement_reservations"):
            d.reconcile_claude_replacement_reservations(
                self.state, self.log, now=200.0, inventory_source=lambda: {})
        action.assert_not_called()
        self.assertEqual("sent", self.record["handoffStatus"])

    def test_retry_bound_keeps_deferred_without_keys(self):
        self.record.update(status="inplace-handoff-deferred",
                           handoffResubmitAttempts=3)
        with patch.object(d, "_run_authorized_claude_action",
                          return_value=((0, "", ""), Mock(reason=""))) as action, \
             patch.object(d, "run_command") as command:
            self.assertFalse(d._submit_claude_handoff(PANE, self.log, self.record,
                self.state, {}, lambda: {}))
        action.assert_not_called()
        command.assert_not_called()
        self.assertEqual("inplace-handoff-deferred", self.record["status"])

    def test_third_unaccepted_retry_becomes_deferred(self):
        self.record.update(handoffResubmitAttempts=2, handoffLastEnterAt=1.0)
        with patch.object(d, "run_command", return_value=(0, BOX, "")), \
             patch.object(d, "_run_authorized_claude_action",
                          return_value=((0, "", ""), Mock(reason=""))) as action, \
             patch.object(d, "_persist_claude_replacement_reservations"), \
             patch.object(d.time, "sleep"):
            self.assertFalse(d._submit_claude_handoff(PANE, self.log, self.record,
                self.state, {}, lambda: {}))
        action.assert_called_once()
        self.assertEqual(3, self.record["handoffResubmitAttempts"])
        self.assertEqual("inplace-handoff-deferred", self.record["status"])

    def test_deferred_record_retries_on_next_tick_with_owned_box(self):
        self.record.update(status="inplace-handoff-deferred", handoffLastEnterAt=1.0)
        with patch.object(d, "run_command", return_value=(0, BOX, "")), \
             patch.object(d, "_run_authorized_claude_action",
                          return_value=((0, "", ""), Mock(reason=""))) as action, \
             patch.object(d, "_persist_claude_replacement_reservations"):
            d.reconcile_claude_replacement_reservations(
                self.state, self.log, now=200.0, inventory_source=lambda: {})
        action.assert_called_once()
        self.assertEqual(1, self.record["handoffResubmitAttempts"])


if __name__ == "__main__":
    unittest.main()
