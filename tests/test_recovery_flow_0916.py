"""Exact Forge recovery-flow regressions from the 2026-09-16 captures."""

from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from tests.test_subswitchd_unit import SubswitchdTestCase


FIXTURES = Path(__file__).with_name("fixtures")


class RecoveryFlow0916Tests(SubswitchdTestCase):
    """Keep dialog recognition and action safety in the same tested lifecycle."""

    NOW = datetime(2026, 9, 16, 13, 0, tzinfo=timezone.utc).timestamp()
    HOME = "/fixture/claude-4"
    PANE = "%1028"
    UUID = "123e4567-e240-4e72-86c6-89a3ad7299f9"

    def setUp(self):
        super().setUp()
        self.security = (FIXTURES / "recovery-flow-0916-security.txt").read_text(
            encoding="utf-8"
        )
        self.i18n_wait = (FIXTURES / "recovery-flow-0916-i18n-wait.txt").read_text(
            encoding="utf-8"
        )

    def test_exact_fable_dialog_is_a_current_wall_lifecycle_input(self):
        """A reviewed Fable dialog must not fall through to grammar-miss health."""

        wall = self.daemon._claude_usage_limit_dialog_match(self.security)

        self.assertIsNotNone(wall)
        self.assertEqual("usage-limit-dialog-fable", wall.kind)
        self.assertEqual("fable", self.daemon._claude_usage_limit_dialog_limit_kind(
            wall.kind
        ))
        self.assertEqual(
            {"stop": "1", "wait": "2", "usage-credits": "3"},
            self.daemon.claude_usage_limit_dialog_options(self.security),
        )

        listing = (
            "%s\t77\tclaude\t400\tsecurity\tsecurity\t/work\t@1\t"
            "forge-shell security\n" % self.PANE
        )

        def command(arguments, **_kwargs):
            if arguments[:2] == ["tmux", "list-panes"]:
                return 0, listing, ""
            if arguments[:2] == ["tmux", "capture-pane"]:
                return 0, self.security, ""
            raise AssertionError(arguments)

        state = self.daemon.default_state()
        with patch.object(self.daemon, "run_command", side_effect=command), \
                patch.object(self.daemon, "_pane_claude_info", return_value={
                    "home": self.HOME, "pids": ["77"], "claudePid": "77",
                }), patch.object(
                    self.daemon, "claude_live_uuid", return_value=("argv", self.UUID)
                ), patch.object(self.daemon, "refresh_forge_registry"), patch.object(
                    self.daemon, "_claude_exact_transcript", return_value=None
                ):
            hits = self.daemon.scan_claude_panes(
                state, self.NOW, self.log,
                inventory_source=lambda: {"77": {"start_time": 123.0}},
                config={"homes": [self.HOME]},
            )

        self.assertEqual(1, len(hits))
        self.assertEqual("usage-limit-dialog-fable", hits[0]["wallKind"])
        self.assertEqual(self.UUID, hits[0]["sessionId"])
        self.assertEqual(1, state["operationalCounters"]["wall_panes_recognized"])
        self.assertFalse(state.get("wallMissCaptures"))

    def test_dialog_wait_preserves_active_background_work(self):
        """The local Wait choice leaves background work in the same process."""

        required = self.daemon.CLAUDE_ACTION_REQUIRED_PREDICATES[
            "usage-limit-dialog"
        ]
        self.assertNotIn("background-absent", required)

        readiness = self.daemon._claude_resume_readiness(
            self.security, "77", False, self.HOME, self.UUID,
            {"77": {
                "argv": ["claude", "--resume", self.UUID],
                "executable": "claude",
                "environment": ["CLAUDE_CONFIG_DIR=" + self.HOME],
                "parent": "1", "start_time": 123.0,
            }},
            agent_pid="77", expected_wall=(
                "You've reached your Fable limit. Run /usage-credits to continue "
                "or switch models with /model."
            ), expected_pane_pid="77", expected_agent_pid="77",
            expected_agent_started_at=123.0,
        )
        self.assertTrue(readiness.background_pending)

        commands = []

        def command(arguments, **_kwargs):
            commands.append(list(arguments))
            if arguments[:2] == ["tmux", "display-message"]:
                return 0, "%s\t77\tclaude\t400\t0\n" % self.PANE, ""
            if arguments[:2] == ["tmux", "capture-pane"]:
                return 0, self.security, ""
            raise AssertionError(arguments)

        expected = {
            "paneId": self.PANE, "panePid": "77", "agentPid": "77",
            "agentStartedAt": 123.0, "home": self.HOME,
            "sessionId": self.UUID, "modalState": "usage-limit-dialog",
        }
        inventory = {
            "77": {
                "argv": ["claude", "--resume", self.UUID],
                "executable": "claude",
                "environment": ["CLAUDE_CONFIG_DIR=" + self.HOME],
                "parent": "1", "start_time": 123.0,
            },
        }
        with patch.object(self.daemon, "run_command", side_effect=command), \
                patch.object(
                    self.daemon, "claude_live_uuid", return_value=("argv", self.UUID)
                ):
            authorization = self.daemon._authorize_claude_action(
                self.PANE,
                "You've reached your Fable limit. Run /usage-credits to continue "
                "or switch models with /model.",
                "usage-limit-dialog", expected=expected,
                inventory_source=lambda: inventory,
            )
        self.assertTrue(authorization.authorized, authorization.reason)
        self.assertFalse(any(item[:2] == ["tmux", "send-keys"] for item in commands))

    def test_wait_between_current_banner_and_modal_blocks_independent_stop(self):
        """A Fable dialog's intervening current wait preserves its worker."""

        capture = self.security.replace(
            "✻ Waiting for 1 background agent to finish\n", "",
        ).replace(
            "\n\n  What do you want to do?",
            "\n\n✻ Waiting for 1 background agent to finish\n\n  What do you want to do?",
        )
        dialog = self.daemon._claude_usage_limit_dialog_match(capture)
        self.assertIsNotNone(dialog)
        self.assertTrue(self.daemon._claude_usage_limit_dialog_has_active_background(
            capture, dialog,
        ))

        def command(arguments, **_kwargs):
            if arguments[:2] == ["tmux", "display-message"]:
                return 0, "%s\t77\tclaude\t400\t0\n" % self.PANE, ""
            if arguments[:2] == ["tmux", "capture-pane"]:
                return 0, capture, ""
            raise AssertionError(arguments)

        expected = {
            "paneId": self.PANE, "panePid": "77", "agentPid": "77",
            "agentStartedAt": 123.0, "home": self.HOME,
            "sessionId": self.UUID, "modalState": "usage-limit-dialog",
        }
        inventory = {
            "77": {
                "argv": ["claude", "--resume", self.UUID],
                "executable": "claude",
                "environment": ["CLAUDE_CONFIG_DIR=" + self.HOME],
                "parent": "1", "start_time": 123.0,
            },
        }
        with patch.object(self.daemon, "run_command", side_effect=command), \
                patch.object(self.daemon, "claude_live_uuid", return_value=("argv", self.UUID)):
            authorization = self.daemon._authorize_claude_action(
                self.PANE,
                "You've reached your Fable limit. Run /usage-credits to continue "
                "or switch models with /model.",
                "usage-limit-dialog-independent-resume", expected=expected,
                inventory_source=lambda: inventory,
            )
        self.assertFalse(authorization.authorized)
        self.assertIn("background-absent", authorization.reason)

    def test_exact_native_wait_keeps_existing_obligation_and_never_types(self):
        """Client-owned waits are observed, not mistaken for continuation progress."""

        state = self.daemon.default_state()
        state["claudePanes"]["%1346"] = {
            "nudgeStatus": "sent",
            "nudgeAttemptId": "failed-compact-is-consumed",
            "wallRecoveryObligation": {
                "status": "open", "sessionId": self.UUID,
                "agentPid": "77", "agentStartedAt": 123.0,
                "hitAt": self.NOW - 60,
                "reason": "awaiting-post-dispatch-transcript-progress",
            },
        }
        state["claudeNudgeReservations"] = {
            "fixture": {
                "status": "sent", "pane": "%1346",
                "attemptId": "failed-compact-is-consumed",
                "identity": "fixture", "fingerprint": "fixture",
            },
        }
        listing = (
            "%1346\t77\tclaude\t400\ti18n\ti18n\t/work\t@2\t"
            "forge-shell i18n\n"
        )
        commands = []

        def command(arguments, **_kwargs):
            commands.append(list(arguments))
            if arguments[:2] == ["tmux", "list-panes"]:
                return 0, listing, ""
            if arguments[:2] == ["tmux", "capture-pane"]:
                return 0, self.i18n_wait, ""
            raise AssertionError(arguments)

        with patch.object(self.daemon, "run_command", side_effect=command), \
                patch.object(self.daemon, "_pane_claude_info", return_value={
                    "home": self.HOME, "pids": ["77"], "claudePid": "77",
                }), patch.object(self.daemon, "claude_live_uuid", return_value=("argv", self.UUID)) as live_uuid, \
                patch.object(self.daemon, "_claude_transcript_evidence", return_value={}) as transcript, \
                patch.object(self.daemon, "refresh_forge_registry"):
            hits = self.daemon.scan_claude_panes(
                state, self.NOW, self.log,
                inventory_source=lambda: {"77": {"start_time": 123.0}},
                config={"homes": [self.HOME]},
            )

        self.assertEqual(1, len(hits))
        self.assertIn("%1346", state["claudeQuotaWaits"])
        self.assertEqual("sent", state["claudePanes"]["%1346"]["nudgeStatus"])
        self.assertEqual(
            "open", state["claudePanes"]["%1346"]["wallRecoveryObligation"]["status"]
        )
        self.assertEqual("sent", state["claudeNudgeReservations"]["fixture"]["status"])
        self.assertTrue(live_uuid.called)
        self.assertTrue(transcript.called)
        self.assertEqual(self.UUID, state["claudeQuotaWaits"]["%1346"]["sessionId"])
        self.assertFalse(any(item[:2] == ["tmux", "send-keys"] for item in commands))

    def test_hidden_shared_holder_model_remains_unknown(self):
        """A missing footer is not permission to infer a source-home model."""

        inventory = {str(pid): {"claude": True} for pid in range(1, 14)}
        panes = [
            {"agentPid": str(pid), "home": self.HOME,
             "screenCapture": "fable" if pid == 1 else "opus"}
            for pid in range(1, 13)
        ]
        with patch.object(
                self.daemon, "_claude_process_argv",
                return_value=(["claude"], self.HOME),
        ), patch.object(
                self.daemon, "_claude_footer_model", side_effect=lambda value: value,
        ):
            self.assertIsNone(self.daemon._claude_lane_models(
                self.HOME, inventory, panes,
            ))
