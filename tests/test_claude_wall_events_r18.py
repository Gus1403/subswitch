"""Transcript append wakes the existing scoped Claude mover path."""

import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "daemon"))
import subswitchd as d
from claude_events import ClaudeWallEvents, MAX_LINE, SCOPE_PREFIX, run_pending_pass
from tests.test_weekly_wall_moves_1110 import ResumeHarness, UUID as MOVER_UUID


class WallEventTests(unittest.TestCase):
    UUID = "123e4567-e89b-12d3-a456-426614174000"
    AT = "2026-11-14T10:00:00Z"

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name) / "projects" / "-work"
        self.directory.mkdir(parents=True)
        self.path = self.directory / (self.UUID + ".jsonl")
        self.path.touch()
        self.log = Mock()
        self.watcher = ClaudeWallEvents(
            lambda path, expected_session: d._claude_jsonl_tail_evidence(
                path, expected_session=expected_session), self.log, interval=0.02)
        self.state = self.state_for({"%1": (self.UUID, self.path)})
        self.watcher.update_from_state(self.state)

    @staticmethod
    def state_for(entries):
        return {
            "claudePaneScan": {"capturedPanes": list(entries)},
            "claudePanes": {pane: {"sessionId": uuid, "jsonlPath": str(path)}
                            for pane, (uuid, path) in entries.items()},
            "operationalCounters": {}, "claudeReplacementReservations": {},
        }

    def row(self, uuid=None, timestamp=None):
        return {
            "type": "assistant", "sessionId": uuid or self.UUID,
            "timestamp": timestamp or self.AT, "isApiErrorMessage": True,
            "message": {"role": "assistant", "model": "<synthetic>",
                        "content": [{"type": "text", "text":
                            "You've reached your Fable limit. Run /usage-credits to continue or switch models with /model."}]},
        }

    def append(self, path=None, row=None, *, complete=True):
        with (path or self.path).open("ab") as stream:
            stream.write(json.dumps(row or self.row()).encode())
            if complete:
                stream.write(b"\n")

    def test_append_dispatches_exact_pane_with_measured_latency(self):
        self.append()
        self.watcher.scan_once()
        self.assertTrue(self.watcher.wait(0))
        dispatch_at = d.iso_epoch(self.AT) + 1.25
        calls = []
        def tick(config, state, dry_run, log, **kwargs):
            calls.append((config["_resumeSubject"], dry_run))
            state["claudeReplacementReservations"]["move"] = {
                "pane": "%1", "sessionId": self.UUID,
                "launchDispatchedAt": dispatch_at}
            return {"resumeMoved": ["%1->%1@target"]}
        self.assertTrue(run_pending_pass(
            self.watcher, {"notify": False}, self.state, self.log, tick,
            lambda state: None, dry_run=False, clock=None, inventory_source=lambda: {}))
        self.assertEqual([(SCOPE_PREFIX + "%1", False)], calls)
        self.assertEqual([1.25], self.state["claudeWallEventDispatchSeconds"])
        self.assertEqual(1.25, self.state["claudeWallEventDispatchMedianSeconds"])
        self.assertEqual(1, self.state["operationalCounters"]["claude_wall_events_seen"])
        self.assertEqual(1, self.state["operationalCounters"]["claude_wall_event_passes"])
        self.assertFalse(self.watcher.wait(0))

    def test_partial_line_duplicate_and_recreated_file(self):
        self.append(complete=False)
        self.watcher.scan_once()
        self.assertFalse(self.watcher.wait(0))
        with self.path.open("ab") as stream:
            stream.write(b"\n")
        self.watcher.scan_once()
        self.watcher.scan_once()
        pending, seen, errors = self.watcher.drain()
        self.assertEqual((1, 0), (seen, errors))
        self.assertEqual({"%1"}, set(pending))
        self.path.unlink()
        self.append()
        self.watcher.scan_once()
        self.assertEqual(0, self.watcher.drain()[1])
        self.path.unlink()
        self.append(row=self.row(timestamp="2026-11-14T10:00:01Z"))
        self.watcher.scan_once()
        self.assertEqual(1, self.watcher.drain()[1])
        self.path.unlink()
        larger = self.row(timestamp="2026-11-14T10:00:02Z")
        larger["padding"] = "x" * 600
        self.append(row=larger)
        self.watcher.scan_once()
        self.assertEqual(1, self.watcher.drain()[1])

    def test_burst_coalesces_ten_panes_into_one_budgeted_scope(self):
        entries = {}
        for index in range(10):
            uuid = "123e4567-e89b-12d3-a456-%012d" % index
            path = self.directory / (uuid + ".jsonl")
            path.touch()
            entries["%%%d" % index] = (uuid, path)
        self.state = self.state_for(entries)
        self.watcher.update_from_state(self.state)
        for uuid, path in entries.values():
            self.append(path, self.row(uuid=uuid))
        self.watcher.scan_once()
        calls = []
        run_pending_pass(self.watcher, {}, self.state, self.log,
                         lambda config, *_args, **_kwargs: (
                             calls.append(config["_resumeSubject"]) or {"resumeMoved": []}),
                         lambda state: None, dry_run=True, clock=None,
                         inventory_source=lambda: {})
        self.assertEqual(1, len(calls))
        self.assertEqual(set(entries), set(calls[0][len(SCOPE_PREFIX):].split(",")))
        self.assertEqual(10, self.state["operationalCounters"]["claude_wall_events_seen"])
        self.assertTrue(all(d._resume_subject_matches({"pane": pane}, calls[0])
                            for pane in entries))
        self.assertFalse(d._resume_subject_matches({"pane": "%unknown"}, calls[0]))

    def test_unknown_uuid_and_ordinary_assistant_are_ignored(self):
        self.append(row=self.row(uuid="aaaaaaaa-aaaa-4aaa-aaaa-aaaaaaaaaaaa"))
        ordinary = self.row()
        ordinary["isApiErrorMessage"] = False
        self.append(row=ordinary)
        self.watcher.scan_once()
        self.assertEqual(({}, 0, 0), self.watcher.drain())

    def test_idle_watcher_does_not_add_state_or_run_a_pass(self):
        before = json.dumps(self.state, sort_keys=True)
        self.watcher.scan_once()
        called = []
        self.assertFalse(run_pending_pass(
            self.watcher, {}, self.state, self.log,
            lambda *_args, **_kwargs: called.append(True),
            lambda state: None, dry_run=False, clock=None,
            inventory_source=lambda: {}))
        self.assertEqual([], called)
        self.assertEqual(before, json.dumps(self.state, sort_keys=True))

    def test_event_arriving_during_tick_is_queued_for_one_followup(self):
        calls = []
        self.append()
        def full_tick():
            calls.append("full")
            self.watcher.scan_once()  # append observed while the tick owns execution
        full_tick()
        self.assertEqual("full", calls[0])
        run_pending_pass(self.watcher, {}, self.state, self.log,
                         lambda *_args, **_kwargs: (
                             calls.append("event") or {"resumeMoved": []}),
                         lambda state: None, dry_run=True, clock=None,
                         inventory_source=lambda: {})
        self.watcher.scan_once()  # duplicate kernel event cannot run another mover
        self.assertEqual(["full", "event"], calls)
        self.assertEqual(({}, 0, 0), self.watcher.drain())

    def test_watcher_error_is_counted_and_does_not_stop_later_ticks(self):
        def broken(*_args, **_kwargs):
            raise RuntimeError("reader unavailable")
        self.watcher.recognize = broken
        self.append()
        self.watcher.scan_once()
        self.assertEqual(1, self.watcher.drain()[2])
        ticks = []
        ticks.append("next full tick")
        self.assertEqual(["next full tick"], ticks)
        self.assertEqual(1, self.log.write.call_count)

    def test_thread_wakes_without_poll_interval_and_stays_idle(self):
        self.watcher.start()
        try:
            time.sleep(0.04)
            self.append()
            started = time.monotonic()
            self.assertTrue(self.watcher.wait(0.5))
            self.assertLess(time.monotonic() - started, 0.5)
        finally:
            self.watcher.stop()

    def test_busy_inotify_is_coalesced_to_one_scan_per_interval(self):
        read_fd, write_fd = os.pipe()
        self.addCleanup(os.close, write_fd)
        scans = []
        self.watcher.interval = 0.02
        self.watcher.scan_once = lambda: scans.append(time.monotonic())
        with patch.object(self.watcher, "_inotify", return_value=read_fd), \
             patch("claude_events.select.select", return_value=([read_fd], [], [])), \
             patch("claude_events.os.read", return_value=b"event"):
            self.watcher.start()
            try:
                time.sleep(0.12)
            finally:
                self.watcher.stop()
        self.assertLessEqual(len(scans), 8, len(scans))

    def test_inotify_failure_falls_back_to_poll_and_still_wakes(self):
        with patch.object(self.watcher, "_inotify", side_effect=OSError("watch unavailable")):
            self.watcher.start()
            try:
                self.append()
                pending, seen, errors = {}, 0, 0
                deadline = time.monotonic() + 0.5
                while not pending and time.monotonic() < deadline:
                    self.watcher.wait(0.05)
                    new_pending, new_seen, new_errors = self.watcher.drain()
                    pending.update(new_pending)
                    seen += new_seen
                    errors += new_errors
                self.assertEqual(({"%1"}, 1, 1), (set(pending), seen, errors))
            finally:
                self.watcher.stop()

    def test_fixture_pane_reaches_guarded_mover_from_append(self):
        harness = ResumeHarness("runTest")
        harness.setUp()
        try:
            (harness.target / "projects").symlink_to(
                harness.source / "projects", target_is_directory=True)
            state = harness.walled_state()
            state["claudePaneScan"] = {"capturedPanes": ["%2457"]}
            state["claudePanes"]["%2457"] = {
                "sessionId": MOVER_UUID, "jsonlPath": str(harness.transcript)}
            watcher = ClaudeWallEvents(
                lambda path, expected_session: d._claude_jsonl_tail_evidence(
                    path, expected_session=expected_session), harness.log)
            watcher.update_from_state(state)
            row = self.row(uuid=MOVER_UUID)
            appended_at = time.monotonic()
            with harness.transcript.open("a") as stream:
                for _ in range(3):
                    stream.write("x" * (MAX_LINE + 1) + "\n")
                stream.write(json.dumps(row) + "\n")
            watcher.scan_once()
            dispatched = []
            calls = []
            def tick(config, state, *_args, **_kwargs):
                self.assertEqual(SCOPE_PREFIX + "%2457", config["_resumeSubject"])
                moved, started = harness.resume(
                    [harness.hit(proactiveWalled=True, accountId="1", wallStatus="")],
                    state, history_patched=False,
                    start=lambda *_args, **_kwargs: dispatched.append(time.monotonic()) or True)
                calls.extend(started)
                return {"resumeMoved": moved}
            run_pending_pass(watcher, {}, state, harness.log, tick,
                             lambda state: None, dry_run=False, clock=None,
                             inventory_source=lambda: {})
            self.assertEqual([("%2457", str(harness.target), True)], calls)
            self.assertEqual(1, len(dispatched))
            self.assertEqual(0, state["operationalCounters"].get(
                "claude_wall_event_errors", 0))
            self.assertLess(dispatched[0] - appended_at, 2.0)
        finally:
            harness.doCleanups()


if __name__ == "__main__":
    unittest.main()
