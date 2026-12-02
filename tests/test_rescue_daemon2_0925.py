"""Rescue increment 2 contracts; all fixtures stay off live homes and tmux."""

import json
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tests.test_subswitchd_unit import SubswitchdTestCase


UUID = "123e4567-e89b-42d3-a456-426614174000"
WALL = "You've hit your weekly limit · resets Sep 28, 10am (Europe/Berlin)"
CAPTURE = ("  ⎿  " + WALL + "\n"
           "     /usage-credits to finish what you're working on.\n"
           "────────────────────────────────────────────────────────────────────────────────\n"
           "❯\n"
           "  Opus 5.5 | ctx: 1k/1000k (1%) | main\n")


class RescueDaemon2Tests(SubswitchdTestCase):
    def setUp(self):
        super().setUp()
        # Exit proof for a PID missing from an inventory is a direct procfs
        # read; these fixtures model exited sources with an empty procfs.
        proc = Path(self.tempdir.name) / "proc"
        proc.mkdir()
        patcher = patch.object(self.d, "CLAUDE_PROC_ROOT", proc)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_1_grace_admits_only_empty_idle_editor(self):
        d = self.d
        base = d.ClaudeResumeReadiness(
            True, True, True, True, True, True, True, True, False,
            True, True, True,
        )
        config = {"watcher": {"replacementBackgroundGraceSeconds": 600}}
        self.assertFalse(d._claude_grace_readiness(base, 100.0, 699.0, config).ready)
        self.assertTrue(d._claude_grace_readiness(base, 100.0, 700.0, config).ready)
        for changed in ({"bare_prompt": False}, {"spinner_absent": False},
                        {"prompt_present": False}, {"expected_wall_current": False}):
            unsafe = d.dataclasses.replace(base, **changed)
            self.assertFalse(d._claude_grace_readiness(unsafe, 100.0, 700.0, config).ready)

    def test_2_manifest_and_rearm_receipt_use_exact_commands(self):
        d = self.d
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / (UUID + ".jsonl")
            events = [
                {"type": "assistant", "sessionId": UUID, "message": {"content": [
                    {"type": "tool_use", "id": "b1", "name": "Bash", "input": {
                        "command": "watch --interval=2 health", "description": "health", "run_in_background": True}},
                    {"type": "tool_use", "id": "m1", "name": "Monitor", "input": {
                        "command": "tail -f app.log", "timeout": 600}},
                    {"type": "tool_use", "id": "a1", "name": "Agent", "input": {
                        "prompt": "inspect queue", "run_in_background": True}},
                    {"type": "tool_use", "id": "c1", "name": "CronCreate", "input": {
                        "schedule": "*/5 * * * *", "command": "tick"}},
                    {"type": "tool_use", "id": "done", "name": "Bash", "input": {
                        "command": "finished", "run_in_background": True}},
                ]}},
                {"type": "assistant", "sessionId": UUID, "message": {"content": [
                    {"type": "tool_use", "id": "stop", "name": "CronDelete", "input": {"id": "c1"}}]}},
                {"type": "user", "sessionId": UUID, "message": {"content": [
                    {"type": "tool_result", "tool_use_id": "done", "content": "complete"}]}},
            ]
            path.write_text("".join(json.dumps(event) + "\n" for event in events))
            manifest = d._claude_rearm_manifest(path, UUID)
            self.assertEqual(["b1", "m1", "a1"], [item["id"] for item in manifest])
            handoff = d._claude_rearm_handoff(manifest)
            self.assertIn("Antes del cambio tenías corriendo esto y se detuvo:", handoff)
            self.assertIn("watch --interval=2 health", handoff)
            self.assertIn("Vuelve a armar cada uno igual", handoff)
            self.assertNotIn("\n", handoff)
            offset = path.stat().st_size
            with path.open("a") as stream:
                stream.write(json.dumps({"type": "assistant", "sessionId": UUID,
                    "message": {"content": [{"type": "tool_use", "id": "new", "name": "Bash",
                    "input": {"command": "watch --interval=2 health", "run_in_background": True}}]}}) + "\n")
            self.assertEqual(1, d._claude_rearm_observed(path, UUID, manifest, offset))

    def test_2_rearm_warns_once_after_ten_minutes_and_counts_later_launch(self):
        d = self.d
        with tempfile.TemporaryDirectory() as root:
            home = Path(root) / "home"
            path = home / "projects" / "-work" / (UUID + ".jsonl")
            path.parent.mkdir(parents=True)
            path.write_text("")
            manifest = [{"id": "old", "name": "Monitor", "command": "tail -f app.log",
                         "parameters": {"command": "tail -f app.log"}}]
            record = {"targetHome": str(home), "sessionId": UUID,
                      "rearmManifest": manifest, "rearmStartedAt": 100.0,
                      "rearmOffset": 0, "progressObservation": {
                          "status": "confirmed", "transcriptPath": str(path), "offset": 0}}
            state = d.default_state()
            with patch.object(d, "_write_coord_line") as writer:
                self.assertTrue(d._reconcile_claude_rearm(record, state, 701.0, self.log))
                self.assertFalse(d._reconcile_claude_rearm(record, state, 702.0, self.log))
            writer.assert_called_once()
            with path.open("a") as stream:
                stream.write(json.dumps({"type": "assistant", "sessionId": UUID,
                    "message": {"content": [{"type": "tool_use", "id": "again",
                    "name": "Monitor", "input": {"command": "tail -f app.log"}}]}}) + "\n")
            self.assertTrue(d._reconcile_claude_rearm(record, state, 703.0, self.log))
            self.assertEqual(1, state["operationalCounters"]["replacement_rearm_observed"])

    def test_2_long_numbered_handoff_remains_one_verifiable_draft(self):
        d = self.d
        payload = "A" * 1600
        capture = "❯ " + payload[:20] + "\n" + "".join(
            "  " + payload[index:index + 20] + "\n"
            for index in range(20, len(payload), 20)) + "\n"
        self.assertEqual(payload, d._claude_owned_draft_payload(capture, payload))
        self.assertGreater(len(capture.splitlines()), d.CLAUDE_WALL_CAPTURE_LINES)

    def test_2_rearm_proof_uses_full_command_beyond_display_limit(self):
        d = self.d
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / (UUID + ".jsonl")
            command = "echo " + "x" * 500
            old = {"type": "assistant", "sessionId": UUID,
                   "message": {"content": [{"type": "tool_use", "id": "old",
                   "name": "Bash", "input": {"command": command,
                   "run_in_background": True}}]}}
            path.write_text(json.dumps(old) + "\n")
            manifest = d._claude_rearm_manifest(path, UUID)
            self.assertEqual(400, len(manifest[0]["parameters"]["command"]))
            offset = path.stat().st_size
            changed = json.loads(json.dumps(old))
            changed["message"]["content"][0]["id"] = "new"
            changed["message"]["content"][0]["input"]["command"] = command[:-1] + "y"
            with path.open("a") as stream:
                stream.write(json.dumps(changed) + "\n")
            self.assertEqual(0, d._claude_rearm_observed(path, UUID, manifest, offset))
            with path.open("a") as stream:
                stream.write(json.dumps({**old, "message": {"content": [{
                    **old["message"]["content"][0], "id": "real"}]}}) + "\n")
            self.assertEqual(1, d._claude_rearm_observed(path, UUID, manifest, offset))

    def test_3_same_fingerprint_gets_three_spaced_attempts(self):
        d = self.d
        pane = {}
        for now in (100.0, 400.0, 700.0):
            self.assertTrue(d._resume_attempt_allowed(pane, UUID, "wall", now)[0])
            d._record_resume_attempt(pane, UUID, "wall", now)
        self.assertFalse(d._resume_attempt_allowed(pane, UUID, "wall", 1000.0)[0])

    def test_3_third_failure_escalates_once_with_last_reason(self):
        d = self.d
        state = d.default_state()
        pane = state["claudePanes"].setdefault("%8", {})
        for now in (100.0, 400.0, 700.0):
            d._record_resume_attempt(pane, UUID, "wall", now)
        hit = {"pane": "%8", "session": "work", "fingerprint": "wall"}
        with patch.object(d, "_write_coord_line") as writer, \
             patch.object(d, "open_incident"):
            d._resume_failed("claude", hit, UUID, "last deferral", state,
                             700.0, self.log, False)
            d._resume_failed("claude", hit, UUID, "duplicate", state,
                             701.0, self.log, False)
        writer.assert_called_once()
        self.assertIn("last deferral", writer.call_args.args[1])

    def test_3_precreate_release_restores_same_fingerprint_budget(self):
        d = self.d
        state = d.default_state()
        pane = state["claudePanes"].setdefault("%8", {})
        d._record_resume_attempt(pane, UUID, "wall", 100.0)
        d._release_claude_resume_attempt_in_state({
            "originalPaneId": "%8", "sessionId": UUID,
            "fingerprint": "wall", "reservedAt": 100.0,
        }, state)
        self.assertTrue(d._resume_attempt_allowed(pane, UUID, "wall", 101.0)[0])

    def test_4_exited_source_history_and_sidecar_copy_without_clobber(self):
        d = self.d
        with tempfile.TemporaryDirectory() as root:
            source, target = Path(root) / "source", Path(root) / "target"
            src = source / "projects" / "-work" / (UUID + ".jsonl")
            src.parent.mkdir(parents=True)
            src.write_bytes(b'{"type":"user"}\n')
            sidecar = src.with_suffix("")
            sidecar.mkdir()
            (sidecar / "state.json").write_text("{}")
            (sidecar / "empty").mkdir()
            (target / "projects").mkdir(parents=True)
            hit = {"home": str(source), "sessionId": UUID, "jsonlPath": str(src),
                   "agentPid": "222", "agentStartedAt": 10.0}
            self.assertFalse(d._transfer_claude_history_post_exit(
                hit, str(target), {"222": {}}))
            self.assertTrue(d._transfer_claude_history_post_exit(hit, str(target), {}))
            dest = target / "projects" / "-work" / src.name
            self.assertEqual(src.read_bytes(), dest.read_bytes())
            self.assertEqual("{}", (dest.with_suffix("") / "state.json").read_text())
            self.assertTrue((dest.with_suffix("") / "empty").is_dir())
            shutil.rmtree(dest.with_suffix(""))
            hit["resumeInventory"] = {}
            state = d.default_state()
            self.assertTrue(d._claude_resume_history_ready(hit, str(target), state))
            self.assertTrue((dest.with_suffix("") / "empty").is_dir())
            self.assertEqual(1, state["operationalCounters"]["claude_history_transferred_post_exit"])
            dest.write_text("different")
            # 2026-11-10: never clobbered: the diverged copy is set aside.
            self.assertTrue(d._transfer_claude_history_post_exit(hit, str(target), {}))
            self.assertEqual(src.read_bytes(), dest.read_bytes())
            self.assertEqual(["different"], [path.read_text() for path in
                             dest.parent.glob(dest.name + ".subswitch-diverged-*")])

    def test_4_history_readiness_transfers_only_after_exit_and_counts_once(self):
        d = self.d
        with tempfile.TemporaryDirectory() as root:
            source, target = Path(root) / "source", Path(root) / "target"
            src = source / "projects" / "-work" / (UUID + ".jsonl")
            src.parent.mkdir(parents=True)
            src.write_bytes(b'{}\n')
            (target / "projects").mkdir(parents=True)
            hit = {"home": str(source), "sessionId": UUID, "jsonlPath": str(src),
                   "agentPid": "222", "agentStartedAt": 10.0,
                   "resumeInventory": {"222": {"start_time": 10.0}}}
            state = d.default_state()
            self.assertFalse(d._claude_resume_history_ready(hit, str(target), state))
            hit["resumeInventory"] = {}
            self.assertTrue(d._claude_resume_history_ready(hit, str(target), state))
            self.assertTrue(d._claude_resume_history_ready(hit, str(target), state))
            self.assertEqual(1, state["operationalCounters"]["claude_history_transferred_post_exit"])

    def test_4_exited_source_create_uses_fresh_pane_identity_and_empty_editor(self):
        d = self.d
        with tempfile.TemporaryDirectory() as root:
            source = Path(root) / "source"
            path = source / "projects" / "-work" / (UUID + ".jsonl")
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps({"sessionId": UUID}) + "\n")
            expected = {"paneId": "%1", "panePid": "10", "agentPid": "22",
                        "agentStartedAt": 100.0, "home": str(source),
                        "sessionId": UUID, "jsonlPath": str(path), "sourceExited": True}
            inventory = {"10": {"argv": ["bash"], "executable": "/bin/bash",
                                "start_time": 1.0}}

            def command(arguments, **_kwargs):
                if arguments == d.tmux_argv_action_metadata("%1"):
                    return 0, "%1\t10\tbash\t0\t0", ""
                if arguments == d.tmux_argv_nudge_capture("%1"):
                    return 0, CAPTURE, ""
                return 1, "", "unexpected"

            with patch.object(d, "run_command", side_effect=command):
                authorization = d._authorize_claude_action(
                    "%1", WALL, "create", expected=expected,
                    inventory_source=lambda: inventory)
            self.assertTrue(authorization.authorized, authorization.reason)
            self.assertFalse(d._claude_exited_source_admissible(
                expected, inventory, CAPTURE.replace("❯\n", "❯ draft\n"), UUID, WALL))

    def test_4_cutover_preserves_shell_after_exact_agent_exit(self):
        d = self.d
        with tempfile.TemporaryDirectory() as root:
            home = Path(root) / "source"
            path = home / "projects" / "-work" / (UUID + ".jsonl")
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps({"sessionId": UUID}) + "\n")
            hit = {"pane": "%1", "home": str(home), "sessionId": UUID,
                   "agentPid": "22", "agentStartedAt": 100.0,
                   "jsonlPath": str(path), "wallStatus": WALL}
            reservation = {"originalPaneId": "%1", "originalPanePid": "10",
                           "originalAgentPid": "22", "originalAgentStartedAt": 100.0,
                           "sourceExited": True}
            inventory = {"10": {"argv": ["bash"], "executable": "/bin/bash",
                                "start_time": 1.0}}

            def command(arguments, **_kwargs):
                if arguments == d.tmux_argv_original_pane_inventory():
                    return 0, "$1\t@1\t%1\t10\t0\n", ""
                if arguments == d.tmux_argv_capture_pane("%1", -d.CLAUDE_WALL_CAPTURE_LINES):
                    return 0, CAPTURE, ""
                return 1, "", "unexpected"

            with patch.object(d, "run_command", side_effect=command):
                status, reason = d._reverify_original_claude_pane(
                    reservation, hit, UUID, lambda: inventory, self.log)
            self.assertEqual("gone", status)
            self.assertIn("preserved", reason)


    def test_6_reserve_home_excluded_after_resolution(self):
        d = self.d
        with tempfile.TemporaryDirectory() as root:
            home = Path(root) / "real"
            home.mkdir()
            alias = Path(root) / "alias"
            alias.symlink_to(home, target_is_directory=True)
            self.assertTrue(d._claude_target_reserved(
                str(home), {"watcher": {"reserveHomes": [str(alias)]}}))
            other = Path(root) / "other"
            other.mkdir()
            config = {"homes": [str(home), str(other)],
                      "watcher": {"reserveHomes": [str(alias)]}}
            result = SimpleNamespace(accounts=[
                SimpleNamespace(score=1, account_id="1"),
                SimpleNamespace(score=2, account_id="2")])
            with patch.object(d, "_claude_resume_target_admissible", return_value=True):
                self.assertEqual(str(other), d.healthy_claude_target(result, config, ""))

    def test_8b_unmanaged_alert_once_across_state_round_trips_and_skips_parked(self):
        d = self.d
        with tempfile.TemporaryDirectory() as root:
            parked = Path(root) / "parked"
            live = Path(root) / "live"
            unmanaged = Path(root) / "unmanaged"
            for home in (parked, live, unmanaged):
                home.mkdir()
                (home / ".claude.json").write_text(json.dumps({
                    "oauthAccount": {"emailAddress": "person@example.test"}}))
            (live / ".credentials.json").write_text(
                json.dumps({"claudeAiOauth": {"accessToken": "fixture-access"}}))
            inventory = {"22": {"argv": ["claude", "--resume", UUID],
                                "executable": "/usr/bin/claude",
                                "environment": ["CLAUDE_CONFIG_DIR=" + str(unmanaged)]}}
            # Config order puts the credential-less parked home last, as on Forge.
            config = {"claude": {"homes": [str(live), str(parked)]}}
            state = d.default_state()
            with patch.object(d, "_write_coord_line", return_value=True) as writer:
                for now in (1000.0, 1060.0, 1120.0):
                    d._audit_unmanaged_claude_sessions(config, state, inventory, now, self.log)
                    state = d.merge_state(json.loads(json.dumps(state)))
            writer.assert_called_once()
            self.assertIn("managed=" + str(live), writer.call_args.args[1])
            self.assertNotIn(str(parked), writer.call_args.args[1])

    def test_8c_unmanaged_report_keys_survive_state_round_trip(self):
        state = self.d.merge_state({"coordUnmanagedReported": {"u": 2.0}})
        self.assertEqual({"u": 2.0}, state["coordUnmanagedReported"])

    def test_8_unmanaged_inventory_gauge_resolves_aliases(self):
        d = self.d
        with tempfile.TemporaryDirectory() as root:
            managed = Path(root) / "managed"
            managed.mkdir()
            alias = Path(root) / "alias"
            alias.symlink_to(managed, target_is_directory=True)
            unmanaged = Path(root) / "unmanaged"
            unmanaged.mkdir()
            for home in (managed, unmanaged):
                (home / ".claude.json").write_text(json.dumps({
                    "oauthAccount": {"emailAddress": "person@example.test"}}))
            (managed / ".credentials.json").write_text(
                json.dumps({"claudeAiOauth": {"accessToken": "fixture-access"}}))
            inventory = {
                "11": {"argv": ["claude", "--resume", UUID],
                       "executable": "/usr/bin/claude", "environment": ["CLAUDE_CONFIG_DIR=" + str(alias)]},
                "22": {"argv": ["claude", "--resume", UUID],
                       "executable": "/usr/bin/claude", "environment": ["CLAUDE_CONFIG_DIR=" + str(unmanaged)]},
            }
            state = d.default_state()
            with patch.object(d, "_write_coord_line") as writer:
                d._audit_unmanaged_claude_sessions(
                    {"claude": {"homes": [str(managed)]}}, state,
                    inventory, 1000.0, self.log)
            self.assertEqual(1, state["operationalCounters"]["claude_sessions_on_unmanaged_homes"])
            writer.assert_called_once()
            self.assertIn(str(managed), writer.call_args.args[1])
