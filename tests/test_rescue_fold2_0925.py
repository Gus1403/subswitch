"""Review fold for rescue increment 2; fixtures never read live /proc or tmux."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.test_subswitchd_unit import SubswitchdTestCase


UUID = "123e4567-e89b-42d3-a456-426614174000"
CONTROL = "\n\r\t\x1b\x00\x7f\x85  "


def _row(kind, content, **extra):
    row = {"type": kind, "sessionId": UUID, "message": {"content": content}}
    row.update(extra)
    return json.dumps(row) + "\n"


def _use(tool_id, name, params):
    return {"type": "tool_use", "id": tool_id, "name": name, "input": params}


def _result(tool_id, text):
    return {"type": "tool_result", "tool_use_id": tool_id, "content": text}


def _notification(task_id, tool_id, status):
    return ("<task-notification>\n<task-id>%s</task-id>\n<tool-use-id>%s</tool-use-id>\n"
            "<status>%s</status>\n<summary>done</summary>\n</task-notification>"
            % (task_id, tool_id, status))


class FakeProc:
    """A procfs root whose /proc/<pid>/stat rows are fixtures."""

    def __init__(self, root):
        self.root = Path(root) / "proc"
        self.root.mkdir()

    def add(self, pid, start, state="S"):
        fields = [state] + ["0"] * 18 + [str(start)] + ["0"] * 5
        directory = self.root / str(pid)
        directory.mkdir()
        (directory / "stat").write_text("%s (claude) %s\n" % (pid, " ".join(fields)))


class HandoffInjectionTests(SubswitchdTestCase):
    """[BLOCK] daemon/subswitchd.py:24743 - one inert handoff line."""

    def test_session_ended_stopped_task_stays_in_rearm_manifest(self):
        # Real 2026-09-25 canary transcript: the background loop was stopped by
        # the session exit, then the session walled. D1 requires re-arming it.
        fixture = Path(__file__).resolve().parent / "fixtures" / "claude-rearm-session-ended-0925.jsonl"
        # A process table where the loop is gone (never the live /proc).
        with patch.object(self.d, "CLAUDE_PROC_ROOT", FakeProc(self.tempdir.name).root):
            manifest = self.d._claude_rearm_manifest(
                fixture, "123e4567-7548-4b96-8b4e-b232fc4e2543")
        self.assertEqual(1, len(manifest), manifest)
        self.assertIn("/tmp/sample-parser/test-results.log", json.dumps(manifest))

    def test_control_characters_in_any_field_never_reach_send_keys(self):
        d = self.d
        command = "cat <<'EOF'\nline" + CONTROL + "\nEOF"
        manifest = [{"id": "toolu_x", "name": "Bash" + CONTROL,
                     "parameters": {"command": command, "description": "a\rb"},
                     "command": command}]
        handoff = d._claude_rearm_handoff(manifest)
        for character in CONTROL:
            self.assertNotIn(character, handoff, repr(character))
        self.assertIn("\\n", handoff)
        self.assertIn(json.dumps("cat <<'EOF'", ensure_ascii=False)[:-1], handoff)
        argv = d.tmux_argv_nudge_text("%1", handoff)
        self.assertEqual(handoff, argv[-1])
        raw = d.tmux_argv_nudge_text("%1", "partial\nsubmit\x1b[2J")[-1]
        for character in CONTROL:
            self.assertNotIn(character, raw, repr(character))


class RearmManifestLifecycleTests(SubswitchdTestCase):
    """[BLOCK] daemon/subswitchd.py:24713 - only still-running work is listed."""

    def write(self, root, rows):
        path = Path(root) / (UUID + ".jsonl")
        path.write_text("".join(rows))
        return path

    def test_cancel_and_completion_are_matched_by_returned_ids(self):
        d = self.d
        rows = [
            _row("assistant", [
                _use("toolu_bash", "Bash", {"command": "deploy --prod", "run_in_background": True}),
                _use("toolu_mon", "Monitor", {"command": "tail -f a.log", "persistent": True}),
                _use("toolu_cron", "CronCreate", {"cron": "*/5 * * * *", "recurring": True,
                                                  "prompt": "check queue"}),
                _use("toolu_agent", "Agent", {"prompt": "inspect", "run_in_background": True}),
                _use("toolu_bash2", "Bash", {"command": "sleep 99", "run_in_background": True}),
                _use("toolu_once", "CronCreate", {"cron": "1 2 3 4 *", "recurring": False,
                                                  "prompt": "one shot read"}),
                _use("toolu_keep", "Bash", {"command": "watch health", "run_in_background": True}),
                _use("toolu_keepmon", "Monitor", {"command": "tail -f b.log", "persistent": True}),
            ]),
            _row("user", [_result("toolu_bash", "Command running in background with ID: b45n6rcsv. "
                                  "You will be notified when it completes.")],
                 toolUseResult={"backgroundTaskId": "b45n6rcsv"}),
            _row("user", [_result("toolu_mon", "Monitor started (task b0kw8cz5k, persistent - "
                                  "runs until TaskStop or session end).")],
                 toolUseResult={"taskId": "b0kw8cz5k", "timeoutMs": 0, "persistent": True}),
            _row("user", [_result("toolu_cron", "Scheduled recurring task da5d5f94 (*/5 * * * *).")],
                 toolUseResult={"id": "da5d5f94", "recurring": True}),
            _row("user", [_result("toolu_agent", "Async agent launched successfully.\n"
                                  "agentId: adf7fedc83be809c5 (internal ID)")],
                 toolUseResult={"status": "async_launched", "agentId": "adf7fedc83be809c5"}),
            _row("user", [_result("toolu_bash2", "Command running in background with ID: bq9phs2nc.")],
                 toolUseResult={"backgroundTaskId": "bq9phs2nc"}),
            _row("user", [_result("toolu_once", "Scheduled one-shot task 7d4d3087 (1 2 3 4 *).")],
                 toolUseResult={"id": "7d4d3087", "recurring": False}),
            _row("user", [_result("toolu_keep", "Command running in background with ID: bkeep0001.")],
                 toolUseResult={"backgroundTaskId": "bkeep0001"}),
            _row("user", [_result("toolu_keepmon", "Monitor started (task bkeep0002, persistent).")],
                 toolUseResult={"taskId": "bkeep0002", "timeoutMs": 0, "persistent": True}),
            # Cancel tools carry the id the start result returned, never the
            # tool_use id.
            _row("assistant", [_use("toolu_s1", "TaskStop", {"task_id": "b45n6rcsv"}),
                               _use("toolu_s2", "TaskStop", {"task_id": "b0kw8cz5k"}),
                               _use("toolu_s3", "CronDelete", {"id": "da5d5f94"})]),
            # Completion arrives later as a notification, not in the result.
            _row("user", _notification("adf7fedc83be809c5", "toolu_agent", "completed")),
            _row("user", [{"type": "text", "text": _notification("bq9phs2nc", "", "killed")}]),
            # A one-shot schedule fired (its prompt was injected) and auto-deleted.
            _row("user", "one shot read", isMeta=True),
            # A Monitor event is progress, not a terminal status.
            _row("user", "<task-notification>\n<task-id>bkeep0002</task-id>\n"
                 "<summary>Monitor event</summary>\n<event>line</event>\n</task-notification>"),
        ]
        with tempfile.TemporaryDirectory() as root:
            manifest = d._claude_rearm_manifest(self.write(root, rows), UUID)
        self.assertEqual(["toolu_keep", "toolu_keepmon"], [item["id"] for item in manifest])

    def test_failed_launch_and_expired_bounded_monitor_are_dropped(self):
        d = self.d
        rows = [
            _row("assistant", [
                _use("toolu_err", "Bash", {"command": "bad", "run_in_background": True}),
                _use("toolu_short", "Monitor", {"command": "tail -f c.log"}),
                _use("toolu_long", "Monitor", {"command": "tail -f d.log"}),
            ]),
            _row("user", [dict(_result("toolu_err", "spawn failed"), is_error=True)]),
            _row("user", [_result("toolu_short", "Monitor started (task bshort001, timeout 60000ms).")],
                 toolUseResult={"taskId": "bshort001", "timeoutMs": 60000, "persistent": False},
                 timestamp="2026-09-25T10:00:00.000Z"),
            _row("user", [_result("toolu_long", "Monitor started (task blong0001, timeout 3600000ms).")],
                 toolUseResult={"taskId": "blong0001", "timeoutMs": 3600000, "persistent": False},
                 timestamp="2026-09-25T10:00:00.000Z"),
        ]
        now = 1790330400.0 + 600.0  # 2026-09-25T10:10:00Z
        with tempfile.TemporaryDirectory() as root, \
             patch.object(d.time, "time", return_value=now):
            manifest = d._claude_rearm_manifest(self.write(root, rows), UUID)
        self.assertEqual(["toolu_long"], [item["id"] for item in manifest])


class SourceExitProofTests(SubswitchdTestCase):
    """[BLOCK] daemon/subswitchd.py:24498 - unknown process evidence is not exit."""

    def setUp(self):
        super().setUp()
        self.fake = FakeProc(self.tempdir.name)
        patcher = patch.object(self.d, "CLAUDE_PROC_ROOT", self.fake.root)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_empty_inventory_needs_direct_procfs_proof(self):
        d = self.d
        hit = {"agentPid": "4242", "agentStartedAt": 900.0}
        self.fake.add(4242, 900)
        self.assertFalse(d._claude_source_process_exited(hit, {}))
        self.assertFalse(d._claude_source_process_exited(hit, {"1": {"start_time": 1.0}}))
        self.assertTrue(d._claude_source_process_exited(dict(hit, agentPid="4343"), {}))
        self.fake.add(4444, 901)
        self.assertTrue(d._claude_source_process_exited(dict(hit, agentPid="4444"), {}))
        self.fake.add(4545, 900, state="Z")
        self.assertTrue(d._claude_source_process_exited(dict(hit, agentPid="4545"), {}))
        with patch.object(d, "CLAUDE_PROC_ROOT", Path(self.tempdir.name) / "missing"):
            self.assertFalse(d._claude_source_process_exited(dict(hit, agentPid="4343"), {}))

    def test_live_source_history_is_never_copied_on_failed_inventory(self):
        d = self.d
        with tempfile.TemporaryDirectory() as root:
            source, target = Path(root) / "source", Path(root) / "target"
            path = source / "projects" / "-work" / (UUID + ".jsonl")
            path.parent.mkdir(parents=True)
            path.write_text("{}\n")
            (target / "projects").mkdir(parents=True)
            self.fake.add(4242, 900)
            hit = {"home": str(source), "sessionId": UUID, "jsonlPath": str(path),
                   "agentPid": "4242", "agentStartedAt": 900.0, "resumeInventory": {}}
            self.assertFalse(d._transfer_claude_history_post_exit(hit, str(target), {}))
            self.assertFalse(d._claude_resume_history_ready(hit, str(target), d.default_state()))
            self.assertFalse((target / "projects" / "-work").exists())

    def test_codex_finish_does_not_read_empty_inventory_as_exit(self):
        d = self.d
        self.fake.add(4242, 1)
        state = d.default_state()
        state["panes"]["%direct"] = {"resumeObservation": {
            "status": "source-exit-pending", "sessionId": UUID, "targetHome": "/target",
            "sourceAgentPid": "4242", "sourceAgentStartedAt": 1, "sourceKind": "direct"}}
        hit = {"pane": "%direct", "sessionId": UUID, "fingerprint": "wall"}
        with patch.object(d, "run_command", return_value=(1, "", "unexpected")):
            self.assertFalse(d._finish_codex_resume(
                hit, "/target", {}, state, 1000.0, self.log, None, lambda: {}))
        self.assertEqual("source exit not yet confirmed",
                         state["panes"]["%direct"]["resumeObservation"]["reason"])


class AdvisoryFoldTests(SubswitchdTestCase):
    def test_configless_coordinator_lines_use_the_configured_feed(self):
        d = self.d
        feed = Path(self.tempdir.name) / "configured-coord.log"
        environment = {key: value for key, value in os.environ.items()
                       if key != "SUBSWITCH_COORD_LOG"}
        state = d.default_state()
        pane = state["claudePanes"].setdefault("%8", {})
        for now in (100.0, 400.0, 700.0):
            d._record_resume_attempt(pane, UUID, "wall", now)
        with patch.dict(os.environ, environment, clear=True), \
             patch.object(d, "open_incident"):
            d._remember_coord_config({"watcher": {"coordLog": str(feed)}})
            d._resume_failed("claude", {"pane": "%8", "fingerprint": "wall"}, UUID,
                             "last deferral", state, 700.0, self.log, False)
        self.assertIn("resume retries exhausted pane=%8", feed.read_text())

    def test_direct_respawn_refusal_is_terminal_with_incident(self):
        d = self.d
        fake = FakeProc(self.tempdir.name)
        with tempfile.TemporaryDirectory() as root:
            source, target = Path(root) / "source", Path(root) / "target"
            session = "123e4567-34fd-4a65-80a6-e70094f90490"
            transcript = source / "sessions" / ("rollout-2026-09-25-" + session + ".jsonl")
            transcript.parent.mkdir(parents=True)
            transcript.write_text(json.dumps({"type": "session_meta", "payload": {"id": session}}) + "\n")
            hit = {"pane": "%direct", "sessionId": session, "home": str(source),
                   "agentPid": "42", "agentStartedAt": 1, "transcriptPath": str(transcript),
                   "fingerprint": "wall", "launchArgs": []}
            state = d.default_state()
            state["panes"]["%direct"] = {"resumeAttemptFingerprint": "wall", "resumeObservation": {
                "status": "source-exit-pending", "sessionId": session, "targetHome": str(target),
                "sourceAgentPid": "42", "sourceAgentStartedAt": 1,
                "sourceHit": hit, "sourceKind": "direct", "sourceRemainOnExit": "off"}}
            calls = []

            def command(argv, **_kwargs):
                calls.append(argv)
                if argv == d.tmux_argv_codex_resume_status("%direct"):
                    return 0, "%direct\t42\t1", ""
                if argv[:2] == ["tmux", "respawn-pane"]:
                    return 1, "", "can't find pane: %direct"
                return 0, "", ""

            with patch.object(d, "STATE_PATH", Path(root) / "state.json"), \
                 patch.object(d, "CLAUDE_PROC_ROOT", fake.root), \
                 patch.object(d, "_acquire_persistence_lock", return_value=None), \
                 patch.object(d, "run_command", side_effect=command):
                self.assertFalse(d._finish_codex_resume(
                    hit, str(target), {}, state, 1000.0, self.log, None, lambda: {}))
            attempt = state["panes"]["%direct"]["resumeObservation"]
            self.assertEqual("failed", attempt["status"])
            self.assertTrue(any(item.get("kind") == "resume-failed"
                                for item in state["incidents"].values()))
            self.assertIn(["tmux", "set-option", "-p", "-t", "%direct", "remain-on-exit", "off"],
                          calls)
        self.assertFalse(d._codex_definitive_tmux_respawn_error(127, "timed out"))

    def test_unmanaged_report_keys_are_pruned_only_with_real_inventory(self):
        d = self.d
        state = d.default_state()
        managed = Path(self.tempdir.name) / "managed"
        managed.mkdir()
        config = {"claude": {"homes": [str(managed)]}}
        state["coordUnmanagedReported"] = {"gone|/old": 1.0, "fresh|/old": 999000.0}
        d._audit_unmanaged_claude_sessions(config, state, {}, 1000000.0, self.log)
        self.assertEqual({"gone|/old", "fresh|/old"}, set(state["coordUnmanagedReported"]))
        d._audit_unmanaged_claude_sessions(
            config, state, {"9": {"argv": ["bash"]}}, 1000000.0, self.log)
        self.assertEqual({"fresh|/old"}, set(state["coordUnmanagedReported"]))

    def test_changing_fingerprints_share_one_daily_session_cap(self):
        d = self.d
        pane = {}
        now = 1000.0
        self.assertEqual(6, getattr(d, "RESUME_ATTEMPTS_PER_SESSION_24H", 6))
        for index in range(6):  # Two full per-wall budgets.
            allowed, reason = d._resume_attempt_allowed(pane, UUID, "wall-%d" % index, now)
            self.assertTrue(allowed, reason)
            d._record_resume_attempt(pane, UUID, "wall-%d" % index, now)
            now += 301.0
        allowed, reason = d._resume_attempt_allowed(pane, UUID, "wall-next", now)
        self.assertFalse(allowed)
        self.assertEqual("session-attempt-cap-24h", reason)
        self.assertTrue(d._resume_attempt_allowed(pane, UUID, "wall-next", 1000.0 + 86401.0)[0])

    def test_truncated_values_are_marked_and_point_at_the_original_call(self):
        d = self.d
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / (UUID + ".jsonl")
            command = "echo " + "x" * 500
            path.write_text(_row("assistant", [_use("toolu_long", "Bash", {
                "command": command, "run_in_background": True})]))
            handoff = d._claude_rearm_handoff(d._claude_rearm_manifest(path, UUID))
        self.assertIn("tool_use original toolu_long", handoff)
        self.assertIn("recortado de 505 caracteres", handoff)

    def test_grace_admitted_pane_passes_cutover_reverification(self):
        d = self.d
        reservation = {"originalPaneId": "%1", "originalPanePid": "11",
                       "originalAgentPid": "22", "originalAgentStartedAt": 50.0,
                       "replacementGraceWallAt": 1000.0, "replacementGraceSeconds": 600}
        inventory = {"22": {"start_time": 50.0}}
        background = d.ClaudeResumeReadiness(
            prompt_present=True, bare_prompt=True, spinner_absent=True,
            background_pending=True, expected_wall_current=True, pane_pid_pinned=True,
            agent_pid_pinned=True, agent_start_pinned=True, no_direct_children=False,
            target_home_exact=True, uuid_holder_in_pane_tree=True, pane_alive=True)
        with patch.object(d, "run_command", side_effect=[
                (0, "$1\t@1\t%1\t11\t0\n", ""), (0, "❯\n", "")]), \
             patch.object(d, "_pane_claude_info", return_value={"claudePid": "22"}), \
             patch.object(d, "_live_claude_processes_with_uuid", return_value=["22"]), \
             patch.object(d, "_pane_process_tree", return_value=["11", "22"]), \
             patch.object(d, "_claude_resume_readiness", return_value=background), \
             patch.object(d.time, "time", return_value=2000.0):
            status, reason = d._reverify_original_claude_pane(
                reservation, {"home": "/source", "wallStatus": "wall"}, UUID,
                lambda: inventory, self.log)
        self.assertEqual("alive", status, reason)

    def test_rearm_reconcile_reads_only_new_rows_and_stops_when_complete(self):
        d = self.d
        with tempfile.TemporaryDirectory() as root:
            home = Path(root) / "home"
            path = home / "projects" / "-work" / (UUID + ".jsonl")
            path.parent.mkdir(parents=True)
            path.write_text("")
            manifest = [{"id": "a", "name": "Monitor", "command": "tail -f a.log",
                         "parameters": {"command": "tail -f a.log"}},
                        {"id": "b", "name": "Monitor", "command": "tail -f b.log",
                         "parameters": {"command": "tail -f b.log"}}]
            record = {"targetHome": str(home), "sessionId": UUID, "rearmManifest": manifest,
                      "rearmStartedAt": 100.0, "rearmOffset": 0, "progressObservation": {
                          "status": "confirmed", "transcriptPath": str(path), "offset": 0}}
            state = d.default_state()
            with path.open("a") as stream:
                stream.write(_row("assistant", [_use("n1", "Monitor", {"command": "tail -f a.log"})]))
            self.assertTrue(d._reconcile_claude_rearm(record, state, 101.0, self.log))
            self.assertEqual(path.stat().st_size, record["rearmScanOffset"])
            with path.open("a") as stream:
                stream.write(_row("assistant", [_use("n2", "Monitor", {"command": "tail -f b.log"})]))
            self.assertTrue(d._reconcile_claude_rearm(record, state, 102.0, self.log))
            self.assertEqual(2, state["operationalCounters"]["replacement_rearm_observed"])
            with patch.object(d, "_claude_exact_transcript") as lookup:
                self.assertFalse(d._reconcile_claude_rearm(record, state, 900.0, self.log))
            lookup.assert_not_called()


class ShadowSelectionReadOnlyTests(SubswitchdTestCase):
    def test_shadow_target_selection_never_materializes_history(self):
        d = self.d
        calls = []
        real = d._claude_resume_history_ready

        def spy(*args, **kwargs):
            calls.append(kwargs.get("materialize", True))
            return real(*args, **dict(kwargs, materialize=False))

        root = Path(self.tempdir.name)
        first, second = root / "one", root / "two"
        for home in (first, second):
            (home / "projects").mkdir(parents=True)
            (home / ".claude.json").write_text('{"hasCompletedOnboarding":true}')
        source = first / "projects" / "-work" / (UUID + ".jsonl")
        source.parent.mkdir()
        source.write_text('{"type":"summary"}\n')
        hit = {"pane": "%9", "pids": ["77"], "claudePid": "77", "pid": "77",
               "agentStartedAt": 900.0, "home": str(first), "accountId": "1",
               "session": "forge", "window": "shell-1", "windowId": "@old",
               "cwd": "/work", "fingerprint": "wall", "sessionId": UUID,
               "screenCapture": "❯\n"}
        result = d.PolicyResult((), d.PolicyState(), (
            d.AccountEvaluation("1", True, float("inf"), 100.0, True,
                                five_hour_percent=100.0, universal_blocked=True),
            d.AccountEvaluation("2", True, 0.1, 10.0, False, five_hour_percent=10.0)))
        config = {"homes": [str(first), str(second)],
                  "watcher": {"autoResume": True, "resumeMode": "shadow"}}
        with patch.object(d, "run_command", return_value=(0, "", "")), \
             patch.object(d, "CLAUDE_PROC_ROOT", FakeProc(root).root), \
             patch.object(d, "_authorize_claude_resume_observation", return_value=True), \
             patch.object(d, "claude_resume_uuid", return_value=("argv", UUID)), \
             patch.object(d, "_claude_resume_history_ready", side_effect=spy):
            d.resume_claude_panes([hit], result, config, d.default_state(), 1000.0, True,
                                  self.log, landed_account="2", inventory_source=lambda: {})
        self.assertTrue(calls)
        self.assertEqual([False] * len(calls), calls)


if __name__ == "__main__":
    unittest.main()
