"""A current Fable wall with both protected editor and monitor work defers."""
from pathlib import Path
from unittest.mock import patch

from tests.test_subswitchd_unit import SubswitchdTestCase


class ClaudeWallDraftMonitor0913Tests(SubswitchdTestCase):
    PANE = "%719"
    UUID = "123e4567-4a8e-4373-8aa6-b7d85d6abf98"

    def _result(self):
        d = self.daemon
        return d.PolicyResult((), d.PolicyState(), (
            d.AccountEvaluation(
                "1", True, float("inf"), 100.0, True,
                five_hour_percent=100.0, universal_blocked=True,
                fable_percent=100.0,
            ),
            d.AccountEvaluation(
                "2", True, 0.1, 10.0, False,
                five_hour_percent=10.0, fable_percent=10.0,
            ),
        ))

    def test_current_wall_with_draft_and_persistent_monitor_stays_open_and_untouched(self):
        source = Path(self.tempdir.name) / ".claude-6"
        target = Path(self.tempdir.name) / ".claude-4"
        source.mkdir()
        target.mkdir()
        capture = (
            (Path(__file__).parent / "fixtures" / "claude-fable-plan-wall-0911.txt")
            .read_text(encoding="utf-8")
            .replace("❯\u00a0\n", "❯ preserve this unsent draft\n")
            + "  ◯ persistent monitor: 1 background agent\n"
        )
        frame = self.daemon._claude_tui_status_walk(capture.splitlines())
        self.assertTrue(frame.wall_is_current)
        self.assertIn("preserve this unsent draft", frame.prompt)
        self.assertTrue(frame.background_pending)

        state = self.daemon.default_state()
        state["claudePanes"][self.PANE] = {
            "pendingBusy": True,
            "wallRecoveryObligation": {
                "sessionId": self.UUID,
                "agentPid": "77",
                "agentStartedAt": 900.0,
                "hitAt": 1000.0,
                "observedAt": 1000.0,
                "reason": "confirmed-current-wall",
                "status": "open",
            },
        }
        wall = self.daemon._claude_wall_match(capture)
        hit = {
            "pane": self.PANE,
            "pid": "77",
            "pids": ["77"],
            "claudePid": "77",
            "agentPid": "77",
            "agentStartedAt": 900.0,
            "home": str(source),
            "accountId": "1",
            "sessionId": self.UUID,
            "session": "customer-a-wall",
            "window": "customer-a-wall",
            "windowId": "@719",
            "cwd": "/work",
            "fingerprint": "fable-draft-monitor",
            "wallKind": "fable",
            "wallStatus": wall.banner,
            "screenCapture": capture,
        }
        inventory = {
            "77": {
                "parent": "1",
                "argv": ["claude", "--resume", self.UUID],
                "executable": "claude",
                "environment": ["CLAUDE_CONFIG_DIR=" + str(source)],
                "start_time": 900.0,
            },
        }

        def no_tmux_or_input(*_args, **_kwargs):
            raise AssertionError("draft + persistent monitor must defer before tmux mutation")

        with patch.object(self.daemon, "reconcile_claude_replacement_reservations"), \
             patch.object(self.daemon, "claude_resume_uuid", return_value=("argv", self.UUID)), \
             patch.object(self.daemon, "_live_claude_processes_with_uuid", return_value=[]), \
             patch.object(self.daemon, "_claude_landing_fable_headroom", return_value=(True, "ok", 90.0)), \
             patch.object(self.daemon, "run_command", side_effect=no_tmux_or_input) as command:
            moved = self.daemon.resume_claude_panes(
                [hit], self._result(),
                {"homes": [str(source), str(target)], "fableReserveFloorPct": 20,
                 "watcher": {"autoResume": True, "resumeMode": "enforce"}},
                state, 1001.0, True, self.log, landed_account="2",
                inventory_source=lambda: inventory,
            )

        self.assertEqual([], moved)
        command.assert_not_called()
        pane = state["claudePanes"][self.PANE]
        self.assertTrue(pane["pendingBusy"])
        self.assertEqual("open", pane["wallRecoveryObligation"]["status"])
        self.assertEqual(self.UUID, pane["wallRecoveryObligation"]["sessionId"])
