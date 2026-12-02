"""Review fold of bbded79: re-arm supersession, liveness, anchor, per-command
completion and the credentialed-home check. Fixtures never read live /proc."""

import json
import tempfile
from pathlib import Path
from unittest.mock import patch

from tests.test_subswitchd_unit import SubswitchdTestCase


UUID = "123e4567-e89b-42d3-a456-426614174000"
CANARY_UUID = "123e4567-7548-4b96-8b4e-b232fc4e2543"
CANARY = Path(__file__).resolve().parent / "fixtures" / "claude-rearm-session-ended-0925.jsonl"
CANARY_COMMAND = ("while true; do python -m unittest tests.test_policy >> "
                  "/tmp/sample-parser/test-results.log; sleep 20; done")
SESSION_ENDED = "Background shell command didn't finish before the previous session ended"


def _row(kind, content, **extra):
    row = {"type": kind, "sessionId": UUID, "message": {"content": content}}
    row.update(extra)
    return json.dumps(row) + "\n"


def _launch(tool_id, command, description="run it"):
    return _row("assistant", [{"type": "tool_use", "id": tool_id, "name": "Bash", "input": {
        "command": command, "description": description, "run_in_background": True}}])


def _started(tool_id, task_id):
    return _row("user", [{"type": "tool_result", "tool_use_id": tool_id,
                          "content": "Command running in background with ID: %s." % task_id}],
                toolUseResult={"backgroundTaskId": task_id})


def _stopped(task_id, tool_id, summary=SESSION_ENDED):
    return _row("user", "<task-notification>\n<task-id>%s</task-id>\n<tool-use-id>%s"
                "</tool-use-id>\n<status>stopped</status>\n<summary>%s</summary>\n"
                "</task-notification>" % (task_id, tool_id, summary))


def _claude_shell(command):
    """argv of a Bash tool command as Claude Code runs it (observed on Forge)."""

    quoted = "'" + command.replace("'", "'\"'\"'") + "'"
    return ["/bin/bash", "-c",
            "source /home/u/.claude/shell-snapshots/snapshot-bash-1-x.sh 2>/dev/null || "
            "true && eval " + quoted + " < /dev/null && pwd -P >| /tmp/claude-ab12-cwd"]


class ProcTable:
    def __init__(self, root):
        self.root = Path(root) / "proc"
        self.root.mkdir()

    def add(self, pid, argv):
        directory = self.root / str(pid)
        directory.mkdir()
        (directory / "cmdline").write_bytes(
            b"\0".join(part.encode("utf-8") for part in argv) + b"\0")


class RearmFold3Tests(SubswitchdTestCase):
    def setUp(self):
        super().setUp()
        self.proc = ProcTable(self.tempdir.name)
        self.proc.add(1, ["/sbin/init"])
        patcher = patch.object(self.d, "CLAUDE_PROC_ROOT", self.proc.root)
        patcher.start()
        self.addCleanup(patcher.stop)

    def manifest(self, rows):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / (UUID + ".jsonl")
            path.write_text("".join(rows))
            return self.d._claude_rearm_manifest(path, UUID)

    # P1-b: a relaunch of the same work supersedes the earlier entry.
    def test_relaunch_of_same_command_supersedes_earlier_entry(self):
        rows = [_launch("toolu_old", "watch health", "first"), _started("toolu_old", "bold0001"),
                _stopped("bold0001", "toolu_old"),
                # The replacement re-arms it with another description.
                _launch("toolu_new", "watch health", "re-armed"),
                _started("toolu_new", "bnew0001")]
        manifest = self.manifest(rows)
        self.assertEqual(["toolu_new"], [item["id"] for item in manifest])
        # Next wall of the replacement: its own launch stops with the session;
        # still one entry, never a growing list.
        manifest = self.manifest(rows + [_stopped("bnew0001", "toolu_new")])
        self.assertEqual(["toolu_new"], [item["id"] for item in manifest])
        # Different work is not superseded.
        manifest = self.manifest(rows + [_launch("toolu_other", "watch health --v"),
                                         _started("toolu_other", "both0001")])
        self.assertEqual(["toolu_new", "toolu_other"], [item["id"] for item in manifest])

    def test_failed_or_unconfirmed_relaunch_keeps_the_owed_entry(self):
        base = [_launch("toolu_old", "watch health", "first"), _started("toolu_old", "bold0001"),
                _stopped("bold0001", "toolu_old")]
        failed = _row("user", [{"type": "tool_result", "tool_use_id": "toolu_new",
                                "content": "spawn failed", "is_error": True}])
        manifest = self.manifest(base + [_launch("toolu_new", "watch health", "re-armed"), failed])
        self.assertEqual(["toolu_old"], [item["id"] for item in manifest])
        # A relaunch still waiting for its result does not retire the owed work either.
        manifest = self.manifest(base + [_launch("toolu_new", "watch health", "re-armed")])
        self.assertEqual(["toolu_old"], [item["id"] for item in manifest])

    # P1-a: session-ended "stopped" does not prove the process stopped.
    # The surviving process may belong to another session: keep the work, verify first.
    def test_session_ended_task_whose_process_survives_is_verified_not_dropped(self):
        d = self.d
        self.proc.add(4242, _claude_shell(CANARY_COMMAND))
        manifest = d._claude_rearm_manifest(CANARY, CANARY_UUID)
        self.assertEqual(1, len(manifest), manifest)
        self.assertIs(True, manifest[0].get("verifyBeforeRelaunch"))
        self.assertIn("relánzalo solo si ya no corre", d._claude_rearm_handoff(manifest))

    def test_session_ended_task_with_unreadable_proc_is_verified_before_relaunch(self):
        d = self.d
        with patch.object(d, "CLAUDE_PROC_ROOT", Path(self.tempdir.name) / "no-proc"):
            manifest = d._claude_rearm_manifest(CANARY, CANARY_UUID)
        self.assertEqual(1, len(manifest), manifest)
        self.assertIs(True, manifest[0].get("verifyBeforeRelaunch"))
        handoff = d._claude_rearm_handoff(manifest)
        self.assertIn("ps/pgrep", handoff)
        self.assertIn("relánzalo solo si ya no corre", handoff)
        # Proven gone: kept, and no verification clause.
        manifest = d._claude_rearm_manifest(CANARY, CANARY_UUID)
        self.assertEqual(1, len(manifest), manifest)
        self.assertNotIn("verifyBeforeRelaunch", manifest[0])
        self.assertNotIn("ps/pgrep", d._claude_rearm_handoff(manifest))

    def test_command_process_live_matches_exact_command_only(self):
        d = self.d
        quoted = "grep -q 'EXIT:' /tmp/x.log || sleep 30"
        self.proc.add(10, _claude_shell(quoted))
        self.proc.add(11, ["sh", "-c", "tail -f a.log"])
        self.proc.add(12, _claude_shell("sleep 99"))
        self.assertIs(True, d._claude_command_process_live(quoted))
        self.assertIs(True, d._claude_command_process_live("tail -f a.log"))
        self.assertIs(True, d._claude_command_process_live("sleep 99"))
        # A prefix of a running command is not that command.
        self.assertIs(False, d._claude_command_process_live("sleep 9"))
        self.assertIs(False, d._claude_command_process_live("tail -f"))
        self.assertIsNone(d._claude_command_process_live(
            "sleep 99", Path(self.tempdir.name) / "no-proc"))

    # P2: only the exact session-ended phrase keeps a stopped task.
    def test_only_exact_session_ended_summary_keeps_a_stopped_task(self):
        def kept(summary):
            rows = [_launch("toolu_a", "watch health"), _started("toolu_a", "ba000001"),
                    _stopped("ba000001", "toolu_a", summary)]
            return [item["id"] for item in self.manifest(rows)]

        self.assertEqual([], kept("Task didn't finish: stopped by user"))
        self.assertEqual([], kept("The previous session ended; task stopped"))
        self.assertEqual([], kept("stopped"))
        self.assertEqual(["toolu_a"], kept(SESSION_ENDED))
        self.assertEqual(["toolu_a"], kept(SESSION_ENDED.replace("'", "’")))

    # 4: completion is judged per distinct command.
    def test_one_relaunch_completes_repeated_manifest_entries(self):
        d = self.d
        with tempfile.TemporaryDirectory() as root:
            home = Path(root) / "home"
            path = home / "projects" / "-work" / (UUID + ".jsonl")
            path.parent.mkdir(parents=True)
            path.write_text("")
            entry = {"name": "Bash", "command": "watch health",
                     "parameters": {"command": "watch health", "run_in_background": "True"}}
            # A manifest stored before supersession repeats the same command.
            manifest = [dict(entry, id="toolu_old"), dict(entry, id="toolu_new")]
            with path.open("a") as stream:
                stream.write(_launch("toolu_again", "watch health"))
            found, _end = d._claude_rearm_scan(path, UUID, manifest, 0)
            self.assertEqual({0, 1}, found)
            record = {"targetHome": str(home), "sessionId": UUID, "rearmManifest": manifest,
                      "rearmStartedAt": 100.0, "rearmOffset": 0, "progressObservation": {
                          "status": "confirmed", "transcriptPath": str(path), "offset": 0}}
            state = d.default_state()
            d._reconcile_claude_rearm(record, state, 800.0, self.log)
            self.assertEqual(2, record["rearmObservedCount"])
            self.assertFalse(record.get("rearmWarned"))

    # P3: a non-empty credential file without tokens is not a usable home.
    def test_unmanaged_suggestion_skips_home_with_empty_tokens(self):
        d = self.d
        root = Path(self.tempdir.name)
        parked, live, unmanaged = root / "parked", root / "live", root / "unmanaged"
        for home in (parked, live, unmanaged):
            home.mkdir()
            (home / ".claude.json").write_text(json.dumps({
                "oauthAccount": {"emailAddress": "person@example.test"}}))
        (parked / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {}}))
        (live / ".credentials.json").write_text(json.dumps(
            {"claudeAiOauth": {"accessToken": "fixture-access"}}))
        inventory = {"22": {"argv": ["claude", "--resume", UUID],
                            "executable": "/usr/bin/claude",
                            "environment": ["CLAUDE_CONFIG_DIR=" + str(unmanaged)]}}
        config = {"claude": {"homes": [str(parked), str(live)]}}
        with patch.object(d, "_write_coord_line", return_value=True) as writer:
            d._audit_unmanaged_claude_sessions(config, d.default_state(), inventory,
                                               1000.0, self.log)
        writer.assert_called_once()
        self.assertIn("managed=" + str(live), writer.call_args.args[1])
        self.assertNotIn(str(parked), writer.call_args.args[1])

    # Dry run 2026-09-25 on real transcripts: completions absorbed mid-turn are
    # written as attachment/queue-operation rows, not user rows (529 stale tasks).
    def test_completion_recorded_as_queued_attachment_or_queue_operation_retires_task(self):
        notice = ("<task-notification>\n<task-id>%s</task-id>\n<tool-use-id>%s</tool-use-id>\n"
                  "<output-file>/tmp/x.output</output-file>\n<status>completed</status>\n"
                  "<summary>Background command \"wait\" completed (exit code 0)</summary>\n"
                  "</task-notification>")
        attachment = json.dumps({"type": "attachment", "sessionId": UUID, "attachment": {
            "type": "queued_command", "prompt": notice % ("bone0001", "toolu_one"),
            "commandMode": "task-notification"}}) + "\n"
        queued = json.dumps({"type": "queue-operation", "operation": "remove", "sessionId": UUID,
                             "content": notice % ("btwo0002", "toolu_two"),
                             "reason": "absorbed_mid_turn"}) + "\n"
        manifest = self.manifest([
            _launch("toolu_one", "until grep -q A a.log; do sleep 30; done"),
            _started("toolu_one", "bone0001"), attachment,
            _launch("toolu_two", "until grep -q B b.log; do sleep 30; done"),
            _started("toolu_two", "btwo0002"), queued,
            _launch("toolu_three", "watch health"), _started("toolu_three", "bthr0003")])
        self.assertEqual(["toolu_three"], [item["id"] for item in manifest])

    def test_handoff_is_bounded_and_counts_what_it_omits(self):
        d = self.d
        manifest = [{"id": "toolu_%03d" % index, "name": "Bash",
                     "parameters": {"command": "job %03d " % index + "x" * 380}}
                    for index in range(40)]
        handoff = d._claude_rearm_handoff(manifest)
        self.assertLess(len(handoff), d.CLAUDE_REARM_HANDOFF_MAX_CHARS + 1500)
        self.assertIn("toolu_039", handoff)  # newest kept
        self.assertNotIn("toolu_000", handoff)
        shown = sum(1 for index in range(40) if "toolu_%03d" % index in handoff)
        self.assertLessEqual(shown, d.CLAUDE_REARM_HANDOFF_MAX_TASKS)
        self.assertIn("Además hubo %d tareas" % (40 - shown), handoff)
        self.assertNotIn("\n", handoff)

    # Review round 4 P1: a relaunch retires the owed entry only with a task id.
    def test_relaunch_without_start_proof_keeps_the_owed_entry(self):
        base = [_launch("toolu_old", "watch health", "first"), _started("toolu_old", "bold0001"),
                _stopped("bold0001", "toolu_old")]
        interrupted = _row("user", [{"type": "tool_result", "tool_use_id": "toolu_new",
                                     "content": "Command running in background with ID: bnew0002."}],
                           toolUseResult={"backgroundTaskId": "bnew0002", "interrupted": True})
        empty = _row("user", [{"type": "tool_result", "tool_use_id": "toolu_new", "content": ""}])
        for result in (interrupted, empty):
            manifest = self.manifest(base + [_launch("toolu_new", "watch health", "again"), result])
            self.assertEqual(["toolu_old"], [item["id"] for item in manifest])
        started = self.manifest(base + [_launch("toolu_new", "watch health", "again"),
                                        _started("toolu_new", "bnew0002")])
        self.assertEqual(["toolu_new"], [item["id"] for item in started])

    # Review round 4 P1: once a handoff listed session-ended work, it is settled.
    def test_session_ended_work_is_settled_by_a_later_handoff(self):
        d = self.d
        base = [_launch("toolu_old", "watch health"), _started("toolu_old", "bold0001"),
                _stopped("bold0001", "toolu_old")]
        self.assertEqual(["toolu_old"], [item["id"] for item in self.manifest(base)])
        handoff = _row("user", d._claude_rearm_handoff(self.manifest(base)))
        self.assertEqual([], self.manifest(base + [handoff]))
        # Work launched after the handoff is still tracked.
        later = [_launch("toolu_next", "tail -f x.log"), _started("toolu_next", "bnext003")]
        self.assertEqual(["toolu_next"], [item["id"] for item in self.manifest(base + [handoff] + later)])

    # Review round 4 P2: only the tasks the handoff listed are expected back.
    def test_reconcile_expects_only_the_listed_tasks(self):
        d = self.d
        with tempfile.TemporaryDirectory() as root:
            home = Path(root) / "home"
            path = home / "projects" / "-work" / (UUID + ".jsonl")
            path.parent.mkdir(parents=True)
            manifest = [{"id": "toolu_%03d" % index, "name": "Bash", "command": "job %03d" % index,
                         "parameters": {"command": "job %03d" % index, "run_in_background": "True"}}
                        for index in range(20)]
            shown = d._claude_rearm_shown(manifest)
            self.assertEqual(d.CLAUDE_REARM_HANDOFF_MAX_TASKS, len(shown))
            path.write_text("".join(_launch("toolu_re%03d" % index, item["command"])
                                    for index, item in enumerate(shown)))
            record = {"targetHome": str(home), "sessionId": UUID, "rearmManifest": manifest,
                      "rearmStartedAt": 100.0, "rearmOffset": 0, "progressObservation": {
                          "status": "confirmed", "transcriptPath": str(path), "offset": 0}}
            state = d.default_state()
            d._reconcile_claude_rearm(record, state, 800.0, self.log)
            self.assertEqual(len(shown), record["rearmObservedCount"])
            self.assertFalse(record.get("rearmWarned"))


if __name__ == "__main__":
    import unittest
    unittest.main()
