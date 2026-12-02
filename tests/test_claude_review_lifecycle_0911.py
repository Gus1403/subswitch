"""Review regressions for Claude wall receipts and pane reuse (2026-09-11)."""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "daemon"))
import subswitchd  # noqa: E402
from health import assess  # noqa: E402


class ClaudeReviewLifecycleTests(unittest.TestCase):
    HOME = "/claude/fable"
    OLD_UUID = "123e4567-e89b-12d3-a456-426614174000"
    NEW_UUID = "123e4567-e89b-12d3-a456-426614174001"

    @staticmethod
    def _log():
        return type("Log", (), {"write": lambda *args: None})()

    def _snapshot(self):
        return subswitchd.ProviderSnapshot("claude", "1", (
            subswitchd.AccountSnapshot("1", (), 1000.0),
        ))

    def _hit(self, session_id, pid="77", started=900.0, **extra):
        hit = {"pane": "%1", "home": self.HOME, "sessionId": session_id,
               "agentPid": pid, "agentStartedAt": started,
               "fingerprint": "wall-" + session_id[-1], "wallStatus": "wall",
               "wallKind": "fable", "scannedAt": 1000.0}
        hit.update(extra)
        return hit

    def test_transcript_receipt_is_engineering_only_and_uses_its_wall_clock(self):
        state = subswitchd.default_state()
        state["updatedAt"] = 1000.0
        state["claudePanes"]["%1"] = {"boundHome": self.HOME,
            "transcriptWall": {"sessionId": self.OLD_UUID, "home": self.HOME,
                               "wallKind": "fable", "observedAt": 1.0}}

        self.assertEqual([], subswitchd.claude_wall_incident_hits(state, [], 1000.0))
        issues = assess(state, None, 1000.0, 1000.0)
        self.assertEqual(["claude-wall-evidence-stale"], [issue["kind"] for issue in issues])
        self.assertEqual(["engineering"], [issue["owner"] for issue in issues])
        state["claudePanes"]["%1"]["transcriptWall"]["observedAt"] = None
        self.assertEqual("claude-wall-evidence-unknown",
                         assess(state, None, 1000.0, 1000.0)[0]["kind"])

    def test_reused_pane_archives_an_open_different_uuid_and_keeps_new_debt(self):
        state = subswitchd.default_state()
        state["claudePanes"]["%1"] = {
            "boundHome": self.HOME, "liveSessionId": self.NEW_UUID,
            "wallRecoveryObligation": {"sessionId": self.OLD_UUID, "agentPid": "70",
                "agentStartedAt": 700.0, "hitAt": 700.0, "observedAt": 700.0,
                "status": "open", "reason": "confirmed-current-wall"},
        }

        subswitchd.apply_claude_wall_hits(
            self._snapshot(), [self._hit(self.NEW_UUID)], {"homes": [self.HOME]},
            state, 1000.0, clear_expired=False,
        )

        archived = [key for key in state["claudePanes"] if key != "%1"]
        self.assertEqual(1, len(archived))
        self.assertEqual(self.NEW_UUID, state["claudePanes"]["%1"]["liveSessionId"])
        self.assertNotIn("liveSessionId", state["claudePanes"][archived[0]])
        self.assertEqual(self.OLD_UUID, state["claudePanes"][archived[0]]
                         ["wallRecoveryObligation"]["sessionId"])
        self.assertEqual(self.NEW_UUID, state["claudePanes"]["%1"]
                         ["wallRecoveryObligation"]["sessionId"])
        self.assertEqual({self.OLD_UUID, self.NEW_UUID}, {
            issue["sessionId"] for issue in assess(state, None, 1000.0, 1000.0)
            if issue["kind"] == "claude-wall-recovery-pending"
        })
        with patch.object(subswitchd, "run_command", return_value=(1, "", "no server running")):
            subswitchd.scan_claude_panes(state, 1001.0, self._log())
        self.assertIn(archived[0], state["claudePanes"])

    def test_same_uuid_new_pid_keeps_one_open_obligation_and_none_model_is_empty(self):
        state = subswitchd.default_state()
        state["claudePanes"]["%1"] = {
            "wallRecoveryObligation": {"sessionId": self.OLD_UUID, "agentPid": "70",
                "agentStartedAt": 700.0, "hitAt": 700.0, "observedAt": 700.0,
                "status": "open", "reason": "confirmed-current-wall"},
        }

        subswitchd.apply_claude_wall_hits(
            self._snapshot(), [self._hit(self.OLD_UUID, pid="77", started=900.0,
                                         transcriptWallModel=None)],
            {"homes": [self.HOME]}, state, 1000.0, clear_expired=False,
        )
        subswitchd.apply_claude_wall_hits(
            self._snapshot(), [self._hit(self.OLD_UUID, pid="88", started=901.0,
                                         scannedAt=2000.0)],
            {"homes": [self.HOME]}, state, 2000.0, clear_expired=False,
        )

        self.assertEqual(["%1"], list(state["claudePanes"]))
        self.assertEqual(self.OLD_UUID, state["claudePanes"]["%1"]
                         ["wallRecoveryObligation"]["sessionId"])
        self.assertEqual("", state["providers"]["claude"]["walled"][self.HOME]
                         ["transcriptWallModel"])
        self.assertEqual(1000.0, state["providers"]["claude"]["walled"][self.HOME]
                         ["observedAt"])

    def test_scanner_reads_one_transcript_once_and_preserves_wall_timestamp(self):
        state = subswitchd.default_state()
        line = "%1\t900\tclaude\t0\twork\t0\t/tmp\t@1\tclaude\t$1\n"
        evidence = {"wallAt": 800.0, "wallTimestamp": "1970-01-01T00:13:20Z",
                    "wallModel": "claude-fable-5-1", "wallKind": "fable",
                    "wallStatus": "wall", "progress": False}
        with patch.object(subswitchd, "run_command", side_effect=[(0, line, ""), (0, "idle", "")]), \
             patch.object(subswitchd, "_pane_claude_info", return_value={"home": self.HOME, "claudePid": "900"}), \
             patch.object(subswitchd, "claude_live_uuid", return_value=("argv", self.OLD_UUID)), \
             patch.object(subswitchd, "_claude_process_birth", return_value=700.0), \
             patch.object(subswitchd, "_proc_start_epoch", return_value=700.0), \
             patch.object(subswitchd, "_claude_exact_transcript", return_value=Path("/tmp/test.jsonl")), \
             patch.object(subswitchd, "refresh_forge_registry"), \
             patch.object(subswitchd, "_claude_jsonl_tail_evidence", return_value=evidence) as parser:
            subswitchd.scan_claude_panes(state, 1000.0, self._log(), inventory_source=lambda: {}, config={"homes": [self.HOME]})

        parser.assert_called_once()
        self.assertEqual(800.0, state["claudePanes"]["%1"]["transcriptWall"]["observedAt"])

    def test_malformed_wall_collection_is_not_healthy(self):
        issues = assess({"updatedAt":1000.0,"providers":{"claude":{"walled":[]}}},None,1000.0,1000.0)
        self.assertEqual(["state-unreadable"], [x["kind"] for x in issues])

    def test_malformed_claude_provider_health_is_not_an_exception(self):
        issues = assess({"updatedAt": 1000.0, "providers": {"claude": None}}, None, 1000.0, 1000.0)
        self.assertEqual(["state-unreadable"], [issue["kind"] for issue in issues])
        self.assertEqual("engineering", issues[0]["owner"])


if __name__ == "__main__":
    unittest.main()
