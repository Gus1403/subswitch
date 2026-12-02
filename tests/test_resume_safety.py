#!/usr/bin/env python3
"""Red-first contracts for the auth-dead resume safety boundary.

These deliberately exercise the daemon's real helper entry points with only
the tmux/process boundary faked.  They describe the safety properties that
must hold before any operator pane can be stopped or respawned.
"""

from datetime import datetime
import hashlib
import importlib
import inspect
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo


FIXED_WALL_NOW = datetime(
    2026, 9, 4, 14, 0, tzinfo=ZoneInfo("Europe/Berlin")
).timestamp()
FIXED_FUTURE_WALL_BANNER = (
    "You've hit your usage limit \u00b7 resets 4:00pm (Europe/Berlin)"
)


ROOT = Path(__file__).resolve().parents[1]
DAEMON = ROOT / "daemon"
if str(DAEMON) not in sys.path:
    sys.path.insert(0, str(DAEMON))


class ResumeSafetyTestCase(unittest.TestCase):
    UUID = "123e4567-e89b-12d3-a456-426614174000"

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.env = patch.dict(
            os.environ, {
                "SUBSWITCH_CONFIG_HOME": str(self.root / "config"),
                "SUBSWITCH_COORD_LOG": str(self.root / "coord.log"),
                "SUBSWITCH_TEST_SUITE": "1",
            }
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        previous_daemon = sys.modules.get("subswitchd")

        def restore_daemon_module():
            if previous_daemon is None:
                sys.modules.pop("subswitchd", None)
            else:
                sys.modules["subswitchd"] = previous_daemon

        self.addCleanup(restore_daemon_module)
        sys.modules.pop("subswitchd", None)
        self.daemon = importlib.import_module("subswitchd")
        self.log = self.daemon.Log(self.root / "daemon.log")
        # A PID missing from an inventory is proved exited by a direct procfs
        # read; these fixtures model absent sources with an empty procfs.
        (self.root / "proc").mkdir()
        proc_patch = patch.object(self.daemon, "CLAUDE_PROC_ROOT", self.root / "proc")
        proc_patch.start()
        self.addCleanup(proc_patch.stop)

    def result(self):
        return self.daemon.PolicyResult(
            (), self.daemon.PolicyState(), (
                self.daemon.AccountEvaluation(
                    "1", True, float("inf"), 100.0, True,
                    five_hour_percent=100.0, universal_blocked=True,
                ),
                self.daemon.AccountEvaluation(
                    "2", True, 0.1, 10.0, False, five_hour_percent=10.0,
                ),
            ),
        )

    def claude_hit(self, home, **overrides):
        hit = {
            "pane": "%9", "pids": ["77"], "claudePid": "77", "pid": "77",
            "agentStartedAt": 900.0, "tmuxSessionId": "$old",
            "screenCapture": "─"*40 + "\n❯\n" + "─"*40 + "\n  Fable 5.1 | ctx: 1k/1000k (1%) | main\n  ⏵⏵ bypass permissions on\n", "home": str(home), "accountId": "1",
            "session": "forge", "window": "shell-1", "windowId": "@old",
            "cwd": "/work", "fingerprint": "auth-dead",
        }
        hit.update(overrides)
        return hit

    def claude_config(self, first, second, **watcher):
        for home in (first, second):
            (Path(home) / ".claude.json").write_text(
                '{"hasCompletedOnboarding":true}', encoding="utf-8"
            )
        source = self.daemon._claude_exact_transcript(str(first), self.UUID)
        if source is None:
            source = self.destination_transcript(first)
        target = self.daemon._claude_exact_transcript(str(second), self.UUID)
        if target is None:
            target = self.destination_transcript(second)
        target.write_bytes(source.read_bytes())
        return {
            "homes": [str(first), str(second)],
            "watcher": {"autoResume": True, "resumeMode": "enforce", **watcher},
        }

    def claude_runtime_inventory(self, home, *, pid="77", started_at=900.0):
        """A live Claude whose replay preserves model and permissions exactly."""
        return {
            str(pid): {
                "parent": "1",
                "argv": [
                    "claude", "--resume", self.UUID,
                    "--model", "claude-fable-5-1",
                    "--permission-mode", "default",
                ],
                "executable": "claude", "start_time": started_at,
                "environment": ["CLAUDE_CONFIG_DIR=" + str(home)],
                "open_paths": ["/tmp/%s.jsonl" % self.UUID],
            },
        }

    def destination_transcript(self, home):
        """Materialize the one exact destination transcript required at cutover."""
        transcript = Path(home) / "projects" / "-work" / (self.UUID + ".jsonl")
        transcript.parent.mkdir(parents=True, exist_ok=True)
        transcript.write_text('{"type":"summary"}\n', encoding="utf-8")
        return transcript

    def legacy_authorized_action(
        self, arguments, _pane, _expected_wall, kind, **_kwargs,
    ):
        readiness = self.daemon.ClaudeResumeReadiness(
            prompt_present=True, bare_prompt=True, spinner_absent=True,
            background_pending=False, expected_wall_current=True,
            pane_pid_pinned=True, agent_pid_pinned=True,
            agent_start_pinned=True, no_direct_children=True,
            target_home_exact=True, uuid_holder_in_pane_tree=True,
            pane_alive=True,
        )
        authorization = self.daemon.ClaudeActionAuthorization(
            True, 0.0, kind, "bare-prompt", "", readiness,
        )
        return self.daemon.run_command(arguments, timeout=10), authorization


class AuthDeadEvidenceOrderTests(ResumeSafetyTestCase):
    def test_auth_signature_must_be_the_final_status_before_final_idle_prompt(self):
        capture = (
            "● Login expired · Please run /login\n"
            "❯\n"
            "benign output after prompt\n"
            "❯\n"
        )
        self.assertIsNone(
            self.daemon.claude_auth_dead_fingerprint(
                capture, 100,
                ["Login expired · Please run /login"], "%9",
            )
        )

    def test_current_valid_credentials_win_over_same_tick_pane_signature(self):
        snapshot = self.daemon.ProviderSnapshot(
            "claude", "1", (
                self.daemon.AccountSnapshot(
                    "1", windows=(self.daemon.Window(
                        "five_hour", 5, self.daemon.WindowKind.FIVE_HOUR
                    ),),
                    credential_usable=True, error=None,
                    probe_succeeded_at=1000.0, valid_observation=True,
                ),
            ),
        )
        updated = self.daemon.apply_claude_auth_hits(
            snapshot,
            [{"pane": "%9", "home": "/claude/one", "authDead": True,
              "scannedAt": 999.0}],
            {"homes": ["/claude/one"]},
        )
        account = updated.accounts[0]
        self.assertTrue(account.credential_usable)
        self.assertNotEqual("credentials-empty", account.error)


class ClaudeResumeTargetTranscriptTests(ResumeSafetyTestCase):
    """A ranked target must already resolve the exact local conversation."""

    def setUp(self):
        super().setUp()
        self.homes = [self.root / name for name in ("source", "separate", "shared")]
        for home in self.homes:
            home.mkdir()
            (home / ".claude.json").write_text(
                '{"hasCompletedOnboarding":true}', encoding="utf-8"
            )
        self.destination_transcript(self.homes[0])
        self.config = {"homes": [str(home) for home in self.homes],
                       "watcher": {"autoResume": True, "resumeMode": "enforce"}}
        self.hit = self.claude_hit(
            self.homes[0], accountDigest="source-digest", sessionId=self.UUID,
            authDead=True, wallKind="usage", fingerprint="exact-wall",
        )
        evaluations = tuple(self.daemon.AccountEvaluation(
            str(index), True, index / 10.0, 10.0, False,
            five_hour_percent=10.0,
        ) for index in range(1, 4))
        self.result_value = self.daemon.PolicyResult(
            (), self.daemon.PolicyState(), evaluations,
        )
        self.snapshot = self.daemon.ProviderSnapshot(
            "claude", "1", tuple(self.daemon.AccountSnapshot(
                str(index), observed_at=1000.0,
            ) for index in range(1, 4)),
        )
        self.state = self.daemon.default_state()

    def choose(self):
        ranked_inputs = []

        def rank(_snapshot, accounts, _policy, _now):
            ranked_inputs.append([account.account_id for account in accounts])
            return sorted(accounts, key=lambda account: account.account_id)

        with patch.object(self.daemon, "rank_healthy_accounts", side_effect=rank), \
             patch.object(self.daemon, "_claude_resume_peer_identity", return_value=True), \
             patch.object(self.daemon, "_claude_permission_settings_match", return_value=True), \
             patch.object(self.daemon, "_claude_landing_fable_headroom", return_value=(True, "ok", 90.0)):
            target = self.daemon._independent_claude_resume_target(
                self.result_value, self.config, self.hit, self.snapshot,
                self.state, 1000.0,
            )
        return target, ranked_inputs

    def test_post_exit_targets_spread_by_live_session_load(self):
        hit = dict(self.hit, resumeInventory={"busy": {}})
        def process(pid, _inventory):
            return (["/usr/bin/claude"], str(self.homes[1])) if pid == "busy" else None
        with patch.object(self.daemon, "rank_healthy_accounts",
                          side_effect=lambda _s, accounts, _p, _n: sorted(
                              accounts, key=lambda item: item.account_id)), \
             patch.object(self.daemon, "_inventory_claude_process_argv",
                          side_effect=process), \
             patch.object(self.daemon, "_claude_resume_peer_identity", return_value=True), \
             patch.object(self.daemon, "_claude_permission_settings_match", return_value=True), \
             patch.object(self.daemon, "_claude_handoff_capacity_refusal", return_value=None), \
             patch.object(self.daemon, "_claude_landing_fable_headroom",
                          return_value=(True, "ok", 90.0)):
            target = self.daemon._independent_claude_resume_target(
                self.result_value, self.config, hit, self.snapshot,
                self.state, 1000.0, allow_post_exit_transfer=True)
        self.assertEqual("3", target.account_id)

    def _walled_visibility_tick(self, now, hit=None):
        hit = hit or self.hit
        with patch.object(self.daemon, "reconcile_claude_replacement_reservations"), \
             patch.object(self.daemon, "_claude_permission_settings_match", return_value=True), \
             patch.object(self.daemon, "_claude_resume_peer_identity", return_value=True), \
             patch.object(self.daemon, "_claude_landing_fable_headroom", return_value=(True, "ok", 90.0)):
            self.daemon.resume_claude_panes(
                [hit], self.result_value, self.config, self.state,
                now, True, self.log, landed_account="2",
                selection_snapshot=self.snapshot,
            )
        self.daemon.evaluate_visibility_guards(
            self.state, self.config, self.snapshot, self.result_value,
            [hit], False, now, self.log, False,
        )

    def _home_snapshot(self):
        return {
            str(path): (
                "file", hashlib.sha256(path.read_bytes()).hexdigest()
            ) if path.is_file() else ("directory", "")
            for home in self.homes for path in (home, *home.rglob("*"))
        }

    def test_historyless_visibility_guard_has_no_coordinator_side_effect_or_home_writes(self):
        coordinator_log = self.root / "coordinator.log"
        before = self._home_snapshot()
        with patch.dict(os.environ, {"SUBSWITCH_COORD_LOG": str(coordinator_log)}):
            for now in (1000.0, 1180.0, 1240.0, 1300.0):
                self._walled_visibility_tick(now)
        self.assertFalse(coordinator_log.exists())
        self.assertEqual(before, self._home_snapshot())

    def test_watcher_coordinator_log_is_private_and_env_takes_precedence(self):
        configured = self.root / "configured.log"
        overridden = self.root / "overridden.log"
        pane = dict(self.hit, provider="claude", wallStatus="wall",
                    currentWallObserved=True)
        state = self.state["claudePanes"].setdefault("%9", {})
        state.update(wallRecognitionReason="current", messageFingerprint="exact-wall")
        runtime = {"watcher": {"coordLog": str(configured)},
                   "claude": self.config, "codex": {}}
        with patch.dict(os.environ, {"SUBSWITCH_COORD_LOG": str(overridden)}):
            for now in (1000.0, 1601.0):
                self.daemon.evaluate_stuck_panes(
                    runtime, self.state, [pane], now, self.log, False,
                )
        self.assertFalse(configured.exists())
        self.assertEqual(0o600, overridden.stat().st_mode & 0o777)
        self.assertIn("[COORD subswitch] stuck forge %9 claude " + self.UUID,
                      overridden.read_text())

    def test_visibility_incident_does_not_duplicate_coordinator_escalation(self):
        coordinator_log = self.root / "coordinator.log"
        second = self.claude_hit(
            self.homes[0], pane="%10", session="other", sessionId="223e4567-e89b-12d3-a456-426614174000",
            accountDigest="source-digest", authDead=True, wallKind="usage",
        )
        with patch.dict(os.environ, {"SUBSWITCH_COORD_LOG": str(coordinator_log)}):
            self._walled_visibility_tick(1000.0)
            self._walled_visibility_tick(1180.0)
            self._walled_visibility_tick(1240.0, second)
            self._walled_visibility_tick(1300.0, second)
        self.assertFalse(coordinator_log.exists())

    def test_other_walled_reason_never_writes_coordinator_line(self):
        coordinator_log = self.root / "coordinator.log"
        self.state["claudePanes"]["%9"] = {"resumeDeferredReason": "no-eligible-automatic-replacement-target"}
        with patch.dict(os.environ, {"SUBSWITCH_COORD_LOG": str(coordinator_log)}):
            for now in (1000.0, 1180.0):
                self.daemon.evaluate_visibility_guards(
                    self.state, self.config, self.snapshot, self.result_value,
                    [self.hit], False, now, self.log, False,
                )
        self.assertFalse(coordinator_log.exists())

    def test_unwritable_coordinator_log_warns_without_breaking_tick(self):
        coordinator_log = self.root / "missing-parent" / "coordinator.log"
        pane = dict(self.hit, provider="claude", wallStatus="wall",
                    currentWallObserved=True)
        self.state["claudePanes"]["%9"] = {
            "wallRecognitionReason": "current", "messageFingerprint": "exact-wall",
        }
        runtime = {"watcher": {"coordLog": str(coordinator_log)},
                   "claude": self.config, "codex": {}}
        with patch.dict(os.environ, {"SUBSWITCH_COORD_LOG": str(coordinator_log)}):
            for now in (1000.0, 1601.0):
                self.daemon.evaluate_stuck_panes(
                    runtime, self.state, [pane], now, self.log, False,
                )
        self.assertFalse(coordinator_log.exists())
        self.assertIn("coordinator log", self.log.path.read_text(encoding="utf-8"))

    def test_older_pane_deferral_does_not_report_a_new_session(self):
        # A genuinely untransferable destination still records the exact
        # deferred UUID; ordinary separate stores now use post-exit transfer.
        for home in self.homes[1:]:
            (home / "projects").symlink_to(self.root / "missing-projects")
        coordinator_log = self.root / "coordinator.log"
        self._walled_visibility_tick(1000.0)
        self.assertEqual(self.UUID, self.state["claudePanes"]["%9"]["resumeDeferredSessionId"])
        newer = dict(self.hit, sessionId="223e4567-e89b-12d3-a456-426614174000")
        with patch.dict(os.environ, {"SUBSWITCH_COORD_LOG": str(coordinator_log)}):
            self.daemon.evaluate_visibility_guards(
                self.state, self.config, self.snapshot, self.result_value,
                [newer], False, 1180.0, self.log, False,
            )
        self.assertFalse(coordinator_log.exists())

    def test_resolved_uuid_is_reported_when_hit_has_no_session_id(self):
        coordinator_log = self.root / "coordinator.log"
        hit = dict(self.hit)
        hit.pop("sessionId")
        with patch.object(self.daemon, "claude_resume_uuid", return_value=("argv", self.UUID)), \
             patch.dict(os.environ, {"SUBSWITCH_COORD_LOG": str(coordinator_log)}):
            self._walled_visibility_tick(1000.0, hit)
            self._walled_visibility_tick(1180.0, hit)
        self.assertFalse(coordinator_log.exists())

    def test_unknown_uuid_has_distinct_deferral_and_no_coordinator_line(self):
        coordinator_log = self.root / "coordinator.log"
        hit = dict(self.hit, sessionId="invalid-uuid")
        with patch.object(self.daemon, "claude_resume_uuid", return_value=("", None)), \
             patch.dict(os.environ, {"SUBSWITCH_COORD_LOG": str(coordinator_log)}):
            self._walled_visibility_tick(1000.0, hit)
            self._walled_visibility_tick(1180.0, hit)
        pane = self.state["claudePanes"]["%9"]
        self.assertEqual("session-uuid-unavailable", pane["resumeDeferredReason"])
        self.assertNotIn("resumeDeferredSessionId", pane)
        self.assertFalse(coordinator_log.exists())

    def test_rank_skips_separate_store_and_chooses_shared_store(self):
        (self.homes[2] / "projects").symlink_to(self.homes[0] / "projects")
        target, ranked_inputs = self.choose()
        self.assertEqual("3", target.account_id)
        self.assertEqual([["3"]], ranked_inputs)
        with patch.object(self.daemon, "reconcile_claude_replacement_reservations"), \
             patch.object(self.daemon, "_claude_permission_settings_match", return_value=True), \
             patch.object(self.daemon, "_authorize_claude_resume_observation", return_value=False), \
             patch.object(self.daemon, "_independent_claude_resume_target", return_value=target) as picker, \
             patch.object(self.daemon, "_claim_claude_resume") as claim:
            moved = self.daemon.resume_claude_panes(
                [self.hit], self.result_value, self.config, self.state,
                1000.0, True, self.log, landed_account="2",
                selection_snapshot=self.snapshot,
            )
        self.assertEqual([], moved)
        picker.assert_not_called()  # The separate store is now admissible.
        claim.assert_not_called()
        self.assertEqual({}, self.state["claudeReplacementReservations"])
        self.assertEqual({}, self.state["claudePanes"]["%9"].get("resumeAttempts", {}))

    def test_only_historyless_separate_stores_take_no_target_path_without_claim(self):
        for home in self.homes[1:]:
            (home / "projects").symlink_to(self.root / "missing-projects")
        target, ranked_inputs = self.choose()
        self.assertIsNone(target)
        self.assertEqual([[]], ranked_inputs)
        with patch.object(self.daemon, "reconcile_claude_replacement_reservations"), \
             patch.object(self.daemon, "_claude_permission_settings_match", return_value=True), \
             patch.object(self.daemon, "_claude_resume_peer_identity", return_value=True), \
             patch.object(self.daemon, "_claude_landing_fable_headroom", return_value=(True, "ok", 90.0)), \
             patch.object(self.daemon, "_claim_claude_resume") as claim:
            moved = self.daemon.resume_claude_panes(
                [self.hit], self.result_value, self.config, self.state,
                1000.0, True, self.log, landed_account="2",
                selection_snapshot=self.snapshot,
            )
        self.assertEqual([], moved)
        claim.assert_not_called()
        self.assertEqual({}, self.state["claudeReplacementReservations"])
        self.assertEqual({}, self.state["claudePanes"]["%9"].get("resumeAttempts", {}))
        self.assertIn("transcript is not present in any other home",
                      self.state["claudePanes"]["%9"]["resumeDeferredReason"])

    def test_separate_store_with_exact_transcript_is_eligible(self):
        target_path = self.destination_transcript(self.homes[1])
        target_path.write_bytes(self.daemon._claude_exact_transcript(
            str(self.homes[0]), self.UUID,
        ).read_bytes())
        target, ranked_inputs = self.choose()
        self.assertEqual("2", target.account_id)
        self.assertEqual([["2"]], ranked_inputs)

    def test_same_uuid_filename_with_different_content_is_not_history(self):
        target_path = self.destination_transcript(self.homes[1])
        target_path.write_text('{"type":"user","message":"different"}\n')
        target, ranked_inputs = self.choose()
        self.assertIsNone(target)
        self.assertEqual([[]], ranked_inputs)

    def test_older_or_newer_prefix_requires_a_quiesced_transfer(self):
        source = self.daemon._claude_exact_transcript(str(self.homes[0]), self.UUID)
        source.write_bytes(b'first\nsecond\n')
        target_path = self.destination_transcript(self.homes[1])
        for target_bytes in (b'first\n', b'first\nsecond\nthird\n'):
            with self.subTest(target_bytes=target_bytes):
                target_path.write_bytes(target_bytes)
                target, ranked_inputs = self.choose()
                self.assertIsNone(target)
                self.assertEqual([[]], ranked_inputs)
                self.assertEqual(target_bytes, target_path.read_bytes())

    def test_symlinked_uuid_file_is_not_history(self):
        target_path = self.destination_transcript(self.homes[1])
        sibling = target_path.with_name("saved.jsonl")
        sibling.write_bytes(target_path.read_bytes())
        target_path.unlink()
        target_path.symlink_to(sibling)
        target, ranked_inputs = self.choose()
        self.assertIsNone(target)
        self.assertEqual([[]], ranked_inputs)

    def test_missing_observed_history_path_defers_without_raising(self):
        source = self.daemon._claude_exact_transcript(str(self.homes[0]), self.UUID)
        target = self.destination_transcript(self.homes[1])
        target.write_bytes(source.read_bytes())
        hit = dict(self.hit, jsonlPath=str(self.root / "departed.jsonl"))
        self.assertFalse(self.daemon._claude_resume_history_ready(hit, str(self.homes[1])))
        self.assertEqual(source.read_bytes(), target.read_bytes())

    def test_late_source_append_during_history_check_refuses_without_target_write(self):
        source = self.daemon._claude_exact_transcript(str(self.homes[0]), self.UUID)
        target = self.destination_transcript(self.homes[1])
        target.write_bytes(source.read_bytes())
        original_read = os.read
        appended = False

        def read_with_append(descriptor, count):
            nonlocal appended
            block = original_read(descriptor, count)
            if not appended:
                appended = True
                with source.open("ab") as stream:
                    stream.write(b'{"type":"user","message":"late"}\n')
            return block

        with patch.object(self.daemon.os, "read", side_effect=read_with_append):
            self.assertFalse(self.daemon._claude_resume_history_ready(self.hit, str(self.homes[1])))
        self.assertEqual(b'{"type":"summary"}\n', target.read_bytes())


class CurrentIdleGuardTests(ResumeSafetyTestCase):
    def test_normal_recovery_accepts_bare_resume_picker_only_with_live_session_record(self):
        self._assert_proven_picker_recovery(False)

    def test_normal_recovery_accepts_bare_picker_with_matching_open_transcript(self):
        self._assert_proven_picker_recovery(True)

    def _assert_proven_picker_recovery(self, open_transcript):
        """The executor may fill a picker only from independently pinned identity."""
        first, second = self.root / "one", self.root / "two"
        first.mkdir(); second.mkdir()
        hit = self.claude_hit(first)
        inventory = {
            "77": {
                "parent": "1", "argv": ["/usr/bin/claude", "--resume"],
                "executable": "/usr/bin/claude", "start_time": 900.0,
                "environment": ["CLAUDE_CONFIG_DIR=" + str(first)],
                "open_paths": [],
                "pidDomain": "linux:test-host:pid:[4026531836]",
                "sessionRecordHome": str(first),
                "sessionRecord": {
                    "pid": 77, "sessionId": self.UUID, "procStart": "900",
                    "pidDomain": "linux:test-host:pid:[4026531836]",
                    "tmux": "forge:@old.%9", "kind": "interactive",
                },
            },
        }
        if open_transcript:
            transcript = first / "projects" / "test" / (self.UUID + ".jsonl")
            transcript.parent.mkdir(parents=True)
            transcript.write_text(json.dumps({"sessionId": self.UUID}) + "\n")
            inventory["77"]["open_paths"] = [str(transcript)]
        self.assertEqual(
            ("jsonl-linux" if open_transcript else "session-record", self.UUID),
            self.daemon.claude_resume_uuid(hit, {}, self.log,
                                           inventory_source=lambda: inventory),
        )
        calls = []

        def command(arguments, **_kwargs):
            calls.append(list(arguments))
            if arguments[:2] == ["tmux", "list-windows"]:
                return 0, "", ""
            if arguments[:2] == ["tmux", "new-window"]:
                return 127, "", "fixture create timeout"
            return 0, "", ""

        with patch.object(self.daemon, "run_command", side_effect=command), \
             patch.object(self.daemon, "_run_authorized_claude_action", side_effect=self.legacy_authorized_action), \
             patch.object(self.daemon, "_authorize_claude_resume_observation", return_value=True), \
             patch.object(self.daemon, "_live_claude_processes_with_uuid", return_value=[]):
            self.daemon.resume_claude_panes(
                [hit], self.result(), self.claude_config(first, second),
                self.daemon.default_state(), 1000.0, True, self.log,
                landed_account="2", inventory_source=lambda: inventory,
            )

        launches = [call for call in calls if call[:2] == ["tmux", "new-window"]]
        self.assertTrue(launches, (calls, self.log.path.read_text(encoding="utf-8")))
        launch = launches[0]
        self.assertIn("--resume " + self.UUID, launch[-1])
        self.assertIn("--model claude-fable-5-1", launch[-1])
        self.assertIn("--permission-mode bypassPermissions", launch[-1])

    def test_runtime_settings_deferral_is_visible_in_per_pane_status(self):
        first, second = self.root / "one", self.root / "two"
        first.mkdir(); second.mkdir()
        state = self.daemon.default_state()
        inventory = self.claude_runtime_inventory(first)
        inventory["77"]["argv"].append("--unknown-runtime-setting")
        with patch.object(self.daemon, "claude_resume_uuid", return_value=("argv", self.UUID)), \
             patch.object(self.daemon, "_authorize_claude_resume_observation", return_value=True), \
             patch.object(self.daemon, "_live_claude_processes_with_uuid", return_value=[]):
            moved = self.daemon.resume_claude_panes(
                [self.claude_hit(first)], self.result(),
                self.claude_config(first, second), state, 1000.0, True, self.log,
                landed_account="2", inventory_source=lambda: inventory,
            )

        self.assertEqual([], moved)
        pane = state["claudePanes"]["%9"]
        self.assertEqual("runtime-settings-unproven", pane["resumeDeferredReason"])
        self.assertEqual(
            "enforce: deferred runtime-settings-unproven",
            self.daemon._stuck_tried(self.claude_config(first, second), pane),
        )

    def test_spinner_anywhere_in_last_fifteen_lines_blocks_even_with_old_prompt(self):
        capture = "\n".join(["❯"] + ["quiet"] * 12 + ["working", "⠋ thinking"])
        self.assertFalse(self.daemon._claude_resume_readiness(
            capture, "", False, None, "", {},
        ).idle)

    def test_resume_guard_requires_a_fresh_capture_immediately_before_kill(self):
        first = self.root / "one"
        first.mkdir()
        calls, captures = [], iter(("❯\n", "❯\n✻ Thinking… (compacting)\n"))

        def command(arguments, **_kwargs):
            calls.append(list(arguments))
            if arguments[1] == "capture-pane":
                return 0, next(captures), ""
            if arguments[1] == "display-message":
                return 0, "%9\t77\tclaude\t400\t0\n", ""
            return 0, "", ""

        inventory = {
            "77": {
                "parent": "1", "argv": ["claude", "--resume", self.UUID],
                "executable": "claude", "start_time": 900.0,
                "environment": ["CLAUDE_CONFIG_DIR=" + str(first)],
                "open_paths": ["/tmp/%s.jsonl" % self.UUID],
            },
        }
        expected = {
            "paneId": "%9", "panePid": "77", "agentPid": "77",
            "agentStartedAt": 900.0, "home": str(first),
            "sessionId": self.UUID,
        }
        with patch.object(self.daemon, "run_command", side_effect=command):
            observed = self.daemon._authorize_claude_action(
                "%9", None, "create", expected=expected,
                inventory_source=lambda: inventory,
            )
            result, authorization = self.daemon._run_authorized_claude_action(
                self.daemon.tmux_argv_kill_pane("%9"), "%9", None,
                "original-kill", expected=expected,
                inventory_source=lambda: inventory,
            )
        self.assertTrue(observed.authorized)
        self.assertIsNone(result)
        self.assertFalse(authorization.authorized)
        self.assertEqual("busy", authorization.modal_state)
        self.assertFalse(any(item[1] == "kill-pane" for item in calls))


class ReplacementVerificationTests(ResumeSafetyTestCase):
    def test_source_append_after_claim_refuses_before_new_process(self):
        first, second = self.root / "one", self.root / "two"
        first.mkdir(); second.mkdir()
        config = self.claude_config(first, second)
        source = self.daemon._claude_exact_transcript(str(first), self.UUID)
        original_claim = self.daemon._claim_claude_resume
        claimed = []
        commands = []

        def claim_then_append(*args, **kwargs):
            claim, reason = original_claim(*args, **kwargs)
            if claim is not None:
                claimed.append(claim)
                with source.open("ab") as stream:
                    stream.write(b'{"type":"user","message":"late"}\n')
            return claim, reason

        def command(arguments, **_kwargs):
            commands.append(list(arguments))
            return 0, "", ""

        state = self.daemon.default_state()
        with patch.object(self.daemon, "run_command", side_effect=command), \
             patch.object(self.daemon, "_claim_claude_resume", side_effect=claim_then_append), \
             patch.object(self.daemon, "_authorize_claude_resume_observation", return_value=True), \
             patch.object(self.daemon, "claude_resume_uuid", return_value=("argv", self.UUID)), \
             patch.object(self.daemon, "_live_claude_processes_with_uuid", return_value=[]):
            moved = self.daemon.resume_claude_panes(
                [self.claude_hit(first)], self.result(), config,
                state, 1000.0, True, self.log, landed_account="2",
                inventory_source=lambda: self.claude_runtime_inventory(first),
            )
        self.assertEqual([], moved)
        self.assertEqual(1, len(claimed))
        self.assertFalse(any(item[:2] in (["tmux", "new-window"], ["tmux", "new-session"])
                             for item in commands))
        self.assertEqual("reservation-failed", claimed[0]["status"])

    def setUp(self):
        super().setUp()
        action_patch = patch.object(
            self.daemon, "_run_authorized_claude_action",
            side_effect=self.legacy_authorized_action,
        )
        action_patch.start()
        self.addCleanup(action_patch.stop)

    def test_replacement_verification_requires_idle_target_home_and_uuid_holder(self):
        target = self.root / "target"
        target.mkdir()
        inventory = {
            "100": {"parent": "1", "argv": ["zsh"], "executable": "zsh"},
            "101": {
                "parent": "100", "argv": ["claude", "--resume", self.UUID],
                "environment": [f"CLAUDE_CONFIG_DIR={target}"],
                "executable": "claude",
                "open_paths": [f"/tmp/{self.UUID}.jsonl"],
            },
        }

        def command(arguments, **_kwargs):
            if arguments[1] == "capture-pane":
                return 0, "restored\n❯\n", ""
            if arguments[1] == "display-message":
                return 0, "100\t0\t0\n", ""
            return 1, "", "unexpected"

        with patch.object(self.daemon, "run_command", side_effect=command):
            verified, detail = self.daemon._verify_claude_replacement(
                "%new", self.UUID, str(target), lambda: inventory, self.log
            )
        self.assertTrue(verified)
        self.assertEqual("idle,target-home,uuid-held", detail)

    def test_attempt_budget_caps_three_attempts_per_fingerprint(self):
        pane_state = {}
        for now in (1000.0, 1300.0, 1600.0):
            allowed, _ = self.daemon._resume_attempt_allowed(
                pane_state, self.UUID, "same-fingerprint", now
            )
            self.assertTrue(allowed)
            self.daemon._record_resume_attempt(
                pane_state, self.UUID, "same-fingerprint", now
            )
        allowed, reason = self.daemon._resume_attempt_allowed(
            pane_state, self.UUID, "same-fingerprint", 1900.0
        )
        self.assertFalse(allowed)
        self.assertEqual("three-attempts-for-fingerprint", reason)
        self.assertTrue(self.daemon._resume_attempt_allowed(
            pane_state, self.UUID, "different-fingerprint", 1900.0)[0])

    def test_stale_uuid_keeps_old_window_and_removes_unverified_placeholder(self):
        first, second = self.root / "one", self.root / "two"
        first.mkdir(); second.mkdir()
        self.destination_transcript(second)
        calls = []
        owner_marker = ""

        def command(arguments, **_kwargs):
            nonlocal owner_marker
            calls.append(arguments)
            if arguments[1] == "list-windows":
                return 0, (
                    "@old\t$old\tshell-1\t\n"
                    + ("@new\t$old\ttemporary\t%s\n" % owner_marker if owner_marker else "")
                ), ""
            if arguments[1] == "new-window":
                return 0, "@new\t%new\n", ""
            if arguments[:2] == ["tmux", "set-option"]:
                self.assertEqual("@subswitch_owner", arguments[-2])
                owner_marker = arguments[-1]
                return 0, "", ""
            if arguments[1] == "show-options":
                target = arguments[arguments.index("-t") + 1]
                if target == "@new" and owner_marker:
                    return 0, owner_marker + "\n", ""
                return 1, "", "invalid option: @subswitch_owner"
            if arguments[1] == "capture-pane":
                return 0, "No conversation found\n❯\n", ""
            return 0, "", ""

        state = self.daemon.default_state()
        with patch.object(self.daemon, "run_command", side_effect=command), \
             patch.object(self.daemon, "_authorize_claude_resume_observation", return_value=True), \
             patch.object(self.daemon, "claude_resume_uuid", return_value=("argv", self.UUID)), \
             patch.object(self.daemon, "_live_claude_processes_with_uuid", return_value=[]), \
             patch.object(self.daemon.time, "sleep"):
            self.daemon.resume_claude_panes(
                [self.claude_hit(first)], self.result(), self.claude_config(first, second),
                state, 1000.0, True, self.log, landed_account="2",
                inventory_source=lambda: self.claude_runtime_inventory(first),
            )

        actions = [item[1] for item in calls if len(item) > 1]
        self.assertNotIn("@old", [item[-1] for item in calls if item[1] == "kill-window"])
        self.assertIn("@new", [item[-1] for item in calls if item[1] == "kill-window"])
        self.assertEqual(1, state["operationalCounters"]["resume_failed"])
        self.assertTrue(any(
            item.get("kind") == "resume-failed" and self.UUID in item.get("detail", "")
            for item in state["incidents"].values()
        ))

    def test_failed_resume_retries_after_five_minutes(self):
        first, second = self.root / "one", self.root / "two"
        first.mkdir(); second.mkdir()
        self.destination_transcript(second)
        calls = []

        def command(arguments, **_kwargs):
            calls.append(arguments)
            if arguments[1] == "new-window":
                return 0, "@new\t%new\n", ""
            return 0, "", ""

        state = self.daemon.default_state()
        with patch.object(self.daemon, "run_command", side_effect=command), \
             patch.object(self.daemon, "_authorize_claude_resume_observation", return_value=True), \
             patch.object(self.daemon, "claude_resume_uuid", return_value=("argv", self.UUID)), \
             patch.object(self.daemon, "_live_claude_processes_with_uuid", return_value=[]), \
             patch.object(self.daemon.time, "sleep"):
            for now in (1000.0, 1700.0, 1800.0):
                self.daemon.resume_claude_panes(
                    [self.claude_hit(first)], self.result(), self.claude_config(first, second),
                    state, now, True, self.log, landed_account="2",
                    inventory_source=lambda: self.claude_runtime_inventory(first),
                )
        self.assertEqual(2, sum(
            1 for item in calls if len(item) > 1 and item[1] == "new-window"
        ))
        self.assertFalse(any(
            str(item[-1]).startswith("subswitch-")
            for item in calls if len(item) > 1 and item[1] == "list-sessions"
        ))

    def test_resume_attempt_is_durable_before_first_destructive_step(self):
        calls = []
        source, target = self.root / "codex-dead", self.root / "codex-live"
        relative = Path("sessions/2026/09/11") / (
            "rollout-2026-09-11T08-03-32-" + self.UUID + ".jsonl"
        )
        transcript = source / relative
        transcript.parent.mkdir(parents=True)
        transcript.write_text('{"type":"session_meta"}\n', encoding="utf-8")
        hit = {
            "pane": "%9", "fingerprint": "wall", "sessionId": self.UUID,
            "agentPid": "77", "screenCapture": "❯\n", "home": str(source),
            "transcriptPath": str(transcript),
        }
        inventory = {
            "77": {
                "parent": "1", "argv": ["codex"], "executable": "codex",
                "open_paths": [str(transcript)],
            },
        }

        def crash_after_record(arguments, **_kwargs):
            calls.append(arguments)
            if arguments[:2] == ["tmux", "display-message"]:
                return 0, "%9\t77", ""
            if arguments[:2] == ["tmux", "capture-pane"]:
                return 0, "❯\n", ""
            if arguments[:2] == ["tmux", "show-options"]:
                return 0, "off", ""
            raise RuntimeError("crash after durable attempt")

        state = self.daemon.default_state()
        with patch.object(self.daemon, "run_command", side_effect=crash_after_record):
            with self.assertRaisesRegex(RuntimeError, "crash after durable attempt"):
                self.daemon.resume_panes(
                    [hit], str(target),
                    {"_notifyEnabled": False, "watcher": {
                        "autoResume": True, "resumeMode": "enforce",
                    }},
                    state, 1000.0, True, True, self.log,
                    inventory_source=lambda: inventory,
                )

        restarted = self.daemon.merge_state(
            self.daemon.load_json(self.daemon.STATE_PATH, {})
        )
        before = len(calls)
        with patch.object(self.daemon, "run_command", side_effect=crash_after_record):
            self.daemon.resume_panes(
                [hit], str(target),
                {"_notifyEnabled": False, "watcher": {
                    "autoResume": True, "resumeMode": "enforce",
                }},
                restarted, 1100.0, True, True, self.log,
                inventory_source=lambda: inventory,
            )
        self.assertEqual(before, len(calls), "restart must not repeat any pane mutation")

    def test_create_timeout_leaves_unowned_candidate_actionable_before_option(self):
        first, second = self.root / "one", self.root / "two"
        first.mkdir(); second.mkdir()

        for index, (bare, holds_uuid) in enumerate((
            (False, False), (False, True), (True, False), (True, True),
        )):
                calls = []
                created_name = ""
                reservation_seen_before_create = False
                hit = self.claude_hit(
                    first,
                    fingerprint="create-timeout-%s-%s" % (bare, holds_uuid),
                    paneStartCommand=(
                        f"claude --resume {self.UUID}" if bare else "forge-shell forge"
                    ),
                )

                def command(arguments, **_kwargs):
                    nonlocal created_name, reservation_seen_before_create
                    calls.append(arguments)
                    if arguments[:2] == ["tmux", "list-sessions"]:
                        if bare and created_name:
                            return 0, f"$created\t{created_name}\t\n", ""
                        return 0, "", ""
                    if arguments[:2] == ["tmux", "list-windows"]:
                        if not bare and created_name:
                            return 0, (
                                f"@new\t$old\t{created_name}\t"
                                "\n"
                            ), ""
                        return 0, "", ""
                    if arguments[:2] == ["tmux", "list-panes"]:
                        target = "$created" if bare else "@new"
                        if arguments[arguments.index("-t") + 1] == target:
                            return 0, "%new\t88\n", ""
                        return 0, "", ""
                    if arguments[:2] in (["tmux", "new-window"], ["tmux", "new-session"]):
                        name_flag = "-s" if bare else "-n"
                        created_name = arguments[arguments.index(name_flag) + 1]
                        self.assertFalse(any(
                            value.startswith("SUBSWITCH_OWNER=")
                            for value in arguments
                        ))
                        persisted = self.daemon.load_json(self.daemon.STATE_PATH, {})
                        entries = [
                            entry for entry in persisted.get(
                                "claudeReplacementReservations", {}
                            ).values()
                            if isinstance(entry, dict)
                            and entry.get("name") == created_name
                        ]
                        reservation_seen_before_create = bool(entries)
                        # The create has happened, but its reply timed out
                        # before any later set-option command could run.
                        return 127, "", "timeout"
                    return 0, "", ""

                # An unadoptable timeout intentionally leaves its journal
                # actionable; isolate the next matrix row from that durable
                # retry claim rather than letting the attempt budget choose it.
                self.daemon.STATE_PATH.unlink(missing_ok=True)
                state = self.daemon.default_state()
                self.destination_transcript(second)
                config = self.claude_config(
                    first, second,
                    wrapperProgram="forge-shell",
                    wrapperRecreateCommand="{wrapper} {session} --b64 {command_b64}",
                )
                def inventory_source():
                    inventory = self.claude_runtime_inventory(first)
                    if holds_uuid and created_name:
                        inventory["88"] = {
                            "parent": "1",
                            "argv": ["claude", "--resume", self.UUID],
                            "executable": "claude",
                        }
                    return inventory

                with patch.object(self.daemon, "run_command", side_effect=command), \
                     patch.object(self.daemon, "claude_resume_uuid", return_value=("argv", self.UUID)), \
                     patch.object(self.daemon, "_authorize_claude_resume_observation", return_value=True), \
                     patch.object(self.daemon, "_live_claude_processes_with_uuid", return_value=[]), \
                     patch.object(self.daemon.shutil, "which", return_value="/usr/local/bin/forge-shell"):
                    self.daemon.resume_claude_panes(
                        [hit], self.result(), config, state,
                        1000.0 + 1000.0 * index, True, self.log,
                        landed_account="2",
                        inventory_source=inventory_source,
                    )

                cleanup = "kill-session" if bare else "kill-window"
                self.assertTrue(reservation_seen_before_create, (bare, holds_uuid, calls))
                self.assertTrue(any(
                    isinstance(entry, dict)
                    and entry.get("name") == created_name
                    for entry in state.get("claudeReplacementReservations", {}).values()
                ))
                killed = any(item[:2] == ["tmux", cleanup] for item in calls)
                self.assertFalse(killed, (bare, holds_uuid, calls))
                self.assertFalse(any(
                    item[:2] == ["tmux", "set-option"] for item in calls
                ), calls)
                self.assertTrue(any(
                    entry.get("status") == "created"
                    for entry in state.get("claudeReplacementReservations", {}).values()
                    if isinstance(entry, dict)
                ))
                self.assertFalse(any(
                    item[:2] == ["tmux", "kill-window"] and item[-1] == "@old"
                    for item in calls
                ))
                self.assertEqual(
                    1,
                    state["operationalCounters"]["resume_failed"],
                )

    def test_colliding_operator_session_refuses_without_creating_or_spending_claim(self):
        first, second = self.root / "one", self.root / "two"
        first.mkdir(); second.mkdir()
        self.destination_transcript(second)
        collision = "subswitch-forge-deadbeef"
        calls = []
        objects = {
            "$operator": {
                "name": collision,
                "owner": "operator-owned",
            },
        }
        initial_objects = {key: dict(value) for key, value in objects.items()}
        object_mutations = []

        def command(arguments, **_kwargs):
            calls.append(arguments)
            if arguments[:2] == ["tmux", "list-sessions"]:
                return 0, "".join(
                    "%s\t%s\t%s\n" % (object_id, object_["name"], object_["owner"])
                    for object_id, object_ in objects.items()
                ), ""
            if arguments[:2] == ["tmux", "new-session"]:
                object_mutations.append(("create", list(arguments)))
                return 127, "", "name collision"
            if arguments[:2] in (
                ["tmux", "rename-session"], ["tmux", "kill-session"],
            ):
                object_mutations.append((arguments[1], list(arguments)))
                return 0, "", ""
            return 0, "", ""

        state = self.daemon.default_state()
        state["claudePanes"]["%9"] = {
            "resumeAttemptFingerprint": "previous-claim",
            "resumeAttempts": {
                "unrelated-session": {"timestamps": [999.0]},
            },
            "unrelatedClaim": "must-survive",
        }
        config = self.claude_config(
            first, second, wrapperProgram="forge-shell",
            wrapperRecreateCommand="{wrapper} {session} --b64 {command_b64}",
        )
        hit = self.claude_hit(first, paneStartCommand=f"claude --resume {self.UUID}")
        with patch.object(self.daemon, "run_command", side_effect=command), \
             patch.object(
                 self.daemon.uuid, "uuid4",
                 return_value=SimpleNamespace(hex="deadbeef" + "0" * 24),
             ), \
             patch.object(self.daemon, "claude_resume_uuid", return_value=("argv", self.UUID)), \
             patch.object(self.daemon, "_authorize_claude_resume_observation", return_value=True), \
             patch.object(self.daemon, "_live_claude_processes_with_uuid", return_value=[]), \
             patch.object(self.daemon.shutil, "which", return_value="/usr/local/bin/forge-shell"):
            self.daemon.resume_claude_panes(
                [hit], self.result(), config, state, 1000.0, True, self.log,
                landed_account="2",
                inventory_source=lambda: self.claude_runtime_inventory(first),
            )

        self.assertFalse(any(item[:2] == ["tmux", "new-session"] for item in calls))
        self.assertEqual([], object_mutations)
        self.assertEqual(initial_objects, objects)
        pane_state = state["claudePanes"]["%9"]
        self.assertNotIn("resumeAttemptFingerprint", pane_state)
        self.assertNotIn(self.UUID, pane_state["resumeAttempts"])
        self.assertEqual(
            {"timestamps": [999.0]},
            pane_state["resumeAttempts"]["unrelated-session"],
        )
        self.assertEqual("must-survive", pane_state["unrelatedClaim"])
        incident = state["incidents"][self.daemon.incident_id(
            "claude", "%9", "resume-failed"
        )]
        self.assertIn("collision", incident["detail"])


class CodexGuardAndModeTests(ResumeSafetyTestCase):
    def test_shadow_cross_home_resume_reports_enforce_outcome_without_copying(self):
        source, target = self.root / "source", self.root / "target"
        relative = Path("sessions/2026/09/11") / (
            "rollout-2026-09-11T08-03-32-" + self.UUID + ".jsonl"
        )
        transcript = source / relative
        transcript.parent.mkdir(parents=True)
        transcript.write_text('{"type":"session_meta"}\n', encoding="utf-8")
        hit = {
            "pane": "%9", "fingerprint": "wall", "sessionId": self.UUID,
            "agentPid": "77", "screenCapture": "❯\n", "home": str(source),
            "transcriptPath": str(transcript),
        }
        inventory = {
            "77": {
                "parent": "1", "argv": ["codex"], "executable": "codex",
                "open_paths": [str(transcript)],
            },
        }
        calls = []
        with patch.object(
            self.daemon, "run_command",
            side_effect=lambda argv, **_k: calls.append(argv) or (0, "❯\n", ""),
        ):
            self.daemon.resume_panes(
                [hit], str(target),
                {"watcher": {"autoResume": True, "resumeMode": "shadow"}},
                state := self.daemon.default_state(), 1000.0, True, True, self.log,
                inventory_source=lambda: inventory,
            )
        self.assertFalse((target / relative).exists())
        self.assertEqual(1, state["operationalCounters"]["resume_shadow_would_act"])
        self.assertFalse(any(
            item.get("kind") == "resume-failed" for item in state["incidents"].values()
        ))
        self.assertFalse(any(
            len(item) > 1 and item[1] == "respawn-pane" for item in calls
        ))

    def test_shadow_fingerprint_is_requalified_on_first_enforce_tick(self):
        state = self.daemon.default_state()
        calls = []
        capture = "ERROR: %s\n›\n" % self.daemon.USAGE_LIMIT_TEXT
        source_home = self.root / 'source'
        target_home = self.root / 'target'
        relative = Path('sessions/2026/09/11') / ('rollout-2026-09-11T06-00-00-' + self.UUID + '.jsonl')
        for home in (source_home, target_home):
            transcript = home / relative
            transcript.parent.mkdir(parents=True)
            transcript.write_text('{"type":"session_meta"}\n')
        inventory = {
            "90": {
                "parent": "1", "argv": ["codex"], "executable": "codex",
                "open_paths": [str(source_home / relative)], "start_time": 100,
            },
        }

        def command(arguments, **_kwargs):
            calls.append(arguments)
            if arguments[:2] == ["tmux", "send-keys"] and arguments[-1] == "C-c" and "90" in inventory:
                with (source_home / relative).open('a') as stream:
                    stream.write('{"type":"shutdown-record"}\n')
                inventory.pop("90")
            if arguments[:2] == ["tmux", "display-message"]:
                return (0, "%1\t90\t1", "") if 'pane_dead' in arguments[-1] else (0, "%1\t90", "")
            if arguments[:2] == ["tmux", "list-panes"]:
                return 0, "%1\tcodex\t90\t100\tforge\n", ""
            if arguments[:2] == ["tmux", "capture-pane"]:
                return 0, capture, ""
            if arguments[:2] == ["tmux", "show-options"]:
                return 0, "off", ""
            return 0, "", ""

        shadow = {"_resumeMode": "shadow", "watcher": {"autoResume": True}}
        enforce = {"_resumeMode": "enforce", "watcher": {"autoResume": True}}
        with patch.object(self.daemon, "run_command", side_effect=command), \
             patch.object(self.daemon, "pane_codex_session", return_value=self.UUID), \
             patch.object(self.daemon, "_pane_codex_home", return_value=str(source_home)), \
             patch.object(self.daemon.time, "sleep"):
            self.daemon._prepare_resume_mode_tick(state, "shadow", self.log)
            shadow_hits = self.daemon.scan_codex_panes(
                state, 1000.0, self.log, inventory_source=lambda: inventory,
                config=shadow,
            )
            self.daemon.resume_panes(
                shadow_hits, str(target_home), shadow, state, 1000.0, True, True,
                self.log, inventory_source=lambda: inventory,
            )
            self.daemon._prepare_resume_mode_tick(state, "enforce", self.log)
            enforce_hits = self.daemon.scan_codex_panes(
                state, 1001.0, self.log, inventory_source=lambda: inventory,
                config=enforce,
            )
            self.daemon.resume_panes(
                enforce_hits, str(target_home), enforce, state, 1001.0, True, True,
                self.log, inventory_source=lambda: inventory,
            )

        self.assertEqual(1, state["operationalCounters"]["resume_shadow_would_act"])
        self.assertEqual(1, len(enforce_hits))
        respawn = next(item for item in calls if item[:2] == ["tmux", "respawn-pane"])
        self.assertNotIn('-k', respawn)
        self.assertIn('CODEX_HOME=' + str(target_home), respawn[-1])
        self.assertIn('Continue the last blocked request', respawn[-1])
        self.assertEqual((source_home / relative).read_bytes(), (target_home / relative).read_bytes())
        self.assertIn(b'shutdown-record', (target_home / relative).read_bytes())
        self.assertIn(
            "resumeMode shadow->enforce: 1 shadow fingerprints requalified",
            self.log.path.read_text(encoding="utf-8"),
        )

    def test_codex_holder_only_peer_without_uuid_argv_blocks_respawn(self):
        calls = []
        hit = {
            "pane": "%9", "fingerprint": "wall", "sessionId": self.UUID,
            "agentPid": "77", "screenCapture": "❯\n", "home": "/codex/dead",
        }
        inventory = {
            "77": {
                "parent": "1", "argv": ["codex"], "executable": "codex",
                "open_paths": [],
            },
            "88": {
                "parent": "1", "argv": ["codex"], "executable": "codex",
                "open_paths": [f"/tmp/rollout-{self.UUID}.jsonl"],
            },
        }
        with patch.object(
            self.daemon, "run_command",
            side_effect=lambda argv, **_k: calls.append(argv) or (0, "❯\n", ""),
        ):
            self.daemon.resume_panes(
                [hit], "/codex/live",
                {"watcher": {"autoResume": True, "resumeMode": "enforce"}},
                self.daemon.default_state(), 1000.0, True, True, self.log,
                inventory_source=lambda: inventory,
            )
        self.assertFalse(any(
            len(item) > 1 and item[1] in ("send-keys", "respawn-pane")
            for item in calls
        ))

    def test_codex_unknown_holder_inventory_fails_closed_and_counts(self):
        calls = []
        state = self.daemon.default_state()
        hit = {
            "pane": "%9", "fingerprint": "wall", "sessionId": self.UUID,
            "agentPid": "77", "screenCapture": "❯\n", "home": "/codex/dead",
        }
        inventory = {
            "77": {"parent": "1", "argv": ["codex"], "executable": "codex"},
            "88": {"parent": "1", "argv": ["codex"], "executable": "codex"},
        }
        with patch.object(
            self.daemon, "run_command",
            side_effect=lambda argv, **_k: calls.append(argv) or (0, "❯\n", ""),
        ):
            self.daemon.resume_panes(
                [hit], "/codex/live",
                {"watcher": {"autoResume": True, "resumeMode": "enforce"}},
                state, 1000.0, True, True, self.log,
                inventory_source=lambda: inventory,
            )
        self.assertFalse(any(
            len(item) > 1 and item[1] in ("send-keys", "respawn-pane")
            for item in calls
        ))
        self.assertEqual(
            1, state["operationalCounters"]["resume_blocked_unknown_holders"]
        )

    def test_codex_does_not_respawn_when_peer_holds_same_rollout(self):
        calls = []

        def command(arguments, **_kwargs):
            calls.append(arguments)
            return 0, "", ""

        state = self.daemon.default_state()
        hit = {
            "pane": "%9", "fingerprint": "wall", "sessionId": self.UUID,
            "agentPid": "77", "screenCapture": "❯\n", "home": "/codex/dead",
        }
        inventory = {
            "77": {"parent": "1", "argv": ["codex"]},
            "88": {
                "parent": "1", "argv": ["codex", "resume", self.UUID],
                "pane": "%peer", "session": "peer-session",
            },
        }
        with patch.object(self.daemon, "run_command", side_effect=command), \
             patch.object(self.daemon.time, "sleep"):
            self.daemon.resume_panes(
                [hit], "/codex/live", {"watcher": {"autoResume": True}}, state,
                1000.0, True, True, self.log, inventory_source=lambda: inventory,
            )
        self.assertFalse(any(
            len(item) > 1 and item[1] in ("send-keys", "respawn-pane") for item in calls
        ))
        self.assertTrue(any(
            "%peer" in item.get("detail", "")
            for item in state["incidents"].values()
        ))

    def test_resume_mode_defaults_to_shadow_with_explicit_shadow_counters(self):
        config = {"watcher": {}, "claude": {"watcher": {}}, "codex": {"watcher": {}}}
        config_path = self.root / "config.json"
        config_path.write_text(json.dumps(config), encoding="utf-8")
        with patch.multiple(
            self.daemon, **self.daemon.subswitch_paths(self.root)
        ), patch.object(self.daemon, "EXAMPLE_CONFIG", config_path):
            loaded = self.daemon.ensure_config()
        self.assertEqual("shadow", loaded["watcher"]["resumeMode"])
        self.assertNotIn("resumeMode", loaded["claude"]["watcher"])
        self.assertNotIn("resumeMode", loaded["codex"]["watcher"])
        counters = self.daemon.default_state()["operationalCounters"]
        self.assertIn("resume_shadow_would_act", counters)
        self.assertIn("resume_shadow_blocked_by_guard", counters)
        self.assertIn("resume_failed", counters)

    def test_once_dry_run_keeps_operator_config_tree_byte_identical(self):
        with tempfile.TemporaryDirectory(
            prefix="dry-run-path-isolation-"
        ) as directory:
            root = Path(directory)
            operator_home = root / "operator-home"
            live_root = operator_home / ".config" / "subswitch"
            live_log = live_root / "logs" / "subswitchd.log"
            live_log.parent.mkdir(parents=True)
            (live_root / "config.json").write_bytes(b'{"live":"config-sentinel"}\n')
            (live_root / "state.json").write_bytes(b'{"live":"state-sentinel"}\n')
            live_log.write_bytes(b"live-log-sentinel\n")

            fixture_root = root / "fixture-config"
            fixture_root.mkdir()
            (fixture_root / "config.json").write_text(
                json.dumps({
                    "enforce": False,
                    "notify": False,
                    "pollSeconds": 60,
                    "watcher": {"resumeMode": "shadow"},
                    "dailyProof": {"enabled": False},
                    "alerts": {"rawClaudeProcesses": False},
                    "claude": {"enabled": False},
                    "codex": {"enabled": False},
                }) + "\n",
                encoding="utf-8",
            )

            def snapshot_tree(path):
                snapshot = {}
                for entry in sorted(path.rglob("*")):
                    relative = str(entry.relative_to(path))
                    snapshot[relative] = (
                        "directory", None
                    ) if entry.is_dir() else ("file", entry.read_bytes())
                return snapshot

            before = snapshot_tree(live_root)
            environment = dict(
                os.environ,
                HOME=str(operator_home),
                PYTHONDONTWRITEBYTECODE="1",
                SUBSWITCH_CONFIG_HOME=str(fixture_root),
                SUBSWITCH_NETWORK_GUARD="1",
            )
            completed = subprocess.run(
                [
                    sys.executable,
                    str(DAEMON / "subswitchd.py"),
                    "--once",
                    "--dry-run",
                ],
                cwd=str(ROOT),
                env=environment,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )

            self.assertEqual(0, completed.returncode, completed.stderr)
            self.assertTrue((fixture_root / "state.json").is_file())
            self.assertTrue((fixture_root / "logs" / "subswitchd.log").is_file())
            self.assertEqual(before, snapshot_tree(live_root))

    def test_shadow_mode_never_touches_a_pane_but_records_exact_would_act_log(self):
        first, second = self.root / "one", self.root / "two"
        first.mkdir(); second.mkdir()
        self.destination_transcript(second)
        calls = []
        state = self.daemon.default_state()
        with patch.object(self.daemon, "run_command", side_effect=lambda argv, **_k: calls.append(argv) or (0, "", "")), \
             patch.object(self.daemon, "_authorize_claude_resume_observation", return_value=True), \
             patch.object(self.daemon, "claude_resume_uuid", return_value=("argv", self.UUID)):
            self.daemon.resume_claude_panes(
                [self.claude_hit(first)], self.result(),
                self.claude_config(first, second, resumeMode="shadow"), state,
                1000.0, True, self.log, landed_account="2",
                inventory_source=lambda: self.claude_runtime_inventory(first),
            )
        self.assertFalse(any(
            len(item) > 1 and item[1] in (
                "new-window", "new-session", "kill-window", "kill-session",
                "send-keys", "respawn-pane",
            ) for item in calls
        ))
        self.assertEqual(1, state["operationalCounters"]["resume_shadow_would_act"])
        self.assertIn(
            f"SHADOW resume: would new-window pane=%9 session=forge uuid={self.UUID}",
            self.log.path.read_text(encoding="utf-8"),
        )

    def test_shadow_busy_at_fresh_recapture_is_blocked_not_would_act(self):
        calls = []
        state = self.daemon.default_state()
        hit = {
            "pane": "%9", "fingerprint": "wall", "sessionId": self.UUID,
            "agentPid": "77", "screenCapture": "❯\n", "home": "/codex/dead",
        }
        inventory = {
            "77": {
                "parent": "1", "argv": ["codex"], "executable": "codex",
                "open_paths": [],
            },
        }

        def command(arguments, **_kwargs):
            calls.append(arguments)
            if arguments[:2] == ["tmux", "capture-pane"]:
                return 0, "❯\n⠋ thinking\n", ""
            return 0, "", ""

        with patch.object(self.daemon, "run_command", side_effect=command):
            self.daemon.resume_panes(
                [hit], "/codex/live",
                {"watcher": {"autoResume": True, "resumeMode": "shadow"}},
                state, 1000.0, True, True, self.log,
                inventory_source=lambda: inventory,
            )
        self.assertEqual(0, state["operationalCounters"]["resume_shadow_would_act"])
        self.assertEqual(1, state["operationalCounters"]["resume_shadow_blocked_by_guard"])
        self.assertIn("fresh-current-idle", self.log.path.read_text(encoding="utf-8"))

    def test_shadow_missing_target_is_blocked_not_silently_dropped(self):
        state = self.daemon.default_state()
        hit = {
            "pane": "%9", "fingerprint": "wall", "sessionId": self.UUID,
            "agentPid": "77", "screenCapture": "❯\n", "home": "/codex/dead",
        }
        self.daemon.resume_panes(
            [hit], None,
            {"watcher": {"autoResume": True, "resumeMode": "shadow"}},
            state, 1000.0, True, False, self.log,
            inventory_source=lambda: {},
        )
        self.assertEqual(0, state["operationalCounters"]["resume_shadow_would_act"])
        self.assertEqual(
            1, state["operationalCounters"]["resume_shadow_blocked_by_guard"]
        )
        self.assertIn("target-present=no", self.log.path.read_text(encoding="utf-8"))

    def test_missing_target_rechecks_readiness_and_clears_stale_busy_marker(self):
        """No capacity must not leave an already-idle pane reported as busy."""
        state = self.daemon.default_state()
        state["panes"]["%9"] = {"pendingBusy": True, "deferredBusyAt": 900.0}
        hit = {
            "pane": "%9", "fingerprint": "wall", "sessionId": self.UUID,
            "agentPid": "77", "screenCapture": "stale busy", "home": "/codex/dead",
        }
        inventory = {
            "77": {"parent": "1", "argv": ["codex"], "executable": "codex"},
        }
        with patch.object(
            self.daemon, "run_command", return_value=(0, "❯\n", ""),
        ) as command:
            moved = self.daemon.resume_panes(
                [hit], None,
                {"watcher": {"autoResume": True, "resumeMode": "enforce"}},
                state, 1000.0, True, False, self.log,
                inventory_source=lambda: inventory,
            )
        self.assertEqual([], moved)
        self.assertNotIn("pendingBusy", state["panes"]["%9"])
        self.assertNotIn("deferredBusyAt", state["panes"]["%9"])
        self.assertTrue(command.called)

    def test_shadow_busy_auth_dead_claude_disposition_keeps_manual_remedy(self):
        first, second = self.root / "one", self.root / "two"
        first.mkdir(); second.mkdir()
        state = self.daemon.default_state()
        hit = self.claude_hit(first, authDead=True, sessionId=self.UUID,
                              screenCapture="❯\n⠋ thinking\n")
        with patch.object(self.daemon.sys, "platform", "linux"), \
             patch.object(self.daemon, "claude_resume_uuid", return_value=("argv", self.UUID)):
            moved = self.daemon.resume_claude_panes(
                [hit], self.result(), self.claude_config(
                    first, second, resumeMode="shadow"
                ), state, 1000.0, True, self.log, landed_account="2",
                inventory_source=lambda: {"77": {"parent": "1"}},
            )
        self.assertEqual([], moved)
        pane_state = state["claudePanes"]["%9"]
        self.assertEqual("forge-resume forge", pane_state["shadowManualRemedy"])
        self.assertTrue(pane_state["pendingBusy"])
        disposition = self.daemon._auth_dead_disposition(
            "claude", hit, pane_state
        )
        snapshot = self.daemon.ProviderSnapshot("claude", "1", tuple())
        self.daemon.sync_auth_dead_incidents(
            "claude", {}, state, snapshot,
            self.daemon.PolicyState(
                auth_dead_accounts={"claude": {"1": True}}
            ),
            {"1": [disposition]}, set(), 1000.0, self.log,
            notifications_enabled=False,
        )
        incident = state["incidents"][self.daemon.incident_id(
            "claude", "1", "account-unusable"
        )]
        self.assertIn("forge-resume forge", incident["detail"])
        self.assertIn("pending (busy)", incident["detail"])


class ResumeInventoryProviderTests(ResumeSafetyTestCase):
    def test_linux_inventory_collects_codex_rollout_open_files(self):
        proc = self.root / "proc"
        process = proc / "88"
        fd = process / "fd"
        fd.mkdir(parents=True)
        proc.joinpath("uptime").write_text("100.0 0.0\n", encoding="utf-8")
        process.joinpath("cmdline").write_bytes(b"/usr/local/bin/codex\0")
        process.joinpath("environ").write_bytes(b"CODEX_HOME=/codex/peer\0")
        process.joinpath("status").write_text(
            "PPid:\t1\nUid:\t%d\t%d\t%d\t%d\n" % ((os.geteuid(),) * 4),
            encoding="utf-8",
        )
        process.joinpath("stat").write_text(
            "88 (codex) S " + " ".join(["0"] * 19) + "\n",
            encoding="utf-8",
        )
        process.joinpath("exe").symlink_to("/usr/local/bin/codex")
        rollout = self.root / f"rollout-{self.UUID}.jsonl"
        rollout.write_text("{}\n", encoding="utf-8")
        fd.joinpath("4").symlink_to(rollout)
        inventory = self.daemon._linux_claude_inventory(
            proc, self.root / ".local/bin", 999, os.geteuid()
        )
        self.assertIn(str(rollout), inventory["88"]["open_paths"])
        self.assertEqual(0.0, inventory["88"]["start_time"])


class CodexEligibilityParityTests(ResumeSafetyTestCase):
    def codex_home(self, name, account_id):
        home = (self.root / name).resolve()
        home.mkdir(mode=0o700)
        auth_path = home.joinpath("auth.json")
        auth_path.write_text(json.dumps({
            "tokens": {
                "account_id": account_id,
                "access_token": "access",
                "refresh_token": "refresh",
            },
        }), encoding="utf-8")
        os.chmod(auth_path, 0o600)
        return home

    def claude_home(self, name):
        home = (self.root / name).resolve()
        home.mkdir(mode=0o700)
        credential = home / ".credentials.json"
        credential.write_text(json.dumps({
            "claudeAiOauth": {
                "accessToken": "access", "refreshToken": "refresh",
            },
        }), encoding="utf-8")
        os.chmod(credential, 0o600)
        return home

    def test_claude_control_uses_pointer_and_skips_bad_credential_mode(self):
        active = self.claude_home("claude-active")
        peer = self.claude_home("claude-peer")
        config_root = self.daemon.CONFIG_ROOT
        config_root.mkdir(parents=True, exist_ok=True)
        self.daemon.CONFIG_PATH.write_text(json.dumps({
            "notify": False,
            "claude": {"homes": [str(active), str(peer)]},
        }), encoding="utf-8")
        self.daemon.STATE_PATH.write_text(
            json.dumps(self.daemon.default_state()), encoding="utf-8"
        )
        pointer = config_root / "claude-current"
        pointer.write_text(str(active) + "\n", encoding="utf-8")
        os.chmod(pointer, 0o600)

        with patch("builtins.print") as output:
            self.assertEqual(0, self.daemon.control_claude_home())
        output.assert_called_once_with(str(active))

        os.chmod(active / ".credentials.json", 0o644)
        with patch("builtins.print") as output:
            self.assertEqual(0, self.daemon.control_claude_home())
        output.assert_called_once_with(str(peer))

    def test_all_0755_homes_exclude_active_with_fix_and_policy_refuses(self):
        active = self.codex_home("active", "acct-active")
        peer = self.codex_home("peer", "acct-peer")
        os.chmod(active, 0o755)
        os.chmod(peer, 0o755)
        state = self.daemon.default_state()
        config = {"homes": [str(active), str(peer)]}
        snapshot = self.daemon.ProviderSnapshot("codex", str(active), tuple())

        excluded = self.daemon.switch_target_mode_exclusions(
            "codex", config, state, snapshot, self.log
        )
        self.assertEqual({
            str(active): "mode-not-0700",
            str(peer): "mode-not-0700",
        }, excluded)
        with patch.object(
            self.daemon, "run_command",
            side_effect=AssertionError("excluded homes must not launch probes"),
        ):
            collected = self.daemon.collect_codex(
                config, state, 1000.0, self.log, excluded,
                runtime_config={"probing": {"directMinIntervalSeconds": 900}},
                phase_ready=False,
            )
        result = self.daemon.evaluate(
            collected, self.daemon.policy_state(state["providers"]["codex"]),
            self.daemon.policy_config(config, {}, "codex"), 1000.0,
        )
        self.assertEqual("no-admissible-home", result.decisions[-1].reason)
        self.assertIn(
            "active home excluded: mode-not-0700, fix=chmod 700 %s" % active,
            self.log.path.read_text(encoding="utf-8"),
        )

    def test_control_refuses_same_all_0755_fleet_and_opens_incident_once(self):
        active = self.codex_home("active", "acct-active")
        peer = self.codex_home("peer", "acct-peer")
        os.chmod(active, 0o755)
        os.chmod(peer, 0o755)
        self.daemon.CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        self.daemon.CONFIG_PATH.write_text(json.dumps({
            "notify": True,
            "codex": {"homes": [str(active), str(peer)]},
        }), encoding="utf-8")
        self.daemon.STATE_PATH.write_text(
            json.dumps(self.daemon.default_state()), encoding="utf-8"
        )
        pointer = self.daemon.CONFIG_ROOT.joinpath("codex-current")
        pointer.write_text(
            str(active) + "\n", encoding="utf-8"
        )
        os.chmod(pointer, 0o600)
        with patch.object(self.daemon, "notify", return_value=True) as notify, \
             patch("builtins.print") as output:
            first = self.daemon.control_codex_home()
            second = self.daemon.control_codex_home()
        self.assertEqual((1, 1), (first, second))
        self.assertEqual(
            '{"status":"refused","reason":"no-quota","nextResetAt":null,"nextResetHome":null,"cause":"quota","loginDeadHomes":[]}',
            output.call_args_list[0].args[0],
        )
        self.assertEqual(1, notify.call_count)

    def test_chmod_re_admits_active_with_cached_usage_same_tick(self):
        active = self.codex_home("active", "acct-active")
        os.chmod(active, 0o755)
        state = self.daemon.default_state()
        config = {"homes": [str(active)]}
        windows = (
            self.daemon.Window("weekly", 42.0, self.daemon.WindowKind.WEEKLY),
        )
        clock = self.daemon.Clock(
            now_wall=lambda: 1000.0,
            now_mono=lambda: 1000.0,
            boot_id="resume-safety",
            process_clock_id="resume-safety",
        )
        self.daemon.record_direct_probe(
            state, self.daemon._provider_key("codex", str(active)),
            1000.0, {}, "success", windows=windows, probe_allowed=True,
            identity="acct-active|", clock=clock,
        )
        before = json.loads(json.dumps(state["probeLedger"]["codex"][str(active)]))
        excluded = self.daemon.switch_target_mode_exclusions(
            "codex", config, state,
            self.daemon.ProviderSnapshot("codex", str(active), tuple()), self.log,
        )
        with patch.object(self.daemon, "run_command") as run:
            self.daemon.collect_codex(
                config, state, 1010.0, self.log, excluded,
                runtime_config={"probing": {"directMinIntervalSeconds": 900}},
                phase_ready=False, clock=clock,
            )
        run.assert_not_called()

        os.chmod(active, 0o700)
        re_admitted = self.daemon.switch_target_mode_exclusions(
            "codex", config, state,
            self.daemon.ProviderSnapshot("codex", str(active), tuple()), self.log,
        )
        with patch.object(self.daemon, "run_command") as run:
            collected = self.daemon.collect_codex(
                config, state, 1020.0, self.log, re_admitted,
                runtime_config={"probing": {"directMinIntervalSeconds": 900}},
                phase_ready=False, clock=clock,
            )
        run.assert_not_called()
        self.assertEqual({}, re_admitted)
        self.assertEqual(42.0, collected.accounts[0].windows[0].used_percent)
        self.assertEqual(1000.0, collected.accounts[0].observed_at)
        after = state["probeLedger"]["codex"][str(active)]
        self.assertEqual(before["cache_identity"], after["cache_identity"])
        self.assertEqual(before["windows"], after["windows"])

class InventoryAndIncidentSeamTests(ResumeSafetyTestCase):
    def setUp(self):
        super().setUp()
        action_patch = patch.object(
            self.daemon, "_run_authorized_claude_action",
            side_effect=self.legacy_authorized_action,
        )
        action_patch.start()
        self.addCleanup(action_patch.stop)

    def test_static_clock_only_fixtures_are_future_at_seeded_berlin_times(self):
        for current, reset_label in (
            ((2026, 9, 4, 14, 0), "4:00pm"),
            ((2026, 9, 4, 23, 30), "11:45pm"),
        ):
            with self.subTest(current=current, reset_label=reset_label):
                fixed_now = datetime(
                    *current, tzinfo=ZoneInfo("Europe/Berlin")
                ).timestamp()
                parsed = self.daemon._parse_claude_reset_text(
                    "resets %s (Europe/Berlin)" % reset_label,
                    fixed_now, 7 * 24 * 60 * 60.0,
                )
                self.assertGreater(parsed, fixed_now)
    def test_main_passes_default_inventory_source_to_tick(self):
        config = {
            "host": {"role": "server"}, "enforce": False, "notify": False,
            "dailyProof": {"enabled": False},
            "claude": {"enabled": False}, "codex": {"enabled": False},
        }
        inventory_source = lambda: {"fixture": {"pid": 42}}
        seen = []

        def record_tick(*_args, **kwargs):
            seen.append(kwargs["inventory_source"])
            self.daemon.STOP_REQUESTED = True
            return {"at": "test", "enforce": False, "decisions": []}

        previous_stop = self.daemon.STOP_REQUESTED
        self.daemon.STOP_REQUESTED = False
        try:
            with patch.object(self.daemon, "ensure_config", return_value=config), \
                 patch.object(self.daemon, "_system_claude_inventory_source", inventory_source), \
                 patch.object(self.daemon, "tick", side_effect=record_tick), \
                 patch.object(self.daemon, "next_poll_delay", return_value=0), \
                 patch.object(self.daemon.signal, "signal"):
                self.assertEqual(0, self.daemon.main([]))
        finally:
            self.daemon.STOP_REQUESTED = previous_stop
        self.assertEqual([inventory_source], seen)

    def test_tick_passes_inventory_to_codex_resume_and_full_panes_to_stuck(self):
        source = inspect.getsource(self.daemon._tick_post_acquisition)
        import ast
        resume_calls = [node for node in ast.walk(ast.parse(source))
                        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                        and node.func.id == "resume_panes"]
        self.assertTrue(resume_calls)
        for call in resume_calls:
            forwarded = next((kw.value for kw in call.keywords
                              if kw.arg == "inventory_source"), None)
            self.assertIsInstance(forwarded, ast.Name)
            self.assertEqual("inventory_source", forwarded.id)
        stuck_call = source[source.index("evaluate_stuck_panes("):]
        self.assertIn("claude_pane_inventory", stuck_call)
        self.assertIn("codex_pane_inventory", stuck_call)

    def test_tick_builds_auth_dead_resume_hits_from_complete_inventories(self):
        source = inspect.getsource(self.daemon._tick_post_acquisition)
        self.assertIn("for hit in codex_pane_inventory", source)
        self.assertIn("for hit in claude_pane_inventory", source)
        self.assertIn('"authDead": True', source)


    def test_orphaned_open_switch_not_landing_incident_resolves_next_tick(self):
        state = self.daemon.default_state()
        iid = self.daemon.incident_id("claude", "2", "switch-not-landing")
        state["incidents"][iid] = {
            "status": "open", "provider": "claude", "subject": "2",
            "kind": "switch-not-landing", "incidentClass": "unlanded",
        }
        self.daemon.scan_unlanded_switches(
            {}, state, {}, 1000.0, self.log, notifications_enabled=False,
        )
        self.assertEqual("resolved", state["incidents"][iid]["status"])
        self.assertEqual("no pending switch", state["incidents"][iid]["resolvedDetail"])

    def test_janitorial_no_pending_resolution_never_delivers_resolve(self):
        state = self.daemon.default_state()
        iid = self.daemon.incident_id("claude", "2", "switch-not-landing")
        state["incidents"][iid] = {
            "status": "open", "provider": "claude", "subject": "2",
            "kind": "switch-not-landing", "class": "unlanded",
            "generation": 1, "openSent": True,
        }
        with patch.object(self.daemon, "notify", return_value=True) as notify:
            self.daemon.scan_unlanded_switches(
                {}, state, {}, 1000.0, self.log, notifications_enabled=True,
            )
        notify.assert_not_called()
        self.assertEqual("resolved", state["incidents"][iid]["status"])
        self.assertEqual("no pending switch", state["incidents"][iid]["resolvedDetail"])

    def test_janitorial_superseded_resolution_never_delivers_resolve(self):
        state = self.daemon.default_state()
        iid = self.daemon.incident_id("codex", "/h/old", "switch-not-landing")
        state["incidents"][iid] = {
            "status": "open", "provider": "codex", "subject": "/h/old",
            "kind": "switch-not-landing", "class": "unlanded",
            "generation": 1, "openSent": True,
        }
        state["pendingSwitch"]["codex"] = {
            "target": "/h/old", "at": 900.0, "reason": "old", "misses": 3,
        }
        with patch.object(self.daemon, "notify", return_value=True) as notify:
            self.daemon.record_pending_switch(
                state, "codex", "/h/new", 1000.0, "new", self.log,
                notifications_enabled=True,
            )
        notify.assert_not_called()
        self.assertEqual("resolved", state["incidents"][iid]["status"])
        self.assertEqual("superseded by /h/new", state["incidents"][iid]["resolvedDetail"])

    def test_janitorial_removed_target_resolution_never_delivers_resolve(self):
        state = self.daemon.default_state()
        iid = self.daemon.incident_id("codex", "/h/old", "switch-not-landing")
        state["incidents"][iid] = {
            "status": "open", "provider": "codex", "subject": "/h/old",
            "kind": "switch-not-landing", "class": "unlanded",
            "generation": 1, "openSent": True,
        }
        state["pendingSwitch"]["codex"] = {
            "target": "/h/old", "at": 900.0, "reason": "old", "misses": 3,
        }
        snapshot = self.daemon.ProviderSnapshot("codex", "/h/live", tuple())
        with patch.object(self.daemon, "notify", return_value=True) as notify:
            self.daemon.drop_ineligible_pending_switches(
                {"codex": {"homes": ["/h/live"]}}, state,
                {"codex": snapshot}, 1000.0, self.log,
            )
        notify.assert_not_called()
        self.assertEqual("resolved", state["incidents"][iid]["status"])
        self.assertEqual("target left the roster", state["incidents"][iid]["resolvedDetail"])


class ReplacementCleanupPaneIdentityTests(ResumeSafetyTestCase):
    """`_cleanup_claude_replacement` never issues a mutable-target tmux read.

    Ported from the Mac lineage (`main` @ede7cf6), where a legacy fold-56
    journal without a stable pane id reached the dispatcher with `pane == ""`
    and `display-message -p -t ""` answered for whichever pane tmux calls
    current.  This lineage already fails closed on that shape; these contracts
    keep it that way, and they pin that `replacementPaneId` -- the Mac-lineage
    legacy journal key, never written by any daemon in this lineage -- does not
    become a second, unpinned source of the cleanup target.
    """

    def _cleanup(self, reservation):
        calls = []

        def command(argv, **_kwargs):
            calls.append(list(argv))
            verb = argv[1] if len(argv) > 1 else ""
            if verb == "display-message":
                # Real tmux answers `-t ""` for the CURRENT pane, rc 0.
                return 0, "%CURRENT\t999\tclaude\t100\t0\n", ""
            if verb == "capture-pane":
                return 0, "\u276f\n", ""
            if verb in ("list-panes", "list-windows", "list-sessions"):
                return 0, "$s\t@repl\t%repl\t101\t0\tclaude\n", ""
            if verb == "show-options":
                return 0, "@subswitch-claude-owner nonce-1\n", ""
            return 0, "", ""

        resolved = SimpleNamespace(
            state="found", object_id="@repl", owner="nonce-1", detail="",
            name="agent",
        )
        retries = []
        state = self.daemon.default_state()
        with patch.object(self.daemon, "run_command", command), \
                patch.object(
                    self.daemon, "_resolve_claude_replacement",
                    return_value=resolved,
                ), \
                patch.object(
                    self.daemon, "_claude_replacement_is_reserved",
                    return_value=True,
                ), \
                patch.object(
                    self.daemon, "_retry_claude_replacement_cleanup",
                    side_effect=lambda *args, **_k: retries.append(args),
                ), \
                patch.object(
                    self.daemon, "_finish_claude_replacement_cleanup",
                    return_value=None,
                ), \
                patch.object(
                    self.daemon, "_persist_claude_replacement_reservations",
                    return_value=None,
                ):
            detail = self.daemon._cleanup_claude_replacement(
                "window", "@repl", reservation, state, self.log, lambda: {},
            )
        return detail, calls, retries

    def _pinned_reservation(self, **overrides):
        reservation = {
            "attemptId": "a", "kind": "window", "objectId": "@repl",
            "ownerMarker": "nonce-1", "replacementPanePid": "101",
            "replacementAgentPid": "101",
            "replacementAgentStartedAt": "birth-101",
            "targetHome": "/tmp/h", "sessionId": self.UUID,
        }
        reservation.update(overrides)
        return reservation

    def test_reservation_without_any_pane_id_fails_closed_with_zero_tmux_calls(self):
        detail, calls, retries = self._cleanup({
            "attemptId": "a", "kind": "window", "objectId": "@repl",
            "ownerMarker": "nonce-1",
        })
        self.assertEqual([], calls)
        self.assertIn("pane identity unavailable", detail)
        self.assertEqual(1, len(retries))
        self.assertEqual("pane-unavailable", retries[0][1])

    def test_legacy_replacement_pane_id_alone_is_not_a_cleanup_target(self):
        """The Mac-lineage legacy key never becomes an unpinned target here."""

        detail, calls, retries = self._cleanup(self._pinned_reservation(
            replacementPaneId="%repl",
        ))
        self.assertEqual([], calls)
        self.assertIn("pane identity unavailable", detail)
        self.assertEqual(1, len(retries))
        self.assertEqual("pane-unavailable", retries[0][1])

    def test_pinned_pane_id_targets_that_pane_and_never_the_current_one(self):
        _detail, calls, _retries = self._cleanup(self._pinned_reservation(
            paneId="%repl",
        ))
        targets = [
            call[call.index("-t") + 1] for call in calls
            if len(call) > 1 and call[1] == "display-message" and "-t" in call
        ]
        self.assertTrue(targets, calls)
        self.assertEqual({"%repl"}, set(targets))
        self.assertNotIn("", targets)
        capture_targets = [
            call[call.index("-t") + 1] for call in calls
            if len(call) > 1 and call[1] == "capture-pane" and "-t" in call
        ]
        self.assertNotIn("", capture_targets)
