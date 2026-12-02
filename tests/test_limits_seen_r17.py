"""Visible limit errors, drill exclusion, recovery and incremental daily output."""

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "daemon"))
import limits_seen
from limits_seen import update_limits_seen


def event(at, uuid, text, *, api=False, model="claude-opus-5-5", name="", cwd="/work"):
    return {"type": "assistant", "timestamp": at.isoformat(),
            "sessionId": uuid, "sessionName": name, "cwd": cwd,
            "isApiErrorMessage": api,
            "message": {"role": "assistant", "model": "<synthetic>" if api else model,
                        "id": "msg_fixture123", "content": [{"type": "text", "text": text}]}}


class LimitsSeen(unittest.TestCase):
    def test_cold_start_ignores_existing_bytes_and_counts_new_append(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            projects = root / "projects"
            projects.mkdir()
            transcript = projects / "real-uuid.jsonl"
            now = datetime.now(timezone.utc)
            old = event(now, "real-uuid", "weekly limit", api=True)
            transcript.write_text(json.dumps(old) + "\n")
            stale = projects / "stale-uuid.jsonl"
            stale.write_text(json.dumps(event(now - timedelta(days=3), "stale-uuid",
                                              "weekly limit", api=True)) + "\n")
            old_time = (now - timedelta(days=3)).timestamp()
            os.utime(stale, (old_time, old_time))
            state = {"claudePanes": {}, "operationalCounters": {}}
            output = root / "limits-seen.jsonl"
            drills = root / "drills.jsonl"
            registry = root / "registry.tsv"
            update_limits_seen(state, now.timestamp(), projects, output, drills,
                               registry=registry)
            self.assertEqual(0, state["operationalCounters"]["limitsSeenToday"])
            self.assertEqual(transcript.stat().st_size,
                             state["limitsSeen"]["offsets"][str(transcript)]["offset"])
            self.assertEqual(stale.stat().st_size,
                             state["limitsSeen"]["offsets"][str(stale)]["offset"])
            self.assertFalse(output.exists())
            with transcript.open("a") as handle:
                handle.write(json.dumps(event(now + timedelta(seconds=1), "real-uuid",
                                              "weekly limit", api=True)) + "\n")
            with stale.open("a") as handle:
                handle.write(json.dumps(event(now + timedelta(seconds=1), "stale-uuid",
                                              "weekly limit", api=True)) + "\n")
            update_limits_seen(state, now.timestamp() + 2, projects, output, drills,
                               registry=registry)
            self.assertEqual(2, state["operationalCounters"]["limitsSeenToday"])

    def test_budget_partial_row_keeps_file_queued_at_saved_offset(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "session.jsonl"
            first = json.dumps(event(datetime.now(timezone.utc), "real", "answer")) + "\n"
            second = json.dumps(event(datetime.now(timezone.utc), "real", "next answer")) + "\n"
            path.write_text(first + second)
            stat = path.stat()
            tracker = {"windowStart": 0, "days": {}, "pending": {},
                       "offsets": {str(path): {"inode": stat.st_ino,
                                               "offset": len(first), "mtime": stat.st_mtime}},
                       "queue": [str(path)]}
            with patch.object(limits_seen, "MAX_BYTES", 32):
                limits_seen._scan(tracker, {}, set(), set())
            self.assertEqual([str(path)], tracker["queue"])
            self.assertEqual(len(first), tracker["offsets"][str(path)]["offset"])

    def test_daily_count_recovery_drills_and_incremental_offset(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            projects = root / "projects"
            projects.mkdir()
            output = root / "limits-seen.jsonl"
            drills = root / "drills.jsonl"
            drills.write_text(json.dumps({"uuid": "excluded-uuid", "cwd": "/drill/cwd"}) + "\n")
            registry = root / "registry.tsv"
            registry.write_text("drill-registry\twork\t/work\tregistry-uuid\n")
            now = datetime.now(timezone.utc).replace(hour=12, minute=0, second=0,
                                                      microsecond=0)
            yesterday = now - timedelta(days=1)
            rows = [
                event(yesterday, "real-uuid", "You've hit your weekly limit", api=True),
                event(yesterday + timedelta(seconds=90), "real-uuid", "Work resumed"),
                event(yesterday + timedelta(minutes=3), "real-uuid", "5-hour limit", api=True),
                event(yesterday + timedelta(minutes=4), "real-uuid", "tool done"),
                event(yesterday + timedelta(minutes=5), "real-uuid", "session limit", api=True),
                event(yesterday + timedelta(minutes=5, seconds=30), "real-uuid", "answer"),
                event(yesterday + timedelta(minutes=6), "real-uuid", "Fable model limit", api=True),
                event(yesterday + timedelta(minutes=8), "real-uuid", "answer"),
                event(yesterday, "drill-name", "weekly limit", api=True, name="drill-fixture"),
                event(yesterday, "excluded-uuid", "weekly limit", api=True),
                event(yesterday, "drill-cwd", "weekly limit", api=True, cwd="/drill/cwd"),
                event(yesterday, "registry-uuid", "weekly limit", api=True),
                event(yesterday, "live-drill", "weekly limit", api=True),
                event(now, "real-uuid", "The weekly limit appears in this quote"),
                event(now + timedelta(minutes=1), "real-uuid", "monthly spend limit", api=True),
            ]
            transcript = projects / "real-uuid.jsonl"
            transcript.write_text("".join(json.dumps(row) + "\n" for row in rows))
            state = {"claudePanes": {}, "operationalCounters": {}}
            state["limitsSeen"] = {"windowStart": 0, "discoveredAt": now.timestamp(),
                                   "queue": [str(transcript)], "offsets": {
                                       str(transcript): {"inode": transcript.stat().st_ino,
                                                         "offset": 0}}}
            sessions = [{"sessionId": "live-drill", "session": "drill-live"}]
            update_limits_seen(state, now.timestamp(), projects, output, drills,
                               sessions, registry)
            self.assertEqual(1, state["operationalCounters"]["limitsSeenToday"])
            self.assertIsNone(state["operationalCounters"][
                "limitsSeenMedianRecoverySeconds"])
            daily = [json.loads(line) for line in output.read_text().splitlines()]
            self.assertEqual([{"day": yesterday.date().isoformat(), "count": 4,
                               "recoverySeconds": [90, 60, 30, 120],
                               "medianRecoverySeconds": 75}], daily)
            with transcript.open("a") as handle:
                handle.write(json.dumps(event(now + timedelta(minutes=3),
                                              "real-uuid", "Answer continued")) + "\n")
            update_limits_seen(state, (now + timedelta(minutes=6)).timestamp(),
                               projects, output, drills, sessions, registry)
            self.assertEqual(1, state["operationalCounters"]["limitsSeenToday"])
            self.assertEqual(120, state["operationalCounters"][
                "limitsSeenMedianRecoverySeconds"])
            self.assertEqual(1, len(output.read_text().splitlines()))


if __name__ == "__main__":
    unittest.main()
