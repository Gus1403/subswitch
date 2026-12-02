"""Regressions from the first 43-session weekly-wall evacuation."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from tests.test_weekly_wall_moves_1110 import ResumeHarness, NOW, RESET, UUID, NATIVE_WAIT
import subswitchd as d


class IdleDrainRate(ResumeHarness):
    def fake_drain(self, state, clock, *, account_wall=False, proactive=True,
                   historical_wall=False,
                   signal_panes=frozenset()):
        hits = [self.hit(pane="%%%d" % n, proactiveWalled=proactive, accountId="1",
                         wallStatus=d.USAGE_LIMIT_TEXT if historical_wall else "",
                         sessionId="96131a44-1180-4b5c-a447-%012d" % n,
                         accountStateWall=account_wall,
                         resetsAt=RESET if account_wall else None)
                for n in range(6)]

        def move(hit, _target, **kwargs):
            if kwargs.get("defer_completion"):
                clock[0] += 1.0  # guarded source placeholder, before its exit wait
                state.setdefault("claudeReplacementReservations", {})[hit["pane"]] = {
                    "status": "inplace-source-exit-pending", "originalPaneId": hit["pane"],
                    "inplaceSourceHit": {"preparedAt": clock[0]},
                }
            else:
                clock[0] += 17.0  # observed sequential UUID-to-handoff duration
            return True

        def launch(record, *_args, **_kwargs):
            clock[0] += 1.0
            record["status"] = "inplace-launch-dispatched"
            record["launchedAt"] = clock[0]
            return True

        def complete(record, phase_state, *_args, **_kwargs):
            self.assertGreaterEqual(_kwargs["ready_timeout"], 3.0)
            clock[0] = max(clock[0], record["launchedAt"] + 3.0)
            d._claude_handoff_send_gap(phase_state)
            clock[0] += 1.0
            return True

        with patch("subswitchd.time.monotonic", side_effect=lambda: clock[0]), \
             patch("subswitchd.time.time", side_effect=lambda: clock[0]), \
             patch("subswitchd.time.sleep", side_effect=lambda seconds: clock.__setitem__(0, clock[0] + seconds)), \
             patch.object(d, "_claude_signal_wall", side_effect=lambda hit, *_args:
                          ("seven_day", RESET, NOW - 5)
                          if hit.get("pane") in signal_panes else None), \
             patch.object(d, "_finish_claude_inplace_move", side_effect=launch), \
             patch.object(d, "_complete_claude_inplace_move", side_effect=complete):
            moved, calls = self.resume(hits, state, start=move,
                source_exited=lambda hit, _inventory:
                    clock[0] >= hit.get("preparedAt", float("inf")) + 5.0)
        return moved, calls

    def test_six_idle_moves_fit_in_one_fake_time_tick(self):
        state = self.walled_state()
        clock = [0.0]
        moved, calls = self.fake_drain(state, clock)
        self.assertEqual(6, len(moved))
        self.assertEqual(6, len(calls))
        self.assertLessEqual(clock[0], 60.0)
        print("fake-time completed idle moves: 6 in %.1f s = %.1f moves/min" %
              (clock[0], 360.0 / clock[0]))

    def test_quiet_panes_with_account_wall_evidence_prepare_in_one_phase(self):
        state = self.walled_state()
        clock = [0.0]
        moved, calls = self.fake_drain(
            state, clock, account_wall=True, signal_panes={"%0", "%2"})
        self.assertEqual(6, len(moved))
        self.assertEqual(6, len(calls))
        self.assertLessEqual(clock[0], 60.0)

    def test_idle_account_wall_hits_without_proactive_marker_also_phase(self):
        state = self.walled_state()
        clock = [0.0]
        moved, calls = self.fake_drain(
            state, clock, account_wall=True, proactive=False)
        self.assertEqual(6, len(moved))
        self.assertEqual(6, len(calls))
        self.assertLessEqual(clock[0], 60.0)

    def test_historical_wall_status_does_not_serialize_clean_prompts(self):
        state = self.walled_state()
        clock = [0.0]
        moved, calls = self.fake_drain(
            state, clock, account_wall=True, historical_wall=True)
        self.assertEqual(6, len(moved))
        self.assertEqual(6, len(calls))
        self.assertLessEqual(clock[0], 60.0)

    def test_idle_owner_refusal_does_not_use_fallback_cutover(self):
        state = self.walled_state()
        hit = self.hit(proactiveWalled=True, accountId="1", wallStatus="")
        _, calls = self.resume([hit], state, start=lambda *_args, **_kwargs: False)
        self.assertEqual(1, len(calls))

    def test_handoffs_keep_a_six_second_gap_with_fake_time(self):
        clock = [100.0]
        state = {}

        def advance(seconds):
            clock[0] += seconds

        with patch.object(d.time, "time", side_effect=lambda: clock[0]), \
             patch.object(d.time, "sleep", side_effect=advance):
            d._claude_handoff_send_gap(state)
            d._claude_handoff_send_gap(state)
        self.assertEqual(106.0, clock[0])

    def test_new_stuck_pane_is_seen_on_next_scan_during_idle_drain(self):
        state = self.walled_state()
        clock = [0.0]
        self.fake_drain(state, clock)
        seen = []

        def move(_hit, _target, **_kwargs):
            seen.append(clock[0])
            clock[0] += 17.0
            return True

        with patch("subswitchd.time.monotonic", side_effect=lambda: clock[0]):
            clock[0] = max(60.0, clock[0] + 10.0)
            stuck = self.hit(pane="%stuck", screenCapture=NATIVE_WAIT,
                             accountId="1", sessionId=UUID)
            stuck["wallStatus"] = d._claude_wall_match(NATIVE_WAIT).banner
            self.resume([stuck], state, start=move)
        self.assertEqual([60.0], seen)
        print("fake-time newly stuck pane: detected at next scan, latency 60.0 s")

    def test_pending_idle_handoff_runs_after_new_stuck_move(self):
        state = self.walled_state()
        state["claudeReplacementReservations"] = {
            "prior": {"phasedIdle": True, "status": "inplace-launch-dispatched"}}
        events = []
        stuck = self.hit(pane="%stuck", screenCapture=NATIVE_WAIT,
                         accountId="1", sessionId=UUID)
        stuck["wallStatus"] = d._claude_wall_match(NATIVE_WAIT).banner

        def reconcile(*_args, **kwargs):
            if kwargs.get("only_attempt_ids"):
                events.append("prior-idle-handoff")

        self.resume([stuck], state, start=lambda *_args, **_kwargs:
                    events.append("stuck-move") or True, reconcile=reconcile)
        self.assertEqual(["stuck-move", "prior-idle-handoff"], events)


class PhasedJournal(ResumeHarness):
    def test_launch_only_keeps_the_journal_until_target_readiness(self):
        state = self.walled_state()
        state["claudeLaneBindings"][str(self.target)]["accessTokenDigest"] = "a" * 64
        reservation = {"status": "inplace-source-exit-pending",
                       "originalPaneId": "%2457", "sessionId": UUID,
                       "inplaceSourceHit": self.hit(), "targetHome": str(self.target),
                       "targetDigest": "t" * 64,
                       "inplaceCommand": "env CLAUDE_CONFIG_DIR=target /usr/bin/claude --resume " + UUID,
                       "inplaceCwd": str(self.root), "handoffMessage": ""}
        with patch.object(d, "_claude_source_process_exited", return_value=True), \
             patch.object(d, "_live_claude_processes_with_uuid", return_value=[]), \
             patch.object(d, "_claude_inplace_placeholder", return_value=True), \
             patch.object(d, "_load_json_object_strict", return_value={
                 "enforce": True, "watcher": {"resumeMode": "enforce"}}), \
             patch.object(d, "_claude_home_wall_latch", return_value=None), \
             patch.object(d, "_claude_home_access_token_digest", return_value="a" * 64), \
             patch.object(d, "_claude_resume_history_ready", return_value=True), \
             patch.object(d, "_claude_launch_binary_ready", return_value=True), \
             patch.object(d, "_persist_claude_replacement_reservations"), \
             patch.object(d, "_verify_claude_replacement") as verify, \
             patch.object(d, "run_command", return_value=(0, "", "")) as command:
            self.assertTrue(d._finish_claude_inplace_move(
                reservation, state, self.log, lambda: {}, launch_only=True))
        self.assertEqual("inplace-launch-dispatched", reservation["status"])
        verify.assert_not_called()
        self.assertEqual(1, command.call_count)

    def test_multi_pane_phase_order_golden_and_failed_readiness_isolated(self):
        records = [{"originalPaneId": "%%%d" % n,
                    "status": "inplace-source-exit-pending",
                    "inplaceSourceHit": {"pane": "%%%d" % n}}
                   for n in range(3)]
        events = []

        def launch(record, *_args, **_kwargs):
            pane = record["originalPaneId"]
            events.append(("launch", pane))
            record["status"] = "inplace-launch-dispatched"
            return True

        def finish(record, *_args, **_kwargs):
            pane = record["originalPaneId"]
            events.append(("readiness-handoff", pane))
            return pane != "%1"

        with patch.object(d, "_claude_source_process_exited", return_value=True), \
             patch.object(d, "_finish_claude_inplace_move", side_effect=launch), \
             patch.object(d, "_complete_claude_inplace_move", side_effect=finish):
            completed = d._finish_phased_idle_moves(records, {}, self.log, lambda: {})
        self.assertEqual([
            ("launch", "%0"), ("launch", "%1"), ("launch", "%2"),
            ("readiness-handoff", "%0"), ("readiness-handoff", "%1"),
            ("readiness-handoff", "%2"),
        ], events)
        self.assertEqual({"%0", "%2"}, completed)


class HandoffRetry(unittest.TestCase):
    def setUp(self):
        self.d = d
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / (UUID + ".jsonl")
        self.path.write_text("")
        stat = self.path.stat()
        self.record = {
            "attemptId": "r14", "sessionId": UUID, "originalPaneId": "%9",
            "replacementPanePid": "11", "replacementAgentPid": "22",
            "replacementAgentStartedAt": 50.0, "targetHome": self.temp.name,
            "targetDigest": "t" * 64,
            "handoffMessage": "Continue after move", "handoffStatus": "sent",
            "handoffDispatchedAt": 1000.0,
            "progressObservation": {"status": "prepared", "transcriptPath": str(self.path),
                                    "offset": 0, "device": stat.st_dev, "inode": stat.st_ino,
                                    "startedAt": 1000.0},
        }
        self.state = {"claudeReplacementReservations": {"r14": self.record},
                      "claudeLaneBindings": {self.temp.name: {"digest": "t" * 64}}}
        self.log = Mock()

    def append(self, text, *, synthetic=True):
        row = {"type": "assistant", "sessionId": UUID,
               "message": {"role": "assistant", "model": "<synthetic>" if synthetic else "claude-opus-5-5",
                           "id": "msg_r14", "content": [{"type": "text", "text": text}]},
               "isApiErrorMessage": synthetic}
        with self.path.open("a") as out:
            out.write(json.dumps(row) + "\n")

    def handoff(self, text="Continue after move"):
        with self.path.open("a") as out:
            out.write(json.dumps({"type": "user", "sessionId": UUID,
                                  "message": {"role": "user", "content":
                                              "[transport wrapper]" + text + "[/transport wrapper]"}}) + "\n")

    def retry(self, now, *, box="empty"):
        authorized = Mock(authorized=True, modal_state="bare-prompt",
                          readiness=Mock(ready=True))
        with patch.object(self.d, "_claude_home_login_dead", return_value=False), \
             patch.object(self.d, "_claude_exact_transcript", return_value=self.path), \
             patch.object(self.d, "_authorize_claude_action", return_value=authorized), \
             patch.object(self.d, "_claude_handoff_box_state", return_value=box), \
             patch.object(self.d, "_claude_handoff_send_gap"), \
             patch.object(self.d, "_run_authorized_claude_action", return_value=((0, "", ""), Mock())), \
             patch.object(self.d, "_persist_claude_replacement_reservations"):
            return self.d._retry_claude_handoff(self.record, self.state, now, self.log, lambda: {})

    def test_transient_error_retries_once_after_backoff(self):
        self.handoff()
        self.append("Please run /login · API Error: 403 Attention Required! | Cloudflare")
        self.assertFalse(self.retry(1059.0))
        self.assertFalse(self.retry(1060.0, box="other"))
        self.assertTrue(self.retry(1060.0))
        self.assertFalse(self.retry(1061.0))
        self.assertEqual(1, self.state["operationalCounters"]["claude_handoff_retries"])

    def test_large_attachment_context_before_error_is_read_within_bound(self):
        self.handoff()
        with self.path.open("a") as out:
            out.write(json.dumps({"type": "attachment", "sessionId": UUID,
                                  "payload": "x" * 300000}) + "\n")
        self.append("API Error: 403 Cloudflare")
        self.assertTrue(self.retry(1060.0))

    def test_real_progress_and_dead_login_do_not_retry(self):
        self.handoff()
        self.append("API Error: 429 overloaded")
        self.append("I am working again", synthetic=False)
        self.assertFalse(self.retry(2000.0))
        self.path.write_text("")
        self.handoff()
        self.append("API Error: 503 overloaded")
        with patch.object(self.d, "_claude_home_login_dead", return_value=True), \
             patch.object(self.d, "_claude_exact_transcript", return_value=self.path):
            self.assertFalse(self.d._retry_claude_handoff(
                self.record, self.state, 2000.0, self.log, lambda: {}))

    def test_three_retry_deadlines_and_abandonment(self):
        self.handoff()
        self.append("API Error: 429 overloaded")
        self.assertTrue(self.retry(1060.0))
        self.handoff()
        self.append("API Error: 503 overloaded")
        self.assertFalse(self.retry(1239.0))
        self.assertTrue(self.retry(1240.0))
        self.handoff()
        self.append("API Error: 403 Cloudflare")
        self.assertFalse(self.retry(1839.0))
        self.assertTrue(self.retry(1840.0))
        self.handoff()
        self.append("API Error: 429 overloaded")
        self.assertFalse(self.retry(2439.0))
        self.assertTrue(self.retry(2440.0))
        self.assertFalse(self.retry(2500.0))
        counters = self.state["operationalCounters"]
        self.assertEqual(3, counters["claude_handoff_retries"])
        self.assertEqual(1, counters["claude_handoff_abandoned"])

    def test_reconciliation_dispatches_retry_after_failed_first_turn(self):
        self.record["status"] = "inplace-completed"
        self.handoff()
        self.append("API Error: 403 Cloudflare")
        authorized = Mock(authorized=True, modal_state="bare-prompt",
                          readiness=Mock(ready=True))
        with patch.object(self.d, "_confirm_claude_replacement_progress", return_value=False), \
             patch.object(self.d, "_claude_exact_transcript", return_value=self.path), \
             patch.object(self.d, "_claude_home_login_dead", return_value=False), \
             patch.object(self.d, "_authorize_claude_action", return_value=authorized), \
             patch.object(self.d, "_claude_handoff_box_state", return_value="empty"), \
             patch.object(self.d, "_claude_handoff_send_gap"), \
             patch.object(self.d, "_run_authorized_claude_action", return_value=((0, "", ""), Mock())), \
             patch.object(self.d, "_persist_claude_replacement_reservations"), \
             patch.object(self.d, "_reconcile_claude_rearm", return_value=False):
            self.d.reconcile_claude_replacement_reservations(
                self.state, self.log, 1060.0, inventory_source=lambda: {})
        self.assertEqual(1, self.state["operationalCounters"]["claude_handoff_retries"])


if __name__ == "__main__":
    unittest.main()
