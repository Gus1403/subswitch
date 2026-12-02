"""Offline regressions for current native Codex walls and source-bound fallback."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "daemon"))

import subswitchd
from policy import (
    AccountSnapshot, PolicyConfig, PolicyState, ProviderSnapshot, Window,
    WindowKind, codex_actual_limit_fallback, evaluate,
)


NOW = 1000.0
WARNING = (
    "⚠ Heads up, you have less than 25% of your weekly limit left. "
    "Run /status for a breakdown."
)
OFFER = "• You have 2 usage limit resets available. Run /usage to use one."
WALL = (
    "■ You've hit your usage limit. Visit "
    "https://chatgpt.com/codex/settings/usage to purchase more credits "
    "or try again at Sep 19th, 2026 8:56 PM."
)



class EmptyProcRootMixin:
    """Source-exit proof reads procfs directly; fixtures supply an empty one.

    An empty inventory no longer proves exit on its own, so every fixture
    that models an exited source also proves the PID absent from procfs.
    """

    def setUp(self):
        super().setUp()
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        proc = Path(root.name) / "proc"
        proc.mkdir()
        patcher = patch.object(subswitchd, "CLAUDE_PROC_ROOT", proc)
        patcher.start()
        self.addCleanup(patcher.stop)


class NativeNoticeTests(unittest.TestCase):
    def test_exact_native_warning_after_current_wall(self):
        for tail in (WARNING, WARNING + "\n\n" + OFFER,
                     OFFER + "\n\n" + WARNING):
            with self.subTest(tail=tail):
                capture = "prior answer\n\n" + WALL + "\n\n" + tail + "\n\n›\n"
                self.assertIsNotNone(subswitchd.pane_message_offset(capture, 0, pane="%offline"))

    def test_warning_alone_quotation_and_later_progress_are_not_walls(self):
        captures = (
            WARNING + "\n\n›\n",
            "• Example output:\n  " + WALL + "\n\n" + WARNING + "\n\n›\n",
            "  " + WALL + "\n\n" + WARNING + "\n\n›\n",
            WALL + "\n\n" + WARNING + "\n\n• New work completed\n\n›\n",
            WALL + "\n\n" + WARNING + "\n\n› new unsent task\n",
        )
        for capture in captures:
            with self.subTest(capture=capture[:45]):
                self.assertIsNone(subswitchd.pane_message_offset(capture, 0, pane="%offline"))

    def test_native_suggestions_need_styled_empty_editor(self):
        for suggestion in ("Explain this codebase", "Summarize recent commits",
                           "Implement {feature}", "Write tests for @filename"):
            with self.subTest(suggestion=suggestion):
                capture = WALL + "\n\n› " + suggestion + "\n"
                styled = capture.replace(
                    "› " + suggestion,
                    "\x1b[1m›\x1b[0m \x1b[2m" + suggestion + "\x1b[0m",
                )
                self.assertIsNone(subswitchd.pane_message_offset(capture, 0, pane="%offline"))
                self.assertIsNotNone(subswitchd.pane_message_offset(
                    capture, 0, pane="%offline", styled_capture=styled,
                ))
                hit = {"pane": "%offline", "agentPid": "42", "screenCapture": capture,
                       "screenCaptureStyled": styled}
                log = type("Log", (), {"write": lambda *args: None})()
                self.assertTrue(subswitchd._codex_pane_resume_ready(
                    hit, {}, subswitchd.default_state(), NOW, log,
                    {"42": {"argv": ["codex"]}},
                ))
                self.assertFalse(subswitchd._codex_pane_resume_ready(
                    {**hit, "screenCaptureStyled": capture}, {},
                    subswitchd.default_state(), NOW, log, {"42": {"argv": ["codex"]}},
                ))
                self.assertFalse(subswitchd._codex_pane_resume_ready(
                    {**hit, "screenCapture": capture + "  Unsent second paragraph\n",
                     "screenCaptureStyled": capture + "  Unsent second paragraph\n"},
                    {}, subswitchd.default_state(), NOW, log,
                    {"42": {"argv": ["codex"]}},
                ))


class ForgeShellSuccessorTests(EmptyProcRootMixin, unittest.TestCase):
    def test_tmux_create_refusal_is_terminal_but_timeout_remains_uncertain(self):
        for code, error, expected in (
            (1, "can't find session: $1", "failed"),
            (127, "timed out after 10 seconds", "prepared"),
        ):
            with self.subTest(code=code), tempfile.TemporaryDirectory() as root:
                source, target = (Path(root) / name for name in ("source", "target"))
                uuid = "123e4567-34fd-4a65-80a6-e70094f90490"
                transcript = source / "sessions" / ("rollout-2026-09-25-" + uuid + ".jsonl")
                transcript.parent.mkdir(parents=True)
                transcript.write_text(json.dumps({"type": "session_meta", "payload": {"id": uuid}}) + "\n")
                hit = {"pane": "%fixture", "session": "fixture", "sessionId": uuid,
                       "home": str(source), "agentPid": "42", "agentStartedAt": 1,
                       "transcriptPath": str(transcript), "fingerprint": "wall", "launchArgs": []}
                state = subswitchd.default_state()
                state["panes"]["%fixture"] = {"resumeObservation": {
                    "status": "source-exit-pending", "sessionId": uuid, "targetHome": str(target),
                    "sourceAgentPid": "42", "sourceAgentStartedAt": 1,
                    "sourcePanePid": "10", "sourcePaneStartedAt": 2,
                    "sourceSessionId": "$1", "sourceWindowId": "@1", "sourceCwd": root,
                    "sourceKind": "shell"}}

                def command(argv, **_kwargs):
                    if argv == subswitchd.tmux_argv_codex_resume_status("%fixture"):
                        return 0, "%fixture\t10\t0", ""
                    if argv[-1:] == ["#{session_id}\t#{window_id}\t#{pane_current_path}\t#{pane_id}\t#{pane_pid}"]:
                        return 0, "$1\t@1\t" + root + "\t%fixture\t10", ""
                    if argv[:2] == ["tmux", "new-window"]:
                        return code, "", error
                    return 0, "", ""

                log = type("Log", (), {"write": lambda *args: None})()
                with patch.object(subswitchd, "STATE_PATH", Path(root) / "state.json"), \
                     patch.object(subswitchd, "_acquire_persistence_lock", return_value=None), \
                     patch.object(subswitchd, "run_command", side_effect=command):
                    self.assertFalse(subswitchd._finish_codex_resume(
                        hit, str(target), {}, state, NOW, log, None,
                        lambda: {"10": {"argv": ["bash"], "start_time": 2}}))
                attempt = state["panes"]["%fixture"]["resumeObservation"]
                self.assertEqual(expected, attempt["status"])
                self.assertTrue(attempt["targetDispatchAttempted"])
                self.assertEqual(code == 1, any(
                    item.get("kind") == "resume-failed" for item in state["incidents"].values()))

    def test_dedicated_node_owner_uses_direct_exit_and_restores_remain_option(self):
        with tempfile.TemporaryDirectory() as root:
            source, target = (Path(root) / name for name in ("source", "target"))
            uuid = "123e4567-e89b-12d3-a456-426614174001"
            transcript = source / "sessions" / ("rollout-2026-09-25-" + uuid + ".jsonl")
            transcript.parent.mkdir(parents=True)
            transcript.write_text(json.dumps({"type": "session_meta", "payload": {"id": uuid}}) + "\n")
            capture = WALL + "\n›\n"
            hit = {"pane": "%node", "session": "node", "sessionId": uuid,
                   "home": str(source), "agentPid": "42", "agentStartedAt": 1,
                   "transcriptPath": str(transcript), "fingerprint": subswitchd.pane_message_offset(
                       capture, 0, pane="%node"), "fingerprintProvenance": "terminal-pane",
                   "screenCapture": capture, "screenCaptureStyled": capture,
                   "launchArgs": ["--model", "gpt-6-sol", "-a", "never", "-C", root]}
            inventory = {
                "10": {"argv": ["node", "/opt/@openai/codex/bin/codex.js"],
                       "executable": "/usr/bin/node", "start_time": 2},
                "42": {"argv": ["codex", "--model", "gpt-6-sol", "-a", "never", "-C", root],
                       "executable": "/usr/bin/codex", "parent": "10", "start_time": 1,
                       "open_paths": [str(transcript)]},
            }
            calls = []
            pane_dead = False
            pane_owner = "10"

            def command(argv, **_kwargs):
                nonlocal pane_dead, pane_owner
                calls.append(argv)
                if argv[:2] == ["tmux", "capture-pane"]:
                    return 0, capture, ""
                if argv == subswitchd.tmux_argv_orphan_pane_identity("%node"):
                    return 0, "%node\t10", ""
                if argv == subswitchd.tmux_argv_codex_resume_status("%node"):
                    return 0, "%node\t" + pane_owner + "\t" + ("1" if pane_dead else "0"), ""
                if argv[:2] == ["tmux", "show-options"]:
                    return 0, "off", ""
                if argv[:2] == ["tmux", "send-keys"]:
                    inventory.pop("42")
                    inventory.pop("10")
                    return 0, "", ""
                if argv[:2] == ["tmux", "respawn-pane"]:
                    return 0, "", ""
                return 0, "", ""

            state = subswitchd.default_state()
            log = type("Log", (), {"write": lambda *args: None})()
            with patch.object(subswitchd, "STATE_PATH", Path(root) / "state.json"), \
                 patch.object(subswitchd, "_acquire_persistence_lock", return_value=None), \
                 patch.object(subswitchd, "run_command", side_effect=command), \
                 patch.object(subswitchd, "_pane_codex_home", return_value=str(source)), \
                 patch.object(subswitchd, "pane_codex_session", return_value=uuid), \
                 patch.object(subswitchd, "_codex_rollout_transcript_path", return_value=str(transcript)), \
                 patch.object(subswitchd.time, "sleep"):
                subswitchd.resume_panes([hit], str(target),
                    {"_resumeMode": "enforce", "watcher": {"autoResume": True}},
                    state, NOW, True, True, log, inventory_source=lambda: inventory)
                attempt = state["panes"]["%node"].get("resumeObservation")
                self.assertIsNotNone(attempt)
                self.assertEqual("direct", attempt["sourceKind"])
                self.assertEqual("source-exit-pending", attempt["status"])
                self.assertEqual("off", attempt["sourceRemainOnExit"])
                self.assertEqual("10", attempt["sourcePanePid"])
                self.assertEqual(2, attempt["sourcePaneStartedAt"])
                self.assertFalse(any(argv[:2] == ["tmux", "respawn-pane"] for argv in calls))
                pane_dead = True
                pane_owner = "99"
                self.assertFalse(subswitchd._finish_codex_resume(
                    hit, str(target), {}, state, NOW + 1, log, None, lambda: inventory))
                self.assertFalse(any(argv[:2] == ["tmux", "respawn-pane"] for argv in calls))
                pane_owner = "10"
                self.assertTrue(subswitchd._finish_codex_resume(
                    hit, str(target), {}, state, NOW + 1, log, None, lambda: inventory))
                destination_path = target / "sessions" / transcript.name
                destination = {"pane": "%node", "sessionId": uuid, "home": str(target),
                               "agentPid": "55", "agentStartedAt": 3,
                               "transcriptPath": str(destination_path)}
                subswitchd._reconcile_codex_direct_dispatch(destination, state, {
                    "55": {"argv": ["codex", "resume", uuid], "executable": "codex",
                           "start_time": 3, "open_paths": [str(destination_path)]}}, NOW + 2)
            self.assertEqual(1, sum(argv[:2] == ["tmux", "send-keys"] for argv in calls))
            self.assertEqual(1, sum(argv[:2] == ["tmux", "respawn-pane"] for argv in calls))
            self.assertFalse(any(argv[:2] == ["tmux", "new-window"] for argv in calls))
            self.assertIn(["tmux", "set-option", "-p", "-t", "%node", "remain-on-exit", "off"], calls)
            respawn = next(argv for argv in calls if argv[:2] == ["tmux", "respawn-pane"])
            self.assertIn("--model gpt-6-sol", respawn[-1])
            self.assertIn("-a never", respawn[-1])
            self.assertIn("-C " + root, respawn[-1])

    def test_resume_launch_preserves_explicit_codex_working_directory(self):
        self.assertEqual(
            ["-C", "/repo", "--cd=/another-repo", "-a", "never"],
            subswitchd._codex_resume_launch_args(
                ["codex", "-C", "/repo", "--cd=/another-repo", "-a", "never",
                 "-c", "secret=omitted"]),
        )

    def test_direct_late_exit_keeps_receipt_then_restores_option_after_dispatch(self):
        with tempfile.TemporaryDirectory() as root:
            source, target = (Path(root) / name for name in ("source", "target"))
            uuid = "123e4567-34fd-4a65-80a6-e70094f90490"
            transcript = source / "sessions" / ("rollout-2026-09-25-" + uuid + ".jsonl")
            transcript.parent.mkdir(parents=True)
            transcript.write_text(json.dumps({"type": "session_meta", "payload": {"id": uuid}}) + "\n")
            hit = {"pane": "%direct", "sessionId": uuid, "home": str(source),
                   "agentPid": "42", "agentStartedAt": 1, "transcriptPath": str(transcript),
                   "fingerprint": "wall", "launchArgs": []}
            state = subswitchd.default_state()
            state["panes"]["%direct"] = {"resumeAttemptFingerprint": "wall", "resumeObservation": {
                "status": "source-exit-pending", "sessionId": uuid, "targetHome": str(target),
                "sourceAgentPid": "42", "sourceAgentStartedAt": 1,
                "sourceHit": hit, "sourceKind": "direct", "sourceRemainOnExit": "off"}}
            calls = []

            def command(argv, **_kwargs):
                calls.append(argv)
                if argv == subswitchd.tmux_argv_codex_resume_status("%direct"):
                    return 0, "%direct\t42\t1", ""
                return 0, "", ""

            log = type("Log", (), {"write": lambda *args: None})()
            with patch.object(subswitchd, "STATE_PATH", Path(root) / "state.json"), \
                 patch.object(subswitchd, "_acquire_persistence_lock", return_value=None), \
                 patch.object(subswitchd, "run_command", side_effect=command):
                self.assertFalse(subswitchd._finish_codex_resume(
                    hit, str(target), {}, state, NOW, log, None,
                    lambda: {"42": {"argv": ["codex"], "executable": "codex",
                                   "start_time": 1, "open_paths": [str(transcript)]}}))
                self.assertEqual("source-exit-pending", state["panes"]["%direct"]["resumeObservation"]["status"])
                self.assertFalse(any(argv[:2] == ["tmux", "set-option"] for argv in calls))
                self.assertTrue(subswitchd._finish_codex_resume(
                    hit, str(target), {}, state, NOW + 1, log, None, lambda: {}))
                self.assertIn("sourceRemainOnExit", state["panes"]["%direct"]["resumeObservation"])
                self.assertFalse(any(argv[:2] == ["tmux", "set-option"] for argv in calls))
                destination_path = target / "sessions" / transcript.name
                destination = {"pane": "%direct", "sessionId": uuid, "home": str(target),
                               "agentPid": "55", "agentStartedAt": 3,
                               "transcriptPath": str(destination_path)}
                subswitchd._reconcile_codex_direct_dispatch(destination, state, {
                    "55": {"argv": ["codex", "resume", uuid], "executable": "codex",
                           "start_time": 3, "open_paths": [str(destination_path)]}}, NOW + 2)
            self.assertEqual(1, sum(argv[:2] == ["tmux", "respawn-pane"] for argv in calls))
            self.assertIn(["tmux", "set-option", "-p", "-t", "%direct", "remain-on-exit", "off"], calls)
            self.assertNotIn("sourceRemainOnExit", state["panes"]["%direct"]["resumeObservation"])

    def test_forge_shell_route_preserves_shell_job_and_sends_only_one_interrupt(self):
        with tempfile.TemporaryDirectory() as root:
            source, target = (Path(root) / name for name in ("source", "target"))
            uuid = "123e4567-34fd-4a65-80a6-e70094f90490"
            transcript = source / "sessions" / ("rollout-2026-09-25-" + uuid + ".jsonl")
            transcript.parent.mkdir(parents=True)
            transcript.write_text(json.dumps({"type": "session_meta", "payload": {"id": uuid}}) + "\n")
            capture = WALL + "\n›\n"
            hit = {"pane": "%fixture", "session": "fixture", "sessionId": uuid,
                   "home": str(source), "agentPid": "42", "agentStartedAt": 1,
                   "transcriptPath": str(transcript), "fingerprint": subswitchd.pane_message_offset(
                       capture, 0, pane="%fixture"), "fingerprintProvenance": "terminal-pane",
                   "screenCapture": capture, "screenCaptureStyled": capture, "launchArgs": ["--model", "gpt-6-sol"]}
            inventory = {
                "10": {"argv": ["bash", "--rcfile", "forge/bashrc", "-i"],
                       "executable": "/bin/bash", "start_time": 2, "parent": "1"},
                "30": {"argv": ["node", "/tmp/@openai/codex/bin/codex.js"],
                       "executable": "node", "parent": "10", "start_time": 2},
                "42": {"argv": ["codex", "--model", "gpt-6-sol"], "executable": "codex",
                       "parent": "30", "start_time": 1, "open_paths": [str(transcript)]},
                "777": {"argv": ["sleep", "300"], "executable": "sleep",
                        "parent": "10", "start_time": 2},
            }
            calls = []

            def command(argv, **_kwargs):
                calls.append(argv)
                if argv[:2] == ["tmux", "capture-pane"]:
                    return 0, capture, ""
                if argv == subswitchd.tmux_argv_orphan_pane_identity("%fixture"):
                    return 0, "%fixture\t10", ""
                if argv == subswitchd.tmux_argv_codex_resume_status("%fixture"):
                    return 0, "%fixture\t10\t0", ""
                if argv[-1:] == ["#{session_id}\t#{window_id}\t#{pane_current_path}\t#{pane_id}\t#{pane_pid}"]:
                    return 0, "$1\t@1\t" + root + "\t%fixture\t10", ""
                if argv[-1:] == ["#{window_id}\t#{pane_id}"]:
                    return 0, "@1\t%fixture", ""
                if argv[:2] == ["tmux", "send-keys"]:
                    inventory.pop("42")
                    inventory.pop("30")
                    return 0, "", ""
                if argv[:2] == ["tmux", "new-window"]:
                    return 0, "@2\t%new", ""
                return 0, "", ""

            state = subswitchd.default_state()
            log = type("Log", (), {"write": lambda *args: None})()
            with patch.object(subswitchd, "STATE_PATH", Path(root) / "state.json"), \
                 patch.object(subswitchd, "_acquire_persistence_lock", return_value=None), \
                 patch.object(subswitchd, "run_command", side_effect=command), \
                 patch.object(subswitchd, "_pane_codex_home", return_value=str(source)), \
                 patch.object(subswitchd, "pane_codex_session", return_value=uuid), \
                 patch.object(subswitchd, "_codex_rollout_transcript_path", return_value=str(transcript)), \
                 patch.object(subswitchd.time, "sleep"):
                moved = subswitchd.resume_panes(
                    [hit], str(target), {"_resumeMode": "enforce", "watcher": {"autoResume": True}},
                    state, NOW, True, True, log, inventory_source=lambda: inventory)
            self.assertEqual(["%fixture->%fixture@" + str(target)], moved)
            self.assertIn("10", inventory)
            self.assertIn("777", inventory)
            self.assertEqual(1, sum(argv[:2] == ["tmux", "send-keys"] for argv in calls))
            self.assertFalse(any(argv[:2] == ["tmux", "set-option"] for argv in calls))

    def test_exited_codex_in_surviving_shell_creates_detached_owned_successor(self):
        with tempfile.TemporaryDirectory() as root:
            source, target = (Path(root) / name for name in ("source", "target"))
            uuid = "123e4567-34fd-4a65-80a6-e70094f90490"
            transcript = source / "sessions" / ("rollout-2026-09-25-" + uuid + ".jsonl")
            transcript.parent.mkdir(parents=True)
            transcript.write_text(json.dumps({"type": "session_meta", "payload": {"id": uuid}}) + "\n")
            hit = {"pane": "%fixture", "session": "fixture", "sessionId": uuid,
                   "home": str(source), "agentPid": "42", "agentStartedAt": 1,
                   "transcriptPath": str(transcript), "fingerprint": "wall",
                   "launchArgs": ["--model", "gpt-6-sol", "--dangerously-bypass-approvals-and-sandbox"]}
            state = subswitchd.default_state()
            state["panes"]["%fixture"] = {"resumeAttemptFingerprint": "wall", "resumeObservation": {
                "status": "source-exit-pending", "sessionId": uuid, "targetHome": str(target),
                "sourceAgentPid": "42", "sourceAgentStartedAt": 1,
                "sourceHit": hit, "sourcePanePid": "10", "sourcePaneStartedAt": 2,
                "sourceSessionId": "$1", "sourceWindowId": "@1", "sourceCwd": root,
                "sourceKind": "shell"}}
            calls = []

            def command(argv, **_kwargs):
                calls.append(argv)
                if argv == subswitchd.tmux_argv_codex_resume_status("%fixture"):
                    return 0, "%fixture\t10\t0", ""
                if argv[-1:] == ["#{session_id}\t#{window_id}\t#{pane_current_path}\t#{pane_id}\t#{pane_pid}"]:
                    return 0, "$1\t@1\t" + root + "\t%fixture\t10", ""
                if argv[:2] == ["tmux", "new-window"]:
                    return 0, "@2\t%new", ""
                return 0, "", ""

            log = type("Log", (), {"write": lambda *args: None})()
            with patch.object(subswitchd, "STATE_PATH", Path(root) / "state.json"), \
                 patch.object(subswitchd, "_acquire_persistence_lock", return_value=None), \
                 patch.object(subswitchd, "run_command", side_effect=command):
                self.assertTrue(subswitchd._finish_codex_resume(
                    hit, str(target), {}, state, NOW, log, None, lambda: {
                        "10": {"argv": ["bash"], "executable": "/bin/bash", "start_time": 2}
                    }))
            self.assertEqual(1, sum(argv[:2] == ["tmux", "new-window"] for argv in calls))
            self.assertFalse(any(argv[:2] == ["tmux", "respawn-pane"] for argv in calls))
            create = next(argv for argv in calls if argv[:2] == ["tmux", "new-window"])
            self.assertIn("-d", create)
            self.assertEqual(root, create[create.index("-c") + 1])
            self.assertIn("CODEX_HOME=" + str(target), create[-1])
            self.assertIn("--model gpt-6-sol", create[-1])
            self.assertIn("--dangerously-bypass-approvals-and-sandbox", create[-1])
            self.assertIn("resume " + uuid, create[-1])
            attempt = state["panes"]["%fixture"]["resumeObservation"]
            self.assertEqual("%new", attempt["destinationPane"])
            self.assertTrue(attempt["targetDispatchAttempted"])

    def test_lost_reply_adopts_exact_owner_once_and_credits_destination_progress(self):
        with tempfile.TemporaryDirectory() as root:
            source, target = (Path(root) / name for name in ("source", "target"))
            uuid = "123e4567-34fd-4a65-80a6-e70094f90490"
            relative = Path("sessions") / ("rollout-2026-09-25-" + uuid + ".jsonl")
            transcript = source / relative
            transcript.parent.mkdir(parents=True)
            transcript.write_text(json.dumps({"type": "session_meta", "payload": {"id": uuid}}) + "\n")
            hit = {"pane": "%fixture", "session": "fixture", "sessionId": uuid,
                   "home": str(source), "agentPid": "42", "agentStartedAt": 1,
                   "transcriptPath": str(transcript), "fingerprint": "wall", "launchArgs": []}
            state = subswitchd.default_state()
            state["panes"]["%fixture"] = {"resumeAttemptFingerprint": "wall", "resumeObservation": {
                "status": "source-exit-pending", "sessionId": uuid, "targetHome": str(target),
                "sourceAgentPid": "42", "sourceAgentStartedAt": 1, "sourceHit": hit,
                "sourcePanePid": "10", "sourcePaneStartedAt": 2, "sourceSessionId": "$1",
                "sourceWindowId": "@1", "sourceCwd": root, "sourceKind": "shell",
                "sourceWasSelected": True}}
            selected = "@1\t%fixture"
            duplicate_window = False
            wrong_cwd = False
            renamed_window = False
            calls = []

            def command(argv, **_kwargs):
                calls.append(argv)
                if argv == subswitchd.tmux_argv_codex_resume_status("%fixture"):
                    return 0, "%fixture\t10\t0", ""
                if argv[-1:] == ["#{session_id}\t#{window_id}\t#{pane_current_path}\t#{pane_id}\t#{pane_pid}"]:
                    return 0, "$1\t@1\t" + root + "\t%fixture\t10", ""
                if argv[:2] == ["tmux", "new-window"]:
                    return 124, "", "reply lost"
                if argv == subswitchd.tmux_argv_replacement_inventory("window"):
                    name = state["panes"]["%fixture"]["resumeObservation"]["successorName"]
                    rows = "@2\t$1\t" + ("renamed" if renamed_window else name) + "\t\n"
                    if duplicate_window:
                        rows += "@3\t$1\t" + name + "\t\n"
                    return 0, rows, ""
                if argv[-1:] == ["#{session_id}\t#{window_id}\t#{pane_id}\t#{pane_current_path}"]:
                    return 0, "$1\t@2\t%new\t" + ("/wrong" if wrong_cwd else root), ""
                if argv[-1:] == ["#{window_id}\t#{pane_id}"]:
                    return 0, selected, ""
                return 0, "", ""

            log = type("Log", (), {"write": lambda *args: None})()
            state_path = Path(root) / "state.json"
            with patch.object(subswitchd, "STATE_PATH", state_path), \
                 patch.object(subswitchd, "_acquire_persistence_lock", return_value=None), \
                 patch.object(subswitchd, "run_command", side_effect=command):
                self.assertFalse(subswitchd._finish_codex_resume(
                    hit, str(target), {}, state, NOW, log, None,
                    lambda: {"10": {"start_time": 2}}))
                saved = subswitchd.merge_state(subswitchd.load_json(state_path, {}))
                attempt = saved["panes"]["%fixture"]["resumeObservation"]
                self.assertEqual("prepared", attempt["status"])
                self.assertTrue(attempt["targetDispatchAttempted"])
                self.assertFalse(subswitchd._finish_codex_resume(
                    hit, str(target), {}, saved, NOW + 1, log, None,
                    lambda: {"10": {"start_time": 2}}))
                self.assertEqual(1, sum(argv[:2] == ["tmux", "new-window"] for argv in calls))
                target_file = target / relative
                with target_file.open("a") as stream:
                    stream.write(json.dumps({"type": "event_msg", "payload": {
                        "type": "agent_message", "message": "task progressed"}}) + "\n")
                destination = {"pane": "%new", "sessionId": uuid,
                               "home": str(target), "agentPid": "55", "agentStartedAt": 3,
                               "transcriptPath": str(target_file)}
                inventory = {"55": {"argv": ["codex", "resume", uuid],
                                    "executable": "codex", "start_time": 3,
                                    "open_paths": [str(target_file)]}}
                for altered in ({**destination, "sessionId": "wrong"},
                                {**destination, "home": str(source)},
                                {**destination, "agentStartedAt": 1},
                                {**destination, "transcriptPath": str(transcript)}):
                    subswitchd._reconcile_codex_successor(altered, saved, inventory,
                                                           NOW + 2, log)
                    self.assertEqual("prepared", attempt["status"])
                duplicate_window = True
                subswitchd._reconcile_codex_successor(destination, saved, inventory,
                                                       NOW + 2, log)
                self.assertEqual("prepared", attempt["status"])
                duplicate_window = False
                wrong_cwd = True
                subswitchd._reconcile_codex_successor(destination, saved, inventory,
                                                       NOW + 2, log)
                self.assertEqual("prepared", attempt["status"])
                wrong_cwd = False
                renamed = subswitchd.merge_state(json.loads(json.dumps(saved)))
                renamed_attempt = renamed["panes"]["%fixture"]["resumeObservation"]
                renamed_attempt.update(status="dispatched", destinationWindow="@2",
                                       destinationPane="%new")
                renamed_window = True
                selected = "@9\t%other"
                subswitchd._reconcile_codex_successor(destination, renamed, inventory,
                                                       NOW + 2, log)
                self.assertEqual("confirmed", renamed_attempt["status"])
                renamed_window = False
                source_incident = subswitchd.open_incident(
                    saved, "codex", "%fixture", "resume-failed", "resume-failed",
                    "source pending", "", None, NOW, log, False)
                destination_incident = subswitchd.open_incident(
                    saved, "codex", "%new", "resume-failed", "resume-failed",
                    "unrelated destination issue", "", None, NOW, log, False)
                unfocused = subswitchd.merge_state(json.loads(json.dumps(saved)))
                selected = "@9\t%other"
                subswitchd._reconcile_codex_successor(destination, unfocused, inventory,
                                                       NOW + 2, log)
                self.assertEqual("confirmed", unfocused["panes"]["%fixture"]
                                 ["resumeObservation"]["status"])
                self.assertFalse(any(argv[:2] == ["tmux", "select-window"] for argv in calls))
                selected = "@1\t%fixture"
                subswitchd._reconcile_codex_successor(destination, saved, inventory,
                                                       NOW + 2, log)
                self.assertEqual("confirmed", attempt["status"])
                self.assertEqual("%new", attempt["destinationPane"])
                self.assertEqual("confirmed", saved["panes"]["%new"]
                                 ["resumeObservation"]["status"])
                self.assertEqual("%fixture", saved["panes"]["%new"]
                                 ["resumeObservation"]["sourcePane"])
                self.assertEqual(1, sum(argv[:2] == ["tmux", "select-window"] for argv in calls))
                self.assertEqual(1, saved["operationalCounters"]["panes_resumed"])
                self.assertEqual("resolved", saved["incidents"][source_incident]["status"])
                self.assertEqual("open", saved["incidents"][destination_incident]["status"])
                subswitchd._reconcile_codex_successor(destination, saved, inventory,
                                                       NOW + 3, log)
                self.assertEqual(1, sum(argv[:2] == ["tmux", "new-window"] for argv in calls))


class PerSourceFallbackTests(EmptyProcRootMixin, unittest.TestCase):
    def test_inactive_current_wall_admits_fresh_99_percent_peer(self):
        config = PolicyConfig(weekly_threshold=95.0, require_five_hour=False)
        def account(home, used, *, allowed=True, seen=NOW, wall=False):
            return AccountSnapshot(
                home, (Window("weekly", used, WindowKind.WEEKLY, NOW + 3600),),
                seen, probe_allowed=allowed, probe_succeeded_at=seen,
                probe_started_at=seen, limit_observed=wall,
            )
        snapshot = ProviderSnapshot("codex", "pointer", (
            account("pointer", 96), account("source", 100), account("peer", 99),
        ))
        result = evaluate(snapshot, PolicyState(), config, NOW)
        self.assertFalse(codex_actual_limit_fallback(snapshot, config, NOW))
        self.assertTrue(codex_actual_limit_fallback(
            snapshot, config, NOW, source_account_id="source", source_wall_proven=True,
        ))
        self.assertEqual("pointer", subswitchd.healthy_codex_target(
            snapshot, result, config, NOW, None,
            source_home="source", source_wall_proven=True,
        ))
        self.assertIsNone(subswitchd.healthy_codex_target(
            snapshot, result, config, NOW, None,
            source_home="source", source_wall_proven=False,
        ))
        for bad_peer in (account("pointer", 100), account("pointer", 96, allowed=False),
                         account("pointer", 96, seen=NOW - 100000), account("pointer", 96, wall=True)):
            with self.subTest(bad_peer=bad_peer):
                variant = ProviderSnapshot("codex", "pointer", (
                    bad_peer, account("source", 100), account("peer", 99),
                ))
                variant_result = evaluate(variant, PolicyState(), config, NOW)
                self.assertNotEqual("pointer", subswitchd.healthy_codex_target(
                    variant, variant_result, config, NOW, None,
                    source_home="source", source_wall_proven=True,
                ))

    def test_watcher_uses_only_current_attributed_hits_and_excludes_all_walls(self):
        config = PolicyConfig(weekly_threshold=95.0, require_five_hour=False)
        def account(home, used):
            return AccountSnapshot(
                home, (Window("weekly", used, WindowKind.WEEKLY, NOW + 3600),),
                NOW, probe_allowed=True, probe_succeeded_at=NOW,
                probe_started_at=NOW,
            )
        snapshot = ProviderSnapshot("codex", "pointer", (
            account("pointer", 96), account("source", 100), account("peer", 99),
        ))
        result = evaluate(snapshot, PolicyState(), config, NOW)
        hit = {"home": "source", "fingerprintProvenance": "terminal-pane",
               "currentWallObserved": True, "sessionId": "uuid", "agentPid": "42",
               "agentStartedAt": 5, "transcriptPath": "/tmp/rollout.jsonl",
               "fingerprint": "current"}
        picker = subswitchd._watcher_codex_target
        self.assertEqual("pointer", picker(snapshot, result, config, NOW, None, [hit]))
        for unproved in ({**hit, "currentWallObserved": False},
                         {**hit, "fingerprintProvenance": "quoted-prose"},
                         {**hit, "home": "other"},
                         {**hit, "authDead": True}):
            with self.subTest(unproved=unproved):
                self.assertIsNone(picker(snapshot, result, config, NOW, None, [unproved]))
        self.assertEqual("peer", picker(snapshot, result, config, NOW, None, [
            hit, {**hit, "home": "pointer"},
        ]))
        self.assertEqual("peer", picker(snapshot, result, config, NOW, None, [
            hit, {**hit, "home": "pointer", "sessionId": ""},
        ]))

    def test_mixed_panes_do_not_borrow_other_source_wall_authority(self):
        config = PolicyConfig(weekly_threshold=95.0, require_five_hour=False)

        def account(home, used):
            return AccountSnapshot(
                home, (Window("weekly", used, WindowKind.WEEKLY, NOW + 3600),),
                NOW, probe_allowed=True, probe_succeeded_at=NOW,
                probe_started_at=NOW,
            )

        snapshot = ProviderSnapshot("codex", "source", (
            account("source", 100), account("peer", 99),
        ))
        result = evaluate(snapshot, PolicyState(), config, NOW)
        wall = {"home": "source", "pane": "%1", "sessionId": "wall-uuid",
                "agentPid": "10", "agentStartedAt": 1, "transcriptPath": "/tmp/wall.jsonl",
                "fingerprint": "wall", "fingerprintProvenance": "terminal-pane",
                "currentWallObserved": True}
        unrelated = {"home": "source", "pane": "%2", "authDead": True,
                     "fingerprint": "auth-dead", "sessionId": "other-uuid"}
        picker = subswitchd._watcher_codex_target
        self.assertEqual("peer", picker(snapshot, result, config, NOW, None,
                                        [wall, unrelated], source_hit=wall))
        self.assertIsNone(picker(snapshot, result, config, NOW, None,
                                 [wall, unrelated], source_hit=unrelated))
        pending = {**wall, "currentWallObserved": False, "pendingTargetHome": "peer"}
        self.assertEqual("peer", picker(snapshot, result, config, NOW + 1, None,
                                        [pending, unrelated], source_hit=pending))
        blocked = ProviderSnapshot("codex", "source", (
            account("source", 100), account("peer", 100),
        ))
        self.assertIsNone(picker(blocked, evaluate(blocked, PolicyState(), config, NOW),
                                 config, NOW, None, [pending], source_hit=pending))

    def test_terminal_wall_is_rechecked_before_resume(self):
        original = WALL + "\n\n" + WARNING + "\n\n›\n"
        hit = {
            "pane": "%offline", "fingerprintProvenance": "terminal-pane",
            "fingerprint": subswitchd.pane_message_offset(original, 0, pane="%offline"),
        }
        log = type("Log", (), {"write": lambda *args: None})()
        for current, expected in ((original, True),
                                  (WARNING + "\n\n›\n", False),
                                  (original + "• Later work\n", False)):
            with self.subTest(current=current[-30:]), patch.object(
                subswitchd, "run_command", return_value=(0, current, ""),
            ), patch.object(
                subswitchd, "_codex_pane_resume_ready", return_value=True,
            ) as ready:
                actual = subswitchd._fresh_codex_pane_resume_ready(
                    hit, {}, subswitchd.default_state(), NOW, log, lambda: {},
                )
                self.assertEqual(expected, actual)
                self.assertEqual(expected, ready.called)

    def test_fresh_check_uses_configured_wall_signatures(self):
        capture = "ERROR: Custom quota wall\n›\n"
        hit = {"pane": "%offline", "fingerprintProvenance": "terminal-pane",
               "fingerprint": subswitchd.pane_message_offset(
                   capture, 0, signatures=("Custom quota wall",), pane="%offline")}
        log = type("Log", (), {"write": lambda *args: None})()
        config = {"watcher": {"limitSignatures": ["Custom quota wall"]}}
        with patch.object(subswitchd, "run_command", return_value=(0, capture, "")), \
             patch.object(subswitchd, "_codex_pane_resume_ready", return_value=True) as ready:
            self.assertTrue(subswitchd._fresh_codex_pane_resume_ready(
                hit, {}, subswitchd.default_state(), NOW, log, lambda: {}, config,
            ))
            ready.assert_called_once()

    def test_source_exit_next_tick_resumes_on_persisted_pressure_target(self):
        """Exercise the real scan, picker, pending branch, and final dispatch."""
        config = PolicyConfig(weekly_threshold=95.0, require_five_hour=False)

        def account(home, used):
            return AccountSnapshot(
                home, (Window("weekly", used, WindowKind.WEEKLY, NOW + 3600),),
                NOW, probe_allowed=True, probe_succeeded_at=NOW,
                probe_started_at=NOW,
            )

        with tempfile.TemporaryDirectory() as root:
            source = str(Path(root) / "source")
            peer = str(Path(root) / "peer")
            session_id = "123e4567-e89b-12d3-a456-426614174000"
            rollout = Path(source) / "sessions" / ("rollout-2026-09-25T00-00-00-" + session_id + ".jsonl")
            rollout.parent.mkdir(parents=True)
            rollout.write_text(json.dumps({"type": "session_meta", "payload": {"id": session_id}}) + "\n")
            snapshot = ProviderSnapshot("codex", source, (account(source, 10), account(peer, 99)))
            result = evaluate(snapshot, PolicyState(), config, NOW)
            capture = WALL + "\n›\n"
            hit = {"pane": "%offline", "session": "session", "sessionId": session_id,
                   "home": source, "agentPid": "10", "agentStartedAt": 1,
                   "transcriptPath": str(rollout), "screenCapture": capture,
                   "screenCaptureStyled": capture, "fingerprintProvenance": "terminal-pane",
                   "fingerprint": subswitchd.pane_message_offset(capture, 0, pane="%offline"),
                   "currentWallObserved": True}
            state = subswitchd.default_state()
            log = type("Log", (), {"write": lambda *args: None})()
            runtime_config = {"_resumeMode": "enforce", "watcher": {"autoResume": True}}
            target = subswitchd._watcher_codex_target(snapshot, result, config, NOW, None, [hit])
            self.assertEqual(peer, target)
            alive = {"10": {"argv": ["codex"], "executable": "/bin/codex",
                            "start_time": 1, "open_paths": [str(rollout)]}}

            def command(arguments, **_kwargs):
                if arguments == subswitchd.tmux_argv_scan_codex_panes():
                    return 0, "%offline\tbash\t10\t0\tsession\n", ""
                if arguments[:2] == ["tmux", "capture-pane"]:
                    return 0, capture, ""
                if arguments == subswitchd.tmux_argv_orphan_pane_identity("%offline"):
                    return 0, "%offline\t10", ""
                if arguments == subswitchd.tmux_argv_codex_resume_status("%offline"):
                    return 0, "%offline\t10\t1", ""
                if arguments[:2] == ["tmux", "show-options"]:
                    return 0, "off", ""
                return 0, "", ""

            with patch.object(subswitchd, "STATE_PATH", Path(root) / "state.json"), \
                 patch.object(subswitchd, "_acquire_persistence_lock", return_value=None), \
                 patch.object(subswitchd, "run_command", side_effect=command), \
                 patch.object(subswitchd.time, "sleep"):
                self.assertEqual([], subswitchd.resume_panes(
                    [hit], target, runtime_config, state, NOW, True, True, log,
                    inventory_source=lambda: alive,
                ))
                pending = state["panes"]["%offline"]["resumeObservation"]
                self.assertEqual("source-exit-pending", pending["status"])
                self.assertEqual([], subswitchd.resume_panes(
                    [hit], source, runtime_config, state, NOW + 1,
                    True, True, log, inventory_source=lambda: {},
                ))
                self.assertEqual("source-exit-pending", pending["status"])
                saved_state = subswitchd.merge_state(subswitchd.load_json(
                    Path(root) / "state.json", {},
                ))
                saved_hits = subswitchd.scan_codex_panes(
                    saved_state, NOW + 1, log, inventory_source=lambda: {},
                    config=runtime_config,
                )
                self.assertEqual(1, len(saved_hits))
                saved_target = subswitchd._watcher_codex_target(
                    snapshot, result, config, NOW + 1, None, saved_hits,
                )
                self.assertEqual(peer, saved_target)
                unpinned_state = subswitchd.merge_state(json.loads(json.dumps(saved_state)))
                unpinned_state["panes"]["%offline"]["resumeObservation"].pop("targetHome")
                unpinned_hits = subswitchd.scan_codex_panes(
                    unpinned_state, NOW + 1, log, inventory_source=lambda: {},
                    config=runtime_config,
                )
                self.assertIsNone(subswitchd._watcher_codex_target(
                    snapshot, result, config, NOW + 1, None, unpinned_hits,
                ))
                prepared_state = subswitchd.merge_state(json.loads(json.dumps(saved_state)))
                prepared_state["panes"]["%offline"]["resumeObservation"]["status"] = "prepared"
                prepared_hits = subswitchd.scan_codex_panes(
                    prepared_state, NOW + 1, log, inventory_source=lambda: {},
                    config=runtime_config,
                )
                self.assertEqual(peer, subswitchd._watcher_codex_target(
                    snapshot, result, config, NOW + 1, None, prepared_hits,
                ))
                self.assertEqual(["%offline->%offline@" + peer], subswitchd.resume_panes(
                    saved_hits, saved_target, runtime_config, saved_state, NOW + 1,
                    True, True, log, inventory_source=lambda: {},
                ))
                self.assertEqual("dispatched", saved_state["panes"]["%offline"]
                                 ["resumeObservation"]["status"])
                self.assertTrue((Path(peer) / "sessions" / rollout.name).is_file())

    def test_saved_exit_reselects_only_before_dispatch_with_source_proof(self):
        config = PolicyConfig(weekly_threshold=95.0, require_five_hour=False)

        def account(home, used, *, seen=NOW):
            return AccountSnapshot(
                home, (Window("weekly", used, WindowKind.WEEKLY, NOW + 3600),),
                seen, probe_allowed=True, probe_succeeded_at=seen,
                probe_started_at=seen,
            )

        with tempfile.TemporaryDirectory() as root:
            source, old, spare = (str(Path(root) / name) for name in ("source", "old", "spare"))
            session_id = "123e4567-e89b-12d3-a456-426614174001"
            rollout = Path(source) / "sessions" / ("rollout-2026-09-25T00-00-00-" + session_id + ".jsonl")
            rollout.parent.mkdir(parents=True)
            rollout.write_text(json.dumps({"type": "session_meta", "payload": {"id": session_id}}) + "\n")
            capture = WALL + "\n›\n"
            fingerprint = subswitchd.pane_message_offset(capture, 0, pane="%offline")
            hit = {"pane": "%offline", "session": "session", "sessionId": session_id,
                   "home": source, "agentPid": "10", "agentStartedAt": 1,
                   "transcriptPath": str(rollout), "fingerprint": fingerprint,
                   "screenCapture": capture, "screenCaptureStyled": capture,
                   "fingerprintProvenance": "terminal-pane", "currentWallObserved": True}
            first = ProviderSnapshot("codex", source, (
                account(source, 100), account(old, 99), account(spare, 98),
            ))
            second = ProviderSnapshot("codex", source, (
                account(source, 100), account(old, 100), account(spare, 98),
            ))
            first_target = subswitchd._watcher_codex_target(
                first, evaluate(first, PolicyState(), config, NOW), config, NOW,
                old, [hit], source_hit=hit,
            )
            self.assertEqual(old, first_target)
            messages = []
            log = type("Log", (), {"write": lambda _self, message, *_args: messages.append(message)})()
            state = subswitchd.default_state()
            runtime_config = {"_resumeMode": "enforce", "watcher": {"autoResume": True}}
            alive = {"10": {"argv": ["codex"], "executable": "/bin/codex",
                            "start_time": 1, "open_paths": [str(rollout)]}}

            def command(arguments, **_kwargs):
                if arguments == subswitchd.tmux_argv_scan_codex_panes():
                    return 0, "%offline\tbash\t10\t0\tsession\n", ""
                if arguments[:2] == ["tmux", "capture-pane"]:
                    return 0, capture, ""
                if arguments == subswitchd.tmux_argv_orphan_pane_identity("%offline"):
                    return 0, "%offline\t10", ""
                if arguments == subswitchd.tmux_argv_codex_resume_status("%offline"):
                    return 0, "%offline\t10\t1", ""
                if arguments[:2] == ["tmux", "show-options"]:
                    return 0, "off", ""
                return 0, "", ""

            with patch.object(subswitchd, "STATE_PATH", Path(root) / "state.json"), \
                 patch.object(subswitchd, "_acquire_persistence_lock", return_value=None), \
                 patch.object(subswitchd, "run_command", side_effect=command), \
                 patch.object(subswitchd.time, "sleep"):
                self.assertEqual([], subswitchd.resume_panes(
                    [hit], first_target, runtime_config, state, NOW,
                    True, True, log, inventory_source=lambda: alive,
                ))
                self.assertEqual("source-exit-pending", state["panes"]["%offline"]
                                 ["resumeObservation"]["status"])
                self.assertEqual(old, state["panes"]["%offline"]
                                 ["resumeObservation"]["targetHome"])
                for legacy in (False, True):
                    current = subswitchd.merge_state(subswitchd.load_json(Path(root) / "state.json", {}))
                    attempt = current["panes"]["%offline"]["resumeObservation"]
                    if legacy:
                        attempt.pop("targetHome")
                    hits = subswitchd.scan_codex_panes(
                        current, NOW + 1, log, inventory_source=lambda: {}, config=runtime_config,
                    )
                    available = second if not legacy else ProviderSnapshot("codex", source, (
                        account(source, 100), account(old, 100), account(spare, 94),
                    ))
                    picked = subswitchd._watcher_codex_target(
                        available, evaluate(available, PolicyState(), config, NOW + 1),
                        config, NOW + 1, None, hits, source_hit=hits[0],
                    )
                    self.assertEqual(spare, picked)
                    if legacy:
                        self.assertIsNone(subswitchd._watcher_codex_target(
                            second, evaluate(second, PolicyState(), config, NOW + 1),
                            config, NOW + 1, None, hits, source_hit=hits[0],
                        ))
                    original_copy = subswitchd._copy_codex_rollout_transcript

                    def copy_after_journal(*args, **kwargs):
                        if kwargs.get("materialize", True):
                            journal = subswitchd.load_json(Path(root) / "state.json", {})
                            self.assertEqual(spare, journal["panes"]["%offline"]
                                             ["resumeObservation"]["targetHome"])
                        return original_copy(*args, **kwargs)

                    with patch.object(subswitchd, "_copy_codex_rollout_transcript",
                                      side_effect=copy_after_journal):
                        self.assertEqual(["%offline->%offline@" + spare], subswitchd.resume_panes(
                            hits, picked, runtime_config, current, NOW + 1,
                            True, True, log, inventory_source=lambda: {},
                        ))
                    persisted = subswitchd.load_json(Path(root) / "state.json", {})
                    self.assertEqual(spare, persisted["panes"]["%offline"]
                                     ["resumeObservation"]["targetHome"])
                    self.assertEqual("dispatched", attempt["status"])
                    self.assertTrue((Path(spare) / "sessions" / rollout.name).is_file())
                    if not legacy:
                        # Reset the original saved attempt to exercise the legacy record.
                        subswitchd._persist_resume_attempt(state, "panes", "%offline",
                                                           session_id, fingerprint, NOW,
                                                           record_attempt=False)

                unknown = ProviderSnapshot("codex", source, (
                    account(source, 100), account(old, 100),
                    account(spare, 98, seen=NOW - 100000),
                ))
                current = subswitchd.merge_state(subswitchd.load_json(Path(root) / "state.json", {}))
                current["panes"]["%offline"] = state["panes"]["%offline"]
                hits = subswitchd.scan_codex_panes(current, NOW + 1, log,
                                                  inventory_source=lambda: {}, config=runtime_config)
                self.assertIsNone(subswitchd._watcher_codex_target(
                    unknown, evaluate(unknown, PolicyState(), config, NOW + 1),
                    config, NOW + 1, None, hits, source_hit=hits[0],
                ))
                self.assertEqual([], subswitchd.resume_panes(
                    hits, None, runtime_config, current, NOW + 1,
                    True, False, log, inventory_source=lambda: {},
                ))
                self.assertTrue(any("no healthy auto-resume target" in message
                                    for message in messages))
                self.assertEqual("source-exit-pending", current["panes"]["%offline"]
                                 ["resumeObservation"]["status"])

                forged = subswitchd.merge_state(json.loads(json.dumps(state)))
                forged["panes"]["%offline"]["resumeObservation"]["sourceHit"]["pane"] = "%other"
                forged_hits = subswitchd.scan_codex_panes(
                    forged, NOW + 1, log, inventory_source=lambda: {}, config=runtime_config,
                )
                self.assertIsNone(subswitchd._watcher_codex_target(
                    second, evaluate(second, PolicyState(), config, NOW + 1),
                    config, NOW + 1, None, forged_hits, source_hit=forged_hits[0],
                ))

                # A pre-dispatch prepared record may reselect; an older prepared
                # record with uncertain dispatch must keep its original target.
                for attempted, expected in ((False, spare), (None, None), (True, None)):
                    prepared = subswitchd.merge_state(json.loads(json.dumps(state)))
                    pending = prepared["panes"]["%offline"]["resumeObservation"]
                    pending["status"] = "prepared"
                    if attempted is None:
                        pending.pop("targetDispatchAttempted", None)
                    else:
                        pending["targetDispatchAttempted"] = attempted
                    prepared_hits = subswitchd.scan_codex_panes(
                        prepared, NOW + 1, log, inventory_source=lambda: {},
                        config=runtime_config,
                    )
                    self.assertEqual(expected, subswitchd._watcher_codex_target(
                        second, evaluate(second, PolicyState(), config, NOW + 1),
                        config, NOW + 1, None, prepared_hits,
                        source_hit=prepared_hits[0],
                    ))
                    if attempted is False:
                        self.assertEqual(["%offline->%offline@" + spare], subswitchd.resume_panes(
                            prepared_hits, expected, runtime_config, prepared, NOW + 1,
                            True, True, log, inventory_source=lambda: {},
                        ))
                        self.assertEqual("dispatched", pending["status"])


if __name__ == "__main__":
    unittest.main()
