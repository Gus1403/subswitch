"""Sanitized regression for protected goal panes with transcript wall receipts."""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "daemon"))
import subswitchd  # noqa: E402
from health import assess  # noqa: E402


class IncidentGoalWall0915Tests(unittest.TestCase):
    """A protected goal is not recovery input; its exact receipt stays visible."""

    HOME = "/sanitized/claude/fable"
    CURRENT_UUIDS = {
        "%101": "22222222-2222-4222-8222-222222222222",
        "%102": "33333333-3333-4333-8333-333333333333",
    }
    CAPTURE = """● Monitor \"sanitized background monitor\" stream ended
  ⎿  You've reached your Fable limit. Run /usage-credits to continue or switch models with /model.
     /usage-credits to finish what you're working on.

✻ Waiting for 1 background agent to finish

                                                                        ◎ /goal active (6h)
────────────────────────────────────────────────────────────────────────────────
❯
────────────────────────────────────────────────────────────────────────────────
  Fable 5.1 | ctx: 1.0k/1000.0k (1%) | main
  ⏵⏵ bypass permissions on · 3 monitors · ← for agents
"""

    @staticmethod
    def _log():
        return type("Log", (), {"write": lambda *args: None})()

    def test_goal_guard_defers_two_panes_but_reports_fresh_exact_receipts(self):
        """The resolved customer-a holder cannot consume either current receipt."""
        state = subswitchd.default_state()
        for pane in self.CURRENT_UUIDS:
            state["claudePanes"][pane] = {
                "boundHome": self.HOME,
                "wallRecoveryObligation": {
                    "sessionId": self.CURRENT_UUIDS[pane],
                    "agentPid": "70",
                    "agentStartedAt": 700.0,
                    "hitAt": 700.0,
                    "observedAt": 700.0,
                    "status": "resolved",
                    "reason": "prior-customer-a-holder",
                },
            }
        del state["claudePanes"]["%102"]["wallRecoveryObligation"]
        listing = (
            "%101\t901\tclaude\t0\twork\t0\t/sanitized\t@1\tclaude\t$1\n"
            "%102\t902\tclaude\t0\twork\t0\t/sanitized\t@2\tclaude\t$2\n"
        )

        def command(arguments, **_kwargs):
            if arguments[:2] == ["tmux", "list-panes"]:
                return 0, listing, ""
            if arguments[:2] == ["tmux", "capture-pane"]:
                return 0, self.CAPTURE, ""
            raise AssertionError(f"Unexpected command: {arguments!r}")

        def pane_info(pid, _inventory):
            return {
                "home": self.HOME,
                "pids": [str(pid)],
                "claudePid": str(pid),
                "directChildPids": [],
            }

        def exact_uuid(hit, _log, inventory_source=None):
            return "receipt", self.CURRENT_UUIDS[hit["pane"]]

        def receipt(_path, _signatures, *, expected_session="", minimum_event_at=None,
                    minimum_progress_offset=None):
            del minimum_event_at, minimum_progress_offset
            return {
                "wallAt": 999.0,
                "wallTimestamp": "1970-01-01T00:16:39Z",
                "wallModel": "claude-fable-5-1",
                "wallKind": "fable",
                "wallStatus": "You've reached your Fable limit.",
                "progress": False,
                "structuredQuota": False,
                "receiptSession": expected_session,
            }

        with patch.object(subswitchd, "run_command", side_effect=command), \
                patch.object(subswitchd, "_pane_claude_info", side_effect=pane_info), \
                patch.object(subswitchd, "claude_live_uuid", side_effect=exact_uuid), \
                patch.object(subswitchd, "_claude_exact_transcript", return_value=Path("/sanitized/receipt.jsonl")), \
                patch.object(subswitchd, "refresh_forge_registry"), \
                patch.object(subswitchd, "_proc_start_epoch", return_value=None), \
                patch.object(subswitchd, "_claude_jsonl_tail_evidence", side_effect=receipt):
            hits = subswitchd.scan_claude_panes(
                state, 1000.0, self._log(), inventory_source=lambda: {
                    "901": {"start_time": 900.0},
                    "902": {"start_time": 901.0},
                },
                config={"homes": [self.HOME]},
            )

        # Goal/background ownership makes the visible wall non-actionable.
        self.assertEqual(0, len(hits), "goal/background guard leaked recovery input")
        self.assertEqual([], subswitchd.claude_wall_incident_hits(state, hits, 1000.0))
        for pane, current_uuid in self.CURRENT_UUIDS.items():
            pane_state = state["claudePanes"][pane]
            self.assertEqual("blocked:goal-active", pane_state["wallRecognitionReason"])
            if pane == "%101":
                self.assertEqual(current_uuid,
                                 pane_state["wallRecoveryObligation"]["sessionId"])
                self.assertEqual("resolved", pane_state["wallRecoveryObligation"]["status"])
                self.assertEqual(700.0, pane_state["wallRecoveryObligation"]["agentStartedAt"])
            else:
                self.assertNotIn("wallRecoveryObligation", pane_state)
            self.assertEqual("901" if pane == "%101" else "902",
                             pane_state["transcriptWall"]["agentPid"])
            self.assertEqual(900.0 if pane == "%101" else 901.0,
                             pane_state["transcriptWall"]["agentStartedAt"])
            self.assertEqual(current_uuid, pane_state["transcriptWall"]["sessionId"])
            self.assertEqual(999.0, pane_state["transcriptWall"]["observedAt"])

        receipts = [
            issue for issue in assess(state, None, 1000.0, 1000.0)
            if issue["kind"] == "claude-wall-unresolved"
        ]
        self.assertEqual(self.CURRENT_UUIDS, {
            issue["pane"]: issue["sessionId"] for issue in receipts
        })
        self.assertTrue(all(issue["source"] == "transcript-receipt" for issue in receipts))


if __name__ == "__main__":
    unittest.main()
