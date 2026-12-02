#!/usr/bin/env python3
"""Fold 56: Claude resume replacement is one safe, serialized controller path.

These are deliberately red-first contracts.  They use only daemon seams and a
fixture tmux command; no host tmux, credentials, network, or systemd boundary
is reached.
"""

import ast
import contextlib
import io
import inspect
import json
import os
import random
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tests.test_subswitchd_unit import SubswitchdTestCase


UUID = "123e4567-e89b-12d3-a456-426614174000"
CURRENT_CLAUDE_PROMPT = ("─"*40 + "\n❯\n" + "─"*40
                         + "\n  Fable 5.1 | ctx: 1k/1000k (1%) | main\n")


class FakeMonotonicClock:
    def __init__(self, ready_at=None):
        self.value = 0.0
        self.ready_at = ready_at
        self.sleeps = []

    def monotonic(self):
        return self.value

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.value += seconds


class Fold56ResumeTestCase(SubswitchdTestCase):
    def setUp(self):
        super().setUp()
        # A PID missing from an inventory is proved exited by a direct procfs
        # read; these fixtures model absent sources with an empty procfs.
        proc = Path(self.tempdir.name) / "proc"
        proc.mkdir()
        proc_patch = patch.object(self.daemon, "CLAUDE_PROC_ROOT", proc)
        proc_patch.start()
        self.addCleanup(proc_patch.stop)
        self.authorized_actions = []
        self.old_home = Path(self.tempdir.name) / "claude-old"
        self.target_home = Path(self.tempdir.name) / "claude-target"
        self.old_home.mkdir()
        self.target_home.mkdir()
        # Automatic replacement now requires the destination's interactive
        # onboarding receipt before it can exercise the journal/deadline path.
        (self.target_home / ".claude.json").write_text(
            json.dumps({"hasCompletedOnboarding": True}), encoding="utf-8"
        )
        # Replacement safety requires a uniquely existing destination
        # conversation before cutover, not merely a matching --resume UUID.
        self.target_transcript = (
            self.target_home / "projects" / "-work" / (UUID + ".jsonl")
        )
        self.target_transcript.parent.mkdir(parents=True)
        self.target_transcript.write_text('{"type":"summary"}\n', encoding="utf-8")
        source_transcript = self.old_home / "projects" / "-work" / (UUID + ".jsonl")
        source_transcript.parent.mkdir(parents=True)
        source_transcript.write_bytes(self.target_transcript.read_bytes())
        # Fold 56's fixtures predate the per-action owner and exercise the
        # replacement journal/deadline machinery in isolation.  Preserve their
        # tmux action recording while Fold 57's end-to-end tests exercise the
        # real fresh authorizer and its window.
        self._legacy_action_patch = patch.object(
            self.daemon, "_run_authorized_claude_action",
            side_effect=self._legacy_authorized_action,
        )
        self._legacy_action_patch.start()
        self.addCleanup(self._legacy_action_patch.stop)

    def _legacy_authorized_action(
        self, arguments, _pane, _expected_wall, _kind, **_kwargs,
    ):
        self.authorized_actions.append((list(arguments), _kind))
        readiness = self.daemon.ClaudeResumeReadiness(
            prompt_present=True, bare_prompt=True, spinner_absent=True,
            background_pending=False, expected_wall_current=True,
            pane_pid_pinned=True, agent_pid_pinned=True,
            agent_start_pinned=True, no_direct_children=True,
            target_home_exact=True, uuid_holder_in_pane_tree=True,
            pane_alive=True,
        )
        authorization = self.daemon.ClaudeActionAuthorization(
            True, 0.0, _kind, "bare-prompt", "", readiness,
        )
        return self.daemon.run_command(arguments, timeout=10), authorization

    def config(self, **watcher):
        return {
            "homes": [str(self.old_home), str(self.target_home)],
            "watcher": {
                "autoResume": True,
                "resumeMode": "enforce",
                "resumeReadyTimeoutSeconds": 90,
                **watcher,
            },
        }

    def result(self):
        return self.daemon.PolicyResult(
            (), self.daemon.PolicyState(), (
                self.daemon.AccountEvaluation(
                    "1", True, float("inf"), 100.0, True,
                    five_hour_percent=100.0, universal_blocked=True,
                ),
                self.daemon.AccountEvaluation(
                    "2", True, 0.1, 10.0, False,
                    five_hour_percent=10.0,
                ),
            ),
        )

    def hit(self, fingerprint="fold56-a"):
        return {
            "pane": "%old", "pids": ["10"], "claudePid": "10",
            "pid": "10", "agentStartedAt": 900.0, "tmuxSessionId": "$old",
            "screenCapture": CURRENT_CLAUDE_PROMPT, "home": str(self.old_home),
            "accountId": "1", "session": "forge", "window": "work",
            "windowId": "@old", "cwd": "/work", "authDead": True,
            "fingerprint": fingerprint,
        }

    @staticmethod
    def claude_runtime_argv():
        return [
            "claude", "--resume", UUID,
            "--model", "claude-fable-5-1",
            "--permission-mode", "default",
        ]

    def original_inventory(self):
        return {
            "10": {
                "parent": "1", "argv": self.claude_runtime_argv(),
                "executable": "claude", "start_time": 900.0,
                "environment": ["CLAUDE_CONFIG_DIR=%s" % self.old_home],
                "open_paths": ["/tmp/%s.jsonl" % UUID],
            },
        }

    def replacement_inventory(self):
        return {
            "10": {
                "parent": "1",
                "argv": [
                    "claude", "--resume", UUID,
                    "--model", "claude-fable-5-1",
                    "--permission-mode", "default",
                ],
                "executable": "claude", "start_time": 900.0,
                "environment": ["CLAUDE_CONFIG_DIR=%s" % self.old_home],
                "open_paths": ["/tmp/%s.jsonl" % UUID],
            },
            "100": {"parent": "1", "argv": ["zsh"], "executable": "zsh"},
            "101": {
                "parent": "100", "argv": [
                    "claude", "--resume", UUID,
                    "--model", "claude-fable-5-1",
                    "--permission-mode", "default",
                ],
                "executable": "claude",
                "start_time": 901.0,
                "environment": ["CLAUDE_CONFIG_DIR=%s" % self.target_home],
                "open_paths": ["/tmp/%s.jsonl" % UUID],
            },
        }

    def _run(
        self, ready_at, watcher=None, *, bare=False,
        owner_option_success=True, actual_geometry=None,
    ):
        clock = FakeMonotonicClock(ready_at)
        calls = []
        owner = ""

        def tmux(arguments, **_kwargs):
            nonlocal owner
            probe = self.daemon.acquire_control_lock(timeout_seconds=0)
            self.assertIsNotNone(
                probe, "tmux/readiness subprocess ran while control.lock was held"
            )
            self.daemon.release_control_lock(probe)
            calls.append(list(arguments))
            command = arguments[1]
            if command == "list-sessions":
                return 0, (
                    "$old\tforge\t\n"
                    + ("$new\ttemporary\t%s\n" % owner if owner and bare else "")
                ), ""
            if command == "list-windows":
                return 0, (
                    "@old\t$old\twork\t\n"
                    + (
                        "@new\t$old\ttemporary\t%s\n"
                        % owner if owner and not bare else ""
                    )
                ), ""
            if command in ("new-window", "new-session"):
                if command == "new-session" and actual_geometry is not None:
                    actual_geometry["@new"] = "18x34"
                return 0, (
                    "$new\t@new\t%new\n"
                    if command == "new-session" else "@new\t%new\n"
                ), ""
            if command == "set-option":
                if arguments[2] == "-uw":
                    self.assertEqual(
                        ["tmux", "set-option", "-uw", "-t", "@new", "window-size"],
                        arguments,
                    )
                    return 0, "", ""
                self.assertEqual("@subswitch_owner", arguments[-2])
                if not owner_option_success:
                    return 1, "", "owner option failed"
                owner = arguments[-1]
                return 0, "", ""
            if command == "resize-window":
                self.assertEqual("@new", arguments[arguments.index("-t") + 1])
                if actual_geometry is not None:
                    actual_geometry["@new"] = "140x45"
                return 0, "", ""
            if command == "show-options":
                target = arguments[arguments.index("-t") + 1]
                if target in ("@new", "$new") and owner:
                    return 0, owner + "\n", ""
                return 1, "", "invalid option: @subswitch_owner"
            if command in ("rename-window", "rename-session"):
                return 0, "", ""
            if command == "capture-pane":
                return 0, ("❯\n" if ready_at is not None and clock.value >= ready_at
                              else "✻ Thinking… (compacting)\n"), ""
            if command == "display-message":
                if arguments[-1] == "#{session_id}\t#{window_id}":
                    self.assertEqual("%new", arguments[arguments.index("-t") + 1])
                    return 0, "$new\t@new\n", ""
                if any("#{pane_pid}" in item for item in arguments):
                    return 0, "100\t0\t0\n", ""
                return 0, "%s\n" % owner, ""
            if command in ("kill-window", "kill-session", "kill-pane"):
                return 0, "", ""
            raise AssertionError("unexpected fixture tmux command: %r" % arguments)

        uuid_checks = {"count": 0}

        def uuid_holders(*_args, **_kwargs):
            uuid_checks["count"] += 1
            return [] if uuid_checks["count"] <= 2 else ["101"]

        with patch.object(self.daemon, "run_command", side_effect=tmux), \
             patch.object(self.daemon, "_authorize_claude_resume_observation", return_value=True), \
             patch.object(
                 self.daemon, "_reverify_original_claude_pane",
                 side_effect=(("ready", ""), ("ready", ""), ("gone", "")),
             ), \
             patch.object(self.daemon, "claude_resume_uuid", return_value=("argv", UUID)), \
             patch.object(self.daemon, "_live_claude_processes_with_uuid", side_effect=uuid_holders), \
             patch.object(self.daemon, "_claude_prompt_and_message", return_value=True), \
             patch.object(self.daemon.shutil, "which", return_value="/usr/local/bin/forge-shell"), \
             patch.object(self.daemon.time, "monotonic", side_effect=clock.monotonic), \
             patch.object(self.daemon.time, "sleep", side_effect=clock.sleep):
            state = self.daemon.default_state()
            hit = self.hit()
            if bare:
                hit["paneStartCommand"] = "claude --resume %s" % UUID
            moved = self.daemon.resume_claude_panes(
                [hit], self.result(), self.config(**(watcher or {})),
                state, 1_000.0, True, self.log,
                landed_account="2", inventory_source=self.replacement_inventory,
            )
        return clock, calls, moved, state


class ReplacementDeadlineContracts(Fold56ResumeTestCase):
    def test_owned_detached_replacement_resizes_actual_window_before_readiness(self):
        """`new-session -x/-y` is a requested default, not geometry proof."""

        create = self.daemon.tmux_argv_new_session(
            "replacement", "work", "claude --resume " + UUID,
        )
        self.assertEqual("140", create[create.index("-x") + 1])
        self.assertEqual("45", create[create.index("-y") + 1])
        self.assertEqual(
            ["tmux", "resize-window", "-t", "@new", "-x", "140", "-y", "45"],
            self.daemon.tmux_argv_resize_window("@new"),
        )

        # A detached session under `window-size latest` can have a small live
        # window even though new-session requested 140x45.  The fixture models
        # that distinction: only the authorized resize changes actual geometry.
        actual_geometry = {}
        clock, calls, moved, state = self._run(
            0, bare=True, actual_geometry=actual_geometry,
        )

        self.assertTrue(moved)
        self.assertEqual("140x45", actual_geometry["@new"])
        commands = [call[1] for call in calls]
        self.assertLess(commands.index("set-option"), commands.index("resize-window"))
        readiness_capture_index = next(
            index for index, call in enumerate(calls)
            if call[1] == "capture-pane"
            and call[call.index("-t") + 1] == "%new"
        )
        self.assertLess(commands.index("resize-window"), readiness_capture_index)
        self.assertFalse(any(
            call == ["tmux", "set-option", "-uw", "-t", "@new", "window-size"]
            for call in calls
        ))
        resize_authorizations = [
            (arguments, kind)
            for arguments, kind in self.authorized_actions
            if arguments[1] == "resize-window"
        ]
        self.assertEqual(1, len(resize_authorizations))
        self.assertEqual("create", resize_authorizations[0][1])
        reservation = next(iter(state["claudeReplacementReservations"].values()))
        self.assertTrue(reservation["ownerOptionConfirmed"])
        self.assertTrue(reservation["replacementGeometryReleasePending"])
        self.assertNotIn("replacementGeometryReleasedAt", reservation)
        self.assertEqual([], clock.sleeps)

    def test_owner_option_failure_never_resizes_or_starts_readiness(self):
        _clock, calls, moved, state = self._run(
            0, bare=True, owner_option_success=False,
        )

        self.assertEqual([], moved)
        commands = [call[1] for call in calls]
        self.assertIn("set-option", commands)
        self.assertNotIn("resize-window", commands)
        self.assertFalse(any(
            call[1] == "capture-pane"
            and call[call.index("-t") + 1] == "%new"
            for call in calls
        ))
        self.assertFalse(any(
            arguments[1] == "resize-window"
            for arguments, _kind in self.authorized_actions
        ))
        reservation = next(iter(state["claudeReplacementReservations"].values()))
        self.assertTrue(reservation["ownerOptionSetFailed"])
        self.assertNotIn("ownerOptionConfirmed", reservation)

    def test_default_deadline_is_monotonic_90_seconds_with_two_second_samples(self):
        self.assertEqual(90.0, self.daemon.RESUME_READY_TIMEOUT_SECONDS)
        self.assertEqual(2.0, self.daemon.RESUME_READY_SAMPLE_SECONDS)
        clock, calls, moved, state = self._run(47)

        self.assertEqual([2.0] * 24, clock.sleeps)
        self.assertTrue(moved)
        self.assertTrue(any(item[1] == "kill-pane" and item[-1] == "%old"
                            for item in calls))
        self.assertGreaterEqual(clock.value, 47.0)
        self.assertLessEqual(clock.value, 90.0)
        reservation = next(iter(state["claudeReplacementReservations"].values()))
        self.assertIn("replacementStartedAt", reservation)
        self.assertIn("firstHomeUuidReadyAt", reservation)
        self.assertIn("firstIdleAt", reservation)
        transitions = self.log.path.read_text(encoding="utf-8")
        self.assertEqual(1, transitions.count("readiness started"))
        self.assertEqual(1, transitions.count("readiness home+uuid held"))
        self.assertEqual(1, transitions.count("readiness idle"))

    def test_readiness_timeout_is_bounded_for_every_config_shape(self):
        self.assertEqual(
            600.0,
            self.daemon._resume_ready_timeout({
                "resumeReadyTimeoutSeconds": 86_400,
            }),
        )
        self.assertEqual(
            1.0,
            self.daemon._resume_ready_timeout({
                "resumeReadyTimeoutSeconds": 0,
            }),
        )
        self.assertEqual(
            90.0,
            self.daemon._resume_ready_timeout({
                "resumeReadyTimeoutSeconds": "not-a-number",
            }),
        )

    def test_configured_deadline_override_is_hard_and_preserves_old_pane_on_timeout(self):
        clock, calls, moved, state = self._run(
            None, {"resumeReadyTimeoutSeconds": 6},
        )

        self.assertEqual([2.0, 2.0, 2.0], clock.sleeps)
        self.assertEqual([], moved)
        self.assertFalse(any(item[1] == "kill-pane" and item[-1] == "%old"
                             for item in calls))
        self.assertTrue(any(item[1] == "kill-window" and item[-1] == "@new"
                            for item in calls))
        incident = next(iter(state["incidents"].values()))
        self.assertIn("session=forge", incident["detail"])
        self.assertIn("elapsed=6.0s", incident["detail"])
        self.assertIn(
            "never=promptPresent,barePrompt,spinnerAbsent,idle,ready",
            incident["detail"],
        )
        self.assertIn(
            "manual remedy: subswitchctl resume forge", incident["detail"],
        )
        reservation = next(iter(state["claudeReplacementReservations"].values()))
        self.assertFalse(reservation["finalReadiness"]["barePrompt"])
        self.assertTrue(reservation["finalReadiness"]["targetHome"])
        self.assertTrue(reservation["finalReadiness"]["uuidHeld"])
        self.assertEqual(
            ["promptPresent", "barePrompt", "spinnerAbsent", "idle", "ready"],
            reservation["neverReadyPredicates"],
        )

    def test_never_ready_expires_at_ninety_and_cleans_only_the_replacement(self):
        clock, calls, moved, state = self._run(None)

        self.assertEqual([2.0] * 45, clock.sleeps)
        self.assertEqual(90.0, clock.value)
        self.assertEqual([], moved)
        self.assertFalse(any(
            item[1] == "kill-pane" and item[-1] == "%old" for item in calls
        ))
        self.assertTrue(any(
            item[1] == "kill-window" and item[-1] == "@new" for item in calls
        ))
        reservation = next(iter(state["claudeReplacementReservations"].values()))
        self.assertEqual("cleaned", reservation["status"])

    def test_bare_pane_budget_expiry_cleans_temporary_session_not_original(self):
        clock, calls, moved, state = self._run(
            None, {"resumeReadyTimeoutSeconds": 6}, bare=True,
        )

        self.assertEqual(6.0, clock.value)
        self.assertEqual([], moved)
        self.assertFalse(any(
            item[:2] == ["tmux", "kill-session"] and item[-1] == "forge"
            for item in calls
        ))
        self.assertTrue(any(
            item[:2] == ["tmux", "kill-session"]
            and item[-1] == "$new"
            for item in calls
        ))
        reservation = next(iter(state["claudeReplacementReservations"].values()))
        self.assertEqual("session", reservation["kind"])
        self.assertEqual("cleaned", reservation["status"])

    def test_readiness_at_five_seconds_is_not_sampled_early(self):
        clock, _calls, moved, _state = self._run(5)

        self.assertTrue(moved)
        self.assertEqual([2.0, 2.0, 2.0], clock.sleeps)
        self.assertEqual(6.0, clock.value)


class SharedStrictPredicateContracts(Fold56ResumeTestCase):
    def test_replacement_and_nudge_share_the_same_strict_predicate_table(self):
        rows = (
            ("bare prompt", "❯\n", {}, True),
            ("draft at prompt", "❯ draft reply\n", {}, False),
            ("historical prompt", "❯\nold transcript after it\n", {}, False),
            ("spinner", "❯\n✻ Thinking… (compacting)\n", {}, False),
            ("direct tool child", "❯\n", {"102": {"parent": "101"}}, False),
        )
        for label, capture, children, expected in rows:
            with self.subTest(label=label):
                inventory = {**self.replacement_inventory(), **children}
                with patch.object(
                    self.daemon, "_live_claude_processes_with_uuid",
                    return_value=["101"],
                ):
                    readiness = self.daemon._claude_resume_readiness(
                        capture, "100", False, str(self.target_home), UUID,
                        inventory,
                    )
                self.assertEqual(expected, readiness.ready)

        action_owner = inspect.getsource(
            self.daemon._authorize_claude_action
        )
        verifier = inspect.getsource(self.daemon._verify_claude_replacement)
        self.assertIn("_claude_resume_readiness(", action_owner)
        self.assertIn("_claude_resume_readiness(", verifier)


class ReservationAndFailureContracts(Fold56ResumeTestCase):
    def test_control_lock_defers_every_subprocess_until_the_executor_is_unlocked(self):
        lock = self.daemon.acquire_control_lock()
        try:
            calls = []

            def command(arguments, **_kwargs):
                calls.append(arguments)
                if arguments[1] == "list-windows":
                    return 0, "@old\t$old\twork\t\n", ""
                if arguments[1] == "new-window":
                    return 0, "@new\t%new\n", ""
                return 0, "", ""

            with patch.object(self.daemon, "run_command", side_effect=command), \
                 patch.object(self.daemon, "_authorize_claude_resume_observation", return_value=True), \
                 patch.object(self.daemon, "claude_resume_uuid", return_value=("argv", UUID)), \
                 patch.object(self.daemon, "_live_claude_processes_with_uuid", return_value=[]), \
                 patch.object(self.daemon, "_verify_claude_replacement", return_value=(False, "timeout")):
                self.daemon.resume_claude_panes(
                    [self.hit()], self.result(), self.config(), self.daemon.default_state(),
                    1_000.0, True, self.log, landed_account="2",
                    inventory_source=lambda: {}, control_lock=lock,
                )
            self.assertEqual([], calls)
        finally:
            self.daemon.release_control_lock(lock)

    def test_owned_elsewhere_recent_reservation_is_a_silent_skip_before_tmux(self):
        state = self.daemon.default_state()
        state["claudeReplacementReservations"] = {
            "other-attempt": {
                "attemptId": "other-attempt", "status": "created",
                "sessionId": UUID, "fingerprint": "fold56-a",
                "ownerMarker": "another-daemon", "reservedAt": 999.0,
            },
        }
        calls = []
        with patch.object(self.daemon, "run_command", side_effect=lambda *args, **kwargs: (
            calls.append(args[0]) or (0, "@old\twork\n", "")
        )), patch.object(self.daemon, "_authorize_claude_resume_observation", return_value=True), \
             patch.object(self.daemon, "claude_resume_uuid", return_value=("argv", UUID)), \
             patch.object(self.daemon, "_live_claude_processes_with_uuid", return_value=["99"]):
            moved = self.daemon.resume_claude_panes(
                [self.hit()], self.result(), self.config(), state, 1_000.0, True,
                self.log, landed_account="2", inventory_source=lambda: {},
            )
        self.assertEqual([], moved)
        self.assertEqual([], calls)
        self.assertEqual(0, state["operationalCounters"]["resume_failed"])
        self.assertEqual(
            1, state["operationalCounters"]["resume_skipped_owned_elsewhere"]
        )
        self.assertEqual({}, state["incidents"])

    def test_recent_external_same_uuid_holder_is_owned_elsewhere(self):
        state = self.daemon.default_state()
        inventory = {
            "10": {"parent": "1", "start_time": 100.0},
            "99": {
                "parent": "20", "start_time": 995.0,
                "argv": ["claude", "--resume", UUID],
                "executable": "claude",
            },
        }
        with patch.object(self.daemon, "_authorize_claude_resume_observation", return_value=True), \
             patch.object(self.daemon, "claude_resume_uuid", return_value=("argv", UUID)), \
             patch.object(self.daemon, "_live_claude_processes_with_uuid", return_value=["99"]), \
             patch.object(self.daemon, "run_command") as command:
            moved = self.daemon.resume_claude_panes(
                [self.hit()], self.result(), self.config(), state, 1_000.0, True,
                self.log, landed_account="2", inventory_source=lambda: inventory,
            )
        self.assertEqual([], moved)
        command.assert_not_called()
        self.assertEqual(
            1, state["operationalCounters"]["resume_skipped_owned_elsewhere"]
        )

    def test_same_fingerprint_skip_does_not_recount_or_mutate_its_first_incident(self):
        state = self.daemon.default_state()
        creates = []
        owner = ""
        cleanup_stalls = {"active": True}

        def tmux(arguments, **_kwargs):
            nonlocal owner
            action = arguments[1]
            if action == "list-windows":
                return 0, (
                    "@old\t$old\twork\t\n"
                    + ("@new\t$old\ttemporary\t%s\n" % owner if owner else "")
                ), ""
            if action == "new-window":
                creates.append(arguments)
                return 0, "@new\t%new\n", ""
            if action == "set-option":
                owner = arguments[-1]
                return 0, "", ""
            if action == "show-options":
                if arguments[arguments.index("-t") + 1] == "@new" and owner:
                    return 0, owner + "\n", ""
                return 1, "", "invalid option: @subswitch_owner"
            if action == "rename-window":
                return 0, "", ""
            if action == "kill-window":
                if cleanup_stalls["active"]:
                    return 127, "", "tmux command timed out"
                owner = ""
                return 0, "", ""
            if action == "capture-pane" and arguments[arguments.index("-t") + 1] == "%old":
                # Landing re-authorization captures the original pane; it is at a
                # bare idle prompt in this contract.  Modelled so the landing
                # capture is guarded here instead of stubbed away.
                return 0, "❯\n", ""
            raise AssertionError(arguments)

        config = self.config()
        # This contract is about counters and one incident, never about
        # delivery: the suite arms a fake alert transport process-wide.
        config["_notifyEnabled"] = False
        patches = (
            patch.object(self.daemon, "run_command", side_effect=tmux),
            patch.object(self.daemon, "_authorize_claude_resume_observation", return_value=True),
            patch.object(self.daemon, "claude_resume_uuid", return_value=("argv", UUID)),
            patch.object(self.daemon, "_live_claude_processes_with_uuid", return_value=[]),
            patch.object(self.daemon, "_verify_claude_replacement", return_value=(False, "timeout=90s")),
        )
        with contextlib.ExitStack() as stack:
            for item in patches:
                stack.enter_context(item)
            self.daemon.resume_claude_panes(
                [self.hit()], self.result(), config, state, 1_000.0, True,
                self.log, landed_account="2",
                inventory_source=self.original_inventory,
            )
            incident = next(iter(state["incidents"].values()))
            first_detail, first_updated = incident["detail"], incident["updatedAt"]
            for now in (1_001.0, 1_002.0, 1_003.0, 1_004.0):
                self.daemon.resume_claude_panes(
                    [self.hit()], self.result(), config, state, now, True,
                    self.log, landed_account="2",
                    inventory_source=self.original_inventory,
                )
            self.assertEqual(1, state["operationalCounters"]["resume_failed"])
            self.assertEqual(
                4, state["operationalCounters"]["resume_skipped_attempted"]
            )
            self.assertEqual(first_detail, incident["detail"])
            self.assertEqual(first_updated, incident["updatedAt"])
            cleanup_stalls["active"] = False
            self.daemon.resume_claude_panes(
                [self.hit("fold56-b")], self.result(), config, state, 1_901.0,
                True, self.log, landed_account="2",
                inventory_source=self.original_inventory,
            )
        self.assertEqual(2, len(creates))

    def test_restart_reconciles_only_the_daemons_marked_replacement(self):
        state = self.daemon.default_state()
        reservation = {
            "attemptId": "crashed-attempt", "kind": "window",
            "session": "forge", "name": "subswitch-forge-crashed",
            "ownerMarker": "boot:crashed-attempt", "reservedAt": 900.0,
            "replacementStartedAt": 901.0, "status": "created",
            "objectId": "@new", "paneId": "%new", "sessionId": UUID,
            "fingerprint": "fold56-a", "originalSessionId": "$old",
        }
        state["claudeReplacementReservations"] = {
            reservation["attemptId"]: reservation,
        }
        calls = []

        def tmux(arguments, **_kwargs):
            calls.append(list(arguments))
            if arguments[1] == "list-windows":
                return 0, (
                    "@old\t$old\twork\t\n"
                    "@new\t$old\tsubswitch-forge-crashed\t"
                    "boot:crashed-attempt\n"
                ), ""
            if arguments[1] == "show-options":
                if arguments[arguments.index("-t") + 1] == "@new":
                    return 0, "boot:crashed-attempt\n", ""
                return 1, "", "invalid option: @subswitch_owner"
            if arguments[1] == "kill-window":
                return 0, "", ""
            raise AssertionError(arguments)

        with patch.object(self.daemon, "run_command", side_effect=tmux):
            cleaned = self.daemon.reconcile_claude_replacement_reservations(
                state, self.log,
            )

        self.assertEqual(1, cleaned)
        self.assertEqual("cleaned", reservation["status"])
        kills = [item[-1] for item in calls if item[1] == "kill-window"]
        self.assertEqual(["@new"], kills)
        self.assertNotIn("@old", kills)

    def test_resume_failure_without_a_session_has_no_runnable_remedy(self):
        state = self.daemon.default_state()
        hit = self.hit()
        hit.pop("session")
        self.daemon._resume_failed(
            "claude", hit, UUID,
            "elapsed=90.0s predicate=barePrompt",
            state, 1_000.0, self.log, False,
        )
        incident = next(iter(state["incidents"].values()))
        self.assertIn("session=unknown", incident["detail"])
        self.assertNotIn("manual remedy:", incident["detail"])
        self.assertEqual("", incident["operatorCommand"])


class ResumeControlAndPackagingContracts(Fold56ResumeTestCase):
    def test_subswitchctl_resume_dispatches_a_session_or_pane(self):
        with patch.object(self.daemon, "control_resume", return_value=0) as resume, \
             contextlib.redirect_stdout(io.StringIO()), \
             contextlib.redirect_stderr(io.StringIO()):
            result = self.daemon.control_main(["resume", "forge"])
        self.assertEqual(0, result)
        resume.assert_called_once_with("forge")


    def test_scoped_codex_scan_never_captures_an_unrelated_pane(self):
        captures = []
        listing = (
            "%wanted\tcodex-x86_64-linux\t10\t40\twanted\n"
            "%other\tcodex-x86_64-linux\t20\t40\tother\n"
        )

        def tmux(arguments, **_kwargs):
            if arguments[1] == "list-panes":
                return 0, listing, ""
            if arguments[1] == "capture-pane":
                captures.append(arguments[-1])
                return 0, "ERROR: %s\n›\n" % self.daemon.USAGE_LIMIT_TEXT, ""
            raise AssertionError(arguments)

        with patch.object(self.daemon, "run_command", side_effect=tmux), \
             patch.object(self.daemon, "pane_codex_session", return_value=UUID), \
             patch.object(self.daemon, "_pane_codex_home", return_value="/codex/wanted"), \
             patch.object(self.daemon, "_pane_agent_pid", return_value="10"):
            hits = self.daemon.scan_codex_panes(
                self.daemon.default_state(), 1_000.0, self.log,
                inventory_source=lambda: {},
                config={"_resumeSubject": "wanted"},
            )

        self.assertEqual(["%wanted"], captures)
        self.assertEqual(["%wanted"], [hit["pane"] for hit in hits])

    def test_forge_entrypoint_is_thin_and_packaging_cannot_enable_the_retired_timer(self):
        root = Path(__file__).resolve().parents[1]
        wrapper = (root / "integration" / "forge" / "forge-unstick").read_text(encoding="utf-8")
        self.assertIn("exec", wrapper)
        self.assertIn("subswitchctl resume", wrapper)
        for forbidden in ("cswap", "tmux", "kill-window", "kill-session", "sleep "):
            self.assertNotIn(forbidden, wrapper)
        retirement = (root / "integration" / "forge" / "README.md").read_text(encoding="utf-8")
        self.assertIn("systemctl --user disable --now forge-unstick.timer", retirement)
        self.assertIn("proven enforce resume", retirement.lower())
        for path in (root / "install.sh", root / "uninstall.sh"):
            self.assertNotIn(
                "enable --now forge-unstick.timer",
                path.read_text(encoding="utf-8"), path,
            )


class CutoverJournalContracts(Fold56ResumeTestCase):
    def test_failed_original_session_kill_reprobes_and_leaves_one_uuid_holder(self):
        for (
            original_gone, cleanup_stalls, lookup_stalls,
            expected_status, expected_resumed,
        ) in (
            (False, False, False, "rolled-back", 0),
            (True, False, False, "completed-with-note", 1),
            (False, True, False, "created", 0),
            (False, True, True, "created", 0),
        ):
            with self.subTest(
                original_gone=original_gone, cleanup_stalls=cleanup_stalls,
                lookup_stalls=lookup_stalls,
            ):
                stall = {"active": cleanup_stalls}
                lookup = {"active": False}
                state = self.daemon.default_state()
                self.daemon.atomic_write(
                    self.daemon.STATE_PATH, json.dumps(state) + "\n"
                )
                hit = self.hit()
                hit["paneStartCommand"] = "claude --resume %s" % UUID
                sessions = {"$old": "forge"}
                calls = []
                owner = ""

                def tmux(arguments, **_kwargs):
                    nonlocal owner
                    calls.append(list(arguments))
                    action = arguments[1]
                    if action == "list-sessions":
                        if lookup["active"]:
                            return 127, "", "tmux command timed out"
                        return 0, "".join(
                            "%s\t%s\t%s\n" % (
                                identifier, name,
                                owner if identifier == "$replacement" else "",
                            )
                            for identifier, name in sorted(sessions.items())
                        ), ""
                    if action == "new-session":
                        name = arguments[arguments.index("-s") + 1]
                        sessions["$replacement"] = name
                        return 0, "$replacement\t@replacement\t%replacement\n", ""
                    if action == "resize-window":
                        self.assertEqual("@replacement", arguments[arguments.index("-t") + 1])
                        return 0, "", ""
                    if action == "set-option":
                        owner = arguments[-1]
                        return 0, "", ""
                    if action == "show-options":
                        if arguments[arguments.index("-t") + 1] == "$replacement" and owner:
                            return 0, owner + "\n", ""
                        return 1, "", "invalid option: @subswitch_owner"
                    if action == "list-panes":
                        if "-t" in arguments and "$old" not in sessions:
                            return 1, "", "can't find pane: %old"
                        return 0, (
                            "$old\t@old\t%old\t10\t0\n"
                            if "$old" in sessions else ""
                        ), ""
                    if action == "display-message":
                        if arguments[-1] == "#{session_id}\t#{window_id}":
                            self.assertIn("%replacement", arguments)
                            return 0, "$replacement\t@replacement\n", ""
                        self.assertIn("%old", arguments)
                        if "$old" not in sessions:
                            return 1, "", "can't find pane: %old"
                        return 0, "%old\n", ""
                    if action == "capture-pane":
                        return 0, "❯\n", ""
                    if action == "kill-pane":
                        self.assertEqual("%old", arguments[-1])
                        if original_gone:
                            sessions.pop("$old", None)
                        return 127, "", "tmux command timed out"
                    if action == "kill-session":
                        target = arguments[-1]
                        if target == "$old":
                            if original_gone:
                                sessions.pop(target, None)
                            return 127, "", "tmux command timed out"
                        if stall["active"]:
                            return 127, "", "tmux command timed out"
                        sessions.pop(target, None)
                        return 0, "", ""
                    if action == "rename-session":
                        target = arguments[arguments.index("-t") + 1]
                        new_name = arguments[-1]
                        target_id = next(
                            (
                                identifier for identifier, name in sessions.items()
                                if identifier == target or name == target
                            ),
                            target,
                        )
                        sessions[target_id] = new_name
                        return 0, "", ""
                    raise AssertionError(arguments)

                inventory = {
                    "10": {
                        "parent": "1", "argv": self.claude_runtime_argv(),
                        "executable": "claude", "start_time": 900.0,
                        "environment": [
                            "CLAUDE_CONFIG_DIR=%s" % self.old_home
                        ],
                        "open_paths": ["/tmp/%s.jsonl" % UUID],
                    },
                }
                config = self.config()
                config["_notifyEnabled"] = False
                with patch.object(self.daemon, "run_command", side_effect=tmux), \
                     patch.object(self.daemon, "_authorize_claude_resume_observation", return_value=True), \
                     patch.object(self.daemon, "claude_resume_uuid", return_value=("argv", UUID)), \
                     patch.object(self.daemon, "_verify_claude_replacement", return_value=(True, "ready")), \
                     patch.object(self.daemon, "_claude_prompt_and_message", return_value=True), \
                     patch.object(self.daemon.shutil, "which", return_value="/usr/local/bin/forge-shell"), \
                     patch.object(
                         self.daemon.uuid, "uuid4",
                         return_value=SimpleNamespace(hex="d1d2d3d4" + "0" * 24),
                     ):
                    moved = self.daemon.resume_claude_panes(
                        [hit], self.result(), config, state, 1_000.0, True,
                        self.log, landed_account="2",
                        inventory_source=lambda: inventory,
                    )
                    reservation = next(iter(
                        state["claudeReplacementReservations"].values()
                    ))
                    if original_gone:
                        # The replacement has already handed off, so the
                        # deferred geometry release may now reconcile once.
                        self.daemon.reconcile_claude_replacement_reservations(
                            state, self.log,
                        )
                        self.assertNotIn(
                            "replacementGeometryReleasePending", reservation,
                        )
                    stable_sessions = dict(sessions)
                    stable_reservation = dict(reservation)
                    for _tick in range(3):
                        self.daemon.reconcile_claude_replacement_reservations(
                            state, self.log,
                        )
                        self.assertEqual(stable_sessions, sessions)
                        self.assertEqual(stable_reservation, reservation)

                self.assertEqual(expected_status, reservation["status"])
                self.assertEqual(expected_resumed, bool(moved))
                # Dispatch/Enter only transfers ownership; it cannot credit a
                # resumed pane before its exact transcript shows model work.
                self.assertEqual(0, state["operationalCounters"]["panes_resumed"])
                self.assertEqual(
                    3,
                    len([
                        call for call in calls
                        if call[1] == "list-panes" and call[-1] == (
                            "#{session_id}\t#{window_id}\t#{pane_id}\t"
                            "#{pane_pid}\t#{pane_dead}"
                        )
                    ]),
                )
                if cleanup_stalls:
                    # Both holders are alive while the transport stalls, so
                    # the record must stay actionable instead of stranding
                    # them in a terminal status.
                    self.assertTrue(reservation["rollbackPending"])
                    self.assertEqual(
                        "cleanup-failed", reservation["cleanupStatus"],
                    )
                    self.assertEqual(2, len(sessions))
                    self.assertEqual(
                        "fold56-a",
                        state["claudePanes"]["%old"]["resumeAttemptFingerprint"],
                    )
                    if lookup_stalls:
                        lookup["active"] = True
                        with patch.object(
                            self.daemon, "run_command", side_effect=tmux,
                        ):
                            self.daemon.reconcile_claude_replacement_reservations(
                                state, self.log, time.time() + 3_600.0,
                            )
                        self.assertEqual("created", reservation["status"])
                        self.assertEqual(
                            "lookup-unreadable", reservation["cleanupStatus"],
                        )
                        self.assertTrue(reservation["rollbackPending"])
                        self.assertEqual(2, len(sessions))
                        lookup["active"] = False
                    stall["active"] = False
                    with patch.object(
                        self.daemon, "run_command", side_effect=tmux,
                    ):
                        self.daemon.reconcile_claude_replacement_reservations(
                            state, self.log, time.time() + 3_600.0,
                        )
                    self.assertEqual("rolled-back", reservation["status"])
                    self.assertIn(
                        "replacement removed by reconciliation",
                        reservation["completionNote"],
                    )
                    self.assertNotIn(
                        "resumeAttemptFingerprint",
                        state["claudePanes"]["%old"],
                    )
                self.assertEqual(1, len(sessions))
                self.assertEqual("forge", next(iter(sessions.values())))
                if original_gone:
                    self.assertEqual(
                        ["$replacement"],
                        [
                            call[call.index("-t") + 1]
                            for call in calls if call[1] == "rename-session"
                        ],
                    )
                    self.assertEqual(0, state["operationalCounters"]["resume_failed"])
                else:
                    self.assertEqual(1, state["operationalCounters"]["resume_failed"])
                    self.assertTrue(any(
                        "original removal command did not prove absence" in str(
                            incident.get("detail") or ""
                        )
                        for incident in state["incidents"].values()
                    ))
                    retry_allowed, _reason = self.daemon._resume_attempt_allowed(
                        state["claudePanes"]["%old"], UUID, "fold56-a", 1_901.0,
                    )
                    self.assertTrue(retry_allowed)

    def test_unreadable_original_after_failed_kill_removes_nothing(self):
        for original_landed, expected_status in (
            (False, "rolled-back"),
            (True, "completed-recovered"),
        ):
            with self.subTest(original_landed=original_landed):
                state = self.daemon.default_state()
                self.daemon.atomic_write(
                    self.daemon.STATE_PATH, json.dumps(state) + "\n"
                )
                hit = self.hit()
                hit["paneStartCommand"] = "claude --resume %s" % UUID
                sessions = {"$old": "forge"}
                readable = {"active": True}
                calls = []
                owner = ""

                def tmux(arguments, **_kwargs):
                    nonlocal owner
                    calls.append(list(arguments))
                    action = arguments[1]
                    if action == "list-sessions":
                        return 0, "".join(
                            "%s\t%s\t%s\n" % (
                                identifier, name,
                                owner if identifier == "$replacement" else "",
                            )
                            for identifier, name in sorted(sessions.items())
                        ), ""
                    if action == "new-session":
                        name = arguments[arguments.index("-s") + 1]
                        sessions["$replacement"] = name
                        return 0, "$replacement\t@replacement\t%replacement\n", ""
                    if action == "resize-window":
                        self.assertEqual("@replacement", arguments[arguments.index("-t") + 1])
                        return 0, "", ""
                    if action == "set-option":
                        owner = arguments[-1]
                        return 0, "", ""
                    if action == "show-options":
                        if arguments[arguments.index("-t") + 1] == "$replacement" and owner:
                            return 0, owner + "\n", ""
                        return 1, "", "invalid option: @subswitch_owner"
                    if action == "list-panes":
                        if "-t" in arguments and "$old" not in sessions:
                            return 1, "", "can't find pane: %old"
                        if not readable["active"]:
                            return 127, "", "tmux command timed out"
                        return 0, (
                            "$old\t@old\t%old\t10\t0\n"
                            if "$old" in sessions else ""
                        ), ""
                    if action == "display-message":
                        self.assertIn("%old", arguments)
                        if "$old" not in sessions:
                            return 1, "", "can't find pane: %old"
                        return 0, "%old\n", ""
                    if action == "capture-pane":
                        return 0, "❯\n", ""
                    if action == "kill-pane":
                        self.assertEqual("%old", arguments[-1])
                        readable["active"] = False
                        if original_landed:
                            sessions.pop("$old", None)
                        return 127, "", "tmux command timed out"
                    if action == "kill-session":
                        target = arguments[-1]
                        if target == "$old":
                            readable["active"] = False
                            if original_landed:
                                sessions.pop(target, None)
                            return 127, "", "tmux command timed out"
                        sessions.pop(target, None)
                        return 0, "", ""
                    if action == "rename-session":
                        target = arguments[arguments.index("-t") + 1]
                        sessions[target] = arguments[-1]
                        return 0, "", ""
                    raise AssertionError(arguments)

                inventory = {
                    "10": {
                        "parent": "1", "argv": self.claude_runtime_argv(),
                        "executable": "claude", "start_time": 900.0,
                        "environment": [
                            "CLAUDE_CONFIG_DIR=%s" % self.old_home
                        ],
                        "open_paths": ["/tmp/%s.jsonl" % UUID],
                    },
                }
                config = self.config()
                config["_notifyEnabled"] = False
                with patch.object(self.daemon, "run_command", side_effect=tmux), \
                     patch.object(self.daemon, "_authorize_claude_resume_observation", return_value=True), \
                     patch.object(self.daemon, "claude_resume_uuid", return_value=("argv", UUID)), \
                     patch.object(self.daemon, "_verify_claude_replacement", return_value=(True, "ready")), \
                     patch.object(self.daemon, "_claude_prompt_and_message", return_value=True), \
                     patch.object(self.daemon.shutil, "which", return_value="/usr/local/bin/forge-shell"), \
                     patch.object(
                         self.daemon.uuid, "uuid4",
                         return_value=SimpleNamespace(hex="d1d2d3d4" + "0" * 24),
                     ):
                    moved = self.daemon.resume_claude_panes(
                        [hit], self.result(), config, state, 1_000.0, True,
                        self.log, landed_account="2",
                        inventory_source=lambda: inventory,
                    )
                    reservation = next(iter(
                        state["claudeReplacementReservations"].values()
                    ))

                    self.assertEqual([], moved)
                    self.assertEqual("cutover", reservation["status"])
                    self.assertTrue(reservation["originalUnreadable"])
                    self.assertTrue(reservation["rollbackPending"])
                    self.assertEqual(1 if original_landed else 2, len(sessions))
                    self.assertEqual(
                        ["%old"],
                        [call[-1] for call in calls if call[1] == "kill-pane"],
                    )

                    self.daemon.reconcile_claude_replacement_reservations(
                        state, self.log, time.time() + 3_600.0,
                        inventory_source=lambda: inventory,
                    )
                    self.assertEqual(1 if original_landed else 2, len(sessions))
                    self.assertEqual("cutover", reservation["status"])
                    self.assertTrue(reservation["originalUnreadable"])

                    readable["active"] = True
                    self.daemon.reconcile_claude_replacement_reservations(
                        state, self.log, time.time() + 3_600.0,
                        inventory_source=lambda: inventory,
                    )

                self.assertEqual(expected_status, reservation["status"])
                self.assertNotIn("originalUnreadable", reservation)
                self.assertEqual(1, len(sessions))
                self.assertEqual(["forge"], list(sessions.values()))

    def test_rename_failure_stays_cutover_until_reconcile_reclaims_name(self):
        state = self.daemon.default_state()
        hit = self.hit()
        hit["paneStartCommand"] = "claude --resume %s" % UUID
        sessions = {"$old": "forge"}
        calls = []
        owner = ""
        replacement_name = ""
        rename_attempts = 0

        def tmux(arguments, **_kwargs):
            nonlocal owner, replacement_name, rename_attempts
            calls.append(list(arguments))
            action = arguments[1]
            if action == "list-sessions":
                return 0, "".join(
                    identifier + "\t" + name + "\t" + (
                        owner if identifier == "$replacement" else ""
                    ) + "\n"
                    for identifier, name in sorted(sessions.items())
                ), ""
            if action == "new-session":
                replacement_name = arguments[arguments.index("-s") + 1]
                sessions["$replacement"] = replacement_name
                return 0, "$replacement\t@replacement\t%replacement\n", ""
            if action == "resize-window":
                self.assertEqual("@replacement", arguments[arguments.index("-t") + 1])
                return 0, "", ""
            if action == "set-option":
                owner = arguments[-1]
                return 0, "", ""
            if action == "show-options":
                if arguments[arguments.index("-t") + 1] == "$replacement" and owner:
                    return 0, owner + "\n", ""
                return 1, "", "invalid option: @subswitch_owner"
            if action == "kill-pane":
                self.assertEqual("%old", arguments[-1])
                sessions.pop("$old", None)
                return 0, "", ""
            if action == "kill-session":
                sessions.pop(arguments[-1], None)
                return 0, "", ""
            if action == "rename-session":
                rename_attempts += 1
                if rename_attempts == 1:
                    return 1, "", "duplicate session: forge"
                sessions[arguments[arguments.index("-t") + 1]] = arguments[-1]
                return 0, "", ""
            if action == "capture-pane" and arguments[arguments.index("-t") + 1] == "%old":
                # Landing re-authorization captures the original pane; it is at a
                # bare idle prompt in this contract.  Modelled so the landing
                # capture is guarded here instead of stubbed away.
                return 0, "❯\n", ""
            raise AssertionError(arguments)

        with patch.object(self.daemon, "run_command", side_effect=tmux), \
             patch.object(self.daemon, "_authorize_claude_resume_observation", return_value=True), \
             patch.object(
                 self.daemon, "_reverify_original_claude_pane",
                 side_effect=(("ready", ""), ("ready", ""), ("gone", "")),
             ), \
             patch.object(self.daemon, "claude_resume_uuid", return_value=("argv", UUID)), \
             patch.object(self.daemon, "_live_claude_processes_with_uuid", return_value=[]), \
             patch.object(
                 self.daemon, "_verify_claude_replacement",
                 side_effect=lambda *_args, **_kwargs: (
                     sessions.update({"$old": "archived-forge", "$intruder": "forge"})
                     or (True, "ready")
                 ),
             ), \
             patch.object(self.daemon, "_claude_prompt_and_message", return_value=True), \
             patch.object(self.daemon.shutil, "which", return_value="/usr/local/bin/forge-shell"):
            moved = self.daemon.resume_claude_panes(
                [hit], self.result(), self.config(), state, 1_000.0, True,
                self.log, landed_account="2",
                inventory_source=self.original_inventory,
            )
            reservation = next(iter(
                state["claudeReplacementReservations"].values()
            ))
            self.assertEqual("cutover", reservation["status"])
            self.assertEqual([], moved)
            self.assertEqual(
                1, state["operationalCounters"]["resume_failed"]
            )
            sessions.pop("$intruder")
            self.daemon.reconcile_claude_replacement_reservations(
                state, self.log, inventory_source=self.replacement_inventory,
            )

        self.assertFalse(moved)
        self.assertEqual("completed-recovered", reservation["status"])
        self.assertEqual("forge", sessions.get("$replacement"))
        self.assertNotIn("$old", sessions)
        self.assertNotIn("forge", [
            item[-1] for item in calls if item[1] == "kill-session"
        ])
        self.assertEqual(
            [["tmux", "kill-pane", "-t", "%old"]],
            [item for item in calls if item[1] == "kill-pane"],
        )
        self.assertEqual(2, rename_attempts)
        # Session-name recovery does not prove that the handoff did work.
        self.assertEqual(0, state["operationalCounters"]["panes_resumed"])

    def test_terminal_replacement_reservations_are_aged_and_capped_per_home(self):
        state = self.daemon.default_state()
        ledger = state["claudeReplacementReservations"]
        now = 2_000_000.0
        for index in range(70):
            ledger["old-%02d" % index] = {
                "attemptId": "old-%02d" % index,
                "status": "completed",
                "home": "/claude/a",
                "completedAt": now - 60.0 - index,
            }
        ledger["expired"] = {
            "attemptId": "expired", "status": "rolled-back",
            "home": "/claude/a",
            "completedAt": now - 14 * 24 * 60 * 60.0,
        }
        ledger["active"] = {
            "attemptId": "active", "status": "cutover",
            "home": "/claude/a", "cutoverAt": now - 30 * 24 * 60 * 60.0,
        }

        removed = self.daemon._prune_claude_replacement_reservations(
            state, now,
        )

        self.assertEqual(7, removed)
        self.assertIn("active", ledger)
        self.assertNotIn("expired", ledger)
        self.assertEqual(64, len([
            entry for entry in ledger.values()
            if entry.get("status") == "completed"
        ]))
        self.assertTrue(
            self.daemon._has_actionable_claude_replacement_reservations(state)
        )
        ledger["active"]["status"] = "completed"
        self.assertFalse(
            self.daemon._has_actionable_claude_replacement_reservations(state)
        )
        self.assertFalse(
            self.daemon._claude_resume_executor_needed([], state)
        )
        self.assertTrue(
            self.daemon._claude_resume_executor_needed([self.hit()], state)
        )

    def test_reconcile_waits_for_the_readiness_budget_before_reaping(self):
        state = self.daemon.default_state()
        reservation = {
            "attemptId": "in-flight", "status": "created", "kind": "session",
            "session": "forge", "name": "subswitch-forge-e1e2e3e4",
            "objectId": "$replacement", "ownerMarker": "in-flight",
            "paneId": "%replacement",
            "replacementStartedAt": 1_000.0, "readyTimeoutSeconds": 90,
        }
        state["claudeReplacementReservations"]["in-flight"] = reservation
        self.daemon.atomic_write(
            self.daemon.STATE_PATH, json.dumps(state) + "\n"
        )
        calls = []

        def tmux(arguments, **_kwargs):
            calls.append(list(arguments))
            action = arguments[1]
            if action == "list-sessions":
                return 0, (
                    "$old\tforge\t\n"
                    "$replacement\tsubswitch-forge-e1e2e3e4\tin-flight\n"
                ), ""
            if action == "show-options":
                if arguments[arguments.index("-t") + 1] == "$replacement":
                    return 0, "in-flight\n", ""
                return 1, "", "invalid option: @subswitch_owner"
            if action == "kill-session":
                return 0, "", ""
            raise AssertionError(arguments)

        with patch.object(self.daemon, "run_command", side_effect=tmux):
            self.daemon.reconcile_claude_replacement_reservations(
                state, self.log, 1_089.0,
            )
            self.assertEqual([], calls)
            self.assertEqual("created", reservation["status"])
            self.daemon.reconcile_claude_replacement_reservations(
                state, self.log, 1_091.0,
            )

        self.assertEqual("cleaned", reservation["status"])
        self.assertIn(["tmux", "kill-session", "-t", "$replacement"], calls)

    def test_cutover_recovery_without_a_tmux_server_becomes_terminal(self):
        state = self.daemon.default_state()
        reservation = {
            "attemptId": "gone", "status": "cutover", "kind": "session",
            "session": "forge", "name": "subswitch-forge-f1f2f3f4",
            "objectId": "$replacement", "ownerMarker": "gone",
        }
        state["claudeReplacementReservations"]["gone"] = reservation
        self.daemon.atomic_write(
            self.daemon.STATE_PATH, json.dumps(state) + "\n"
        )
        calls = []

        def tmux(arguments, **_kwargs):
            calls.append(list(arguments))
            return 1, "", "no server running on /tmp/tmux-1000/default"

        with patch.object(self.daemon, "run_command", side_effect=tmux):
            for _tick in range(3):
                self.daemon.reconcile_claude_replacement_reservations(
                    state, self.log, 2_000.0,
                )

        self.assertEqual("cutover", reservation["status"])
        self.assertTrue(
            self.daemon._has_actionable_claude_replacement_reservations(state)
        )
        self.assertEqual(
            3, len([call for call in calls if call[1] == "list-sessions"])
        )
        self.assertFalse(any(call[1] == "kill-session" for call in calls))

    def test_restart_finalizes_a_live_cutover_without_killing_it(self):
        state = self.daemon.default_state()
        reservation = {
            "attemptId": "cutover-live", "kind": "window",
            "session": "forge", "name": "temporary-name",
            "ownerMarker": "boot:cutover-live", "status": "cutover",
            "objectId": "@replacement", "paneId": "%replacement",
            "sessionId": UUID, "originalObjectId": "@old",
            "originalSessionId": "$old",
        }
        state["claudeReplacementReservations"] = {"cutover-live": reservation}
        calls = []

        def tmux(arguments, **_kwargs):
            calls.append(list(arguments))
            if arguments[1] == "list-windows":
                return 0, (
                    "@replacement\t$other\twork\t"
                    "boot:cutover-live\n"
                ), ""
            if arguments[1] == "show-options":
                return 0, "boot:cutover-live\n", ""
            raise AssertionError(arguments)

        with patch.object(self.daemon, "run_command", side_effect=tmux):
            self.daemon.reconcile_claude_replacement_reservations(state, self.log)

        self.assertEqual("completed-recovered", reservation["status"])
        self.assertFalse(any(item[1].startswith("kill-") for item in calls))

    def test_restart_records_incident_for_dead_cutover_without_killing_anything(self):
        state = self.daemon.default_state()
        reservation = {
            "attemptId": "cutover-dead", "kind": "window",
            "session": "forge", "name": "temporary-name",
            "ownerMarker": "boot:cutover-dead", "status": "cutover",
            "objectId": "@replacement", "paneId": "%replacement",
            "sessionId": UUID, "originalObjectId": "@old",
            "originalSessionId": "$old",
        }
        state["claudeReplacementReservations"] = {"cutover-dead": reservation}
        calls = []

        def tmux(arguments, **_kwargs):
            calls.append(list(arguments))
            if arguments[1] == "list-windows":
                return 0, "@other\t$old\twork\t\n", ""
            if arguments[1] == "list-panes":
                self.assertIn("@replacement", arguments)
                return 1, "", "can't find window: @replacement"
            raise AssertionError(arguments)

        with patch.object(self.daemon, "run_command", side_effect=tmux):
            self.daemon.reconcile_claude_replacement_reservations(state, self.log)

        self.assertEqual("cutover-incident", reservation["status"])
        self.assertTrue(any(
            incident.get("kind") == "resume-cutover"
            for incident in state["incidents"].values()
        ))
        self.assertFalse(any(item[1].startswith("kill-") for item in calls))

    def test_created_window_reconcile_prefers_object_id_after_rename(self):
        state = self.daemon.default_state()
        reservation = {
            "attemptId": "renamed-window", "kind": "window",
            "session": "forge", "name": "temporary-name",
            "ownerMarker": "boot:renamed-window", "status": "created",
            "objectId": "@replacement", "paneId": "%replacement",
            "sessionId": UUID, "originalSessionId": "$old",
        }
        state["claudeReplacementReservations"] = {"renamed-window": reservation}
        calls = []

        def tmux(arguments, **_kwargs):
            calls.append(list(arguments))
            if arguments[1] == "list-windows":
                return 0, (
                    "@replacement\t$other\twork\t"
                    "boot:renamed-window\n"
                ), ""
            if arguments[1] == "show-options":
                return 0, "boot:renamed-window\n", ""
            if arguments[1] == "kill-window":
                return 0, "", ""
            raise AssertionError(arguments)

        with patch.object(self.daemon, "run_command", side_effect=tmux):
            cleaned = self.daemon.reconcile_claude_replacement_reservations(
                state, self.log,
            )

        self.assertEqual(1, cleaned)
        self.assertEqual("cleaned", reservation["status"])
        self.assertIn(["tmux", "kill-window", "-t", "@replacement"], calls)

    def test_expired_owned_elsewhere_orphan_is_cleaned_then_identity_can_retry(self):
        state = self.daemon.default_state()
        reservation = {
            "attemptId": "expired-orphan", "kind": "window",
            "session": "forge", "name": "temporary-name",
            "ownerMarker": "boot:expired-orphan", "status": "created",
            "objectId": "@replacement", "paneId": "%replacement",
            "sessionId": UUID, "fingerprint": "fold56-a",
            "originalPaneId": "%old", "originalSessionId": "$old",
            "replacementStartedAt": 1.0,
        }
        state["claudeReplacementReservations"] = {"expired-orphan": reservation}
        state["claudePanes"]["%old"] = {
            "resumeAttemptFingerprint": "fold56-a",
        }
        inventory = {
            "100": {"parent": "1"},
            "101": {"parent": "100"},
        }
        calls = []

        def tmux(arguments, **_kwargs):
            calls.append(list(arguments))
            if arguments[1] == "display-message" and arguments[-1] == "#{pane_id}\t#{pane_pid}":
                return 0, "%replacement\t100\n", ""
            if arguments[1] == "list-windows":
                return 0, (
                    "@replacement\t$other\twork\t"
                    "boot:expired-orphan\n"
                ), ""
            if arguments[1] == "show-options":
                return 0, "boot:expired-orphan\n", ""
            if arguments[1] == "kill-window":
                return 0, "", ""
            raise AssertionError(arguments)

        with patch.object(self.daemon, "run_command", side_effect=tmux):
            removed = self.daemon._cleanup_expired_owned_elsewhere_orphan(
                state, reservation, {"101"}, inventory, self.log,
            )

        self.assertEqual({"101"}, removed)
        self.assertEqual("cleaned", reservation["status"])
        allowed, _ = self.daemon._resume_attempt_allowed(
            state["claudePanes"]["%old"], UUID, "fold56-a", 1_000.0,
        )
        self.assertTrue(allowed)

    def test_original_identity_recheck_distinguishes_changed_from_gone(self):
        reservation = {
            "originalSessionId": "$old", "originalWindowId": "@old",
            "originalPaneId": "%old", "originalPanePid": "10",
            "originalAgentPid": "10", "originalAgentStartedAt": 900.0,
        }
        hit = self.hit()
        inventory = {
            "10": {
                "parent": "1", "argv": self.claude_runtime_argv(),
                "executable": "claude", "start_time": 900.0,
                "environment": ["CLAUDE_CONFIG_DIR=%s" % self.old_home],
                "open_paths": ["/tmp/%s.jsonl" % UUID],
            },
        }

        def matching(arguments, **_kwargs):
            if arguments[1] == "list-panes":
                return 0, "$old\t@old\t%old\t10\t0\n", ""
            if arguments[1] == "capture-pane":
                return 0, "❯\n", ""
            raise AssertionError(arguments)

        with patch.object(self.daemon, "run_command", side_effect=matching):
            self.assertEqual(("alive", ""), self.daemon._reverify_original_claude_pane(
                reservation, hit, UUID, lambda: inventory, self.log,
            ))

        def moved(arguments, **_kwargs):
            if arguments[1] == "list-panes":
                return 0, "$intruder\t@elsewhere\t%old\t10\t0\n", ""
            if arguments[1] == "capture-pane":
                return 0, "❯\n", ""
            raise AssertionError(arguments)

        with patch.object(self.daemon, "run_command", side_effect=moved):
            status, _ = self.daemon._reverify_original_claude_pane(
                reservation, hit, UUID, lambda: inventory, self.log,
            )
        self.assertEqual("alive", status)

        def missing_original(arguments, **_kwargs):
            if arguments[1] == "list-panes" and "-t" in arguments:
                self.assertIn("%old", arguments)
                return 1, "", "can't find pane: %old"
            if arguments[1] == "list-panes":
                return 0, "$old\t@old\t%other\t10\t0\n", ""
            raise AssertionError(arguments)

        with patch.object(self.daemon, "run_command", side_effect=missing_original):
            status, _ = self.daemon._reverify_original_claude_pane(
                reservation, hit, UUID, lambda: inventory, self.log,
            )
        self.assertEqual("gone", status)

        with patch.object(self.daemon, "run_command", return_value=(
            127, "", "tmux command timed out",
        )):
            status, _ = self.daemon._reverify_original_claude_pane(
                reservation, hit, UUID, lambda: inventory, self.log,
            )
        self.assertEqual("unreadable", status)

        def unreadable_capture(arguments, **_kwargs):
            if arguments[1] == "list-panes":
                return 0, "$old\t@old\t%old\t10\t0\n", ""
            if arguments[1] == "capture-pane":
                return 127, "", "tmux command timed out"
            raise AssertionError(arguments)

        with patch.object(
            self.daemon, "run_command", side_effect=unreadable_capture,
        ):
            status, _ = self.daemon._reverify_original_claude_pane(
                reservation, hit, UUID, lambda: inventory, self.log,
            )
        self.assertEqual("unreadable", status)

    def test_claude_kill_sites_and_original_reverify_callers_are_enumerated(self):
        tree = ast.parse(
            inspect.getsource(self.daemon)
            + "\n" + inspect.getsource(self.daemon.resume_claude_panes)
        )
        reverify_callers = {}
        kill_sites = {}
        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef):
                continue
            reverify_count = sum(
                1 for child in ast.walk(node)
                if isinstance(child, ast.Call)
                and isinstance(child.func, ast.Name)
                and child.func.id == "_reverify_original_claude_pane"
            )
            if reverify_count:
                reverify_callers[node.name] = reverify_count
            kills = {
                child.value for child in ast.walk(node)
                if isinstance(child, ast.Constant)
                and child.value in ("kill-session", "kill-window", "kill-pane")
            }
            if kills:
                kill_sites[node.name] = kills

        self.assertEqual({
            "_reconcile_unreadable_original_cutover": 1,
            "resume_claude_panes": 3,
        }, reverify_callers)
        self.assertEqual({
            "tmux_argv_cleanup": {"kill-session", "kill-window"},
            "tmux_argv_kill_pane": {"kill-pane"},
        }, kill_sites)

    def test_pre_cutover_unreadable_never_kills_original_and_cleanup_retries(self):
        for cleanup_fails in (False, True):
            with self.subTest(cleanup_fails=cleanup_fails):
                state = self.daemon.default_state()
                self.daemon.atomic_write(
                    self.daemon.STATE_PATH, json.dumps(state) + "\n"
                )
                calls = []
                owner = ""

                def tmux(arguments, **_kwargs):
                    nonlocal owner
                    calls.append(list(arguments))
                    action = arguments[1]
                    if action == "list-windows":
                        return 0, (
                            "@old\t$old\twork\t\n"
                            + ("@new\t$old\ttemporary\t%s\n" % owner if owner else "")
                        ), ""
                    if action == "new-window":
                        return 0, "@new\t%new\n", ""
                    if action == "set-option":
                        owner = arguments[-1]
                        return 0, "", ""
                    if action == "show-options":
                        if arguments[arguments.index("-t") + 1] == "@new" and owner:
                            return 0, owner + "\n", ""
                        return 1, "", "invalid option: @subswitch_owner"
                    if action == "kill-window":
                        if arguments[-1] == "@new" and cleanup_fails:
                            return 127, "", "tmux command timed out"
                        return 0, "", ""
                    if action == "rename-window":
                        return 0, "", ""
                    if action == "capture-pane" and arguments[arguments.index("-t") + 1] == "%old":
                        # Landing re-authorization captures the original pane; it is at a
                        # bare idle prompt in this contract.  Modelled so the landing
                        # capture is guarded here instead of stubbed away.
                        return 0, "❯\n", ""
                    raise AssertionError(arguments)

                config = self.config()
                config["_notifyEnabled"] = False
                with patch.object(self.daemon, "run_command", side_effect=tmux), \
                     patch.object(self.daemon, "_authorize_claude_resume_observation", return_value=True), \
                     patch.object(
                         self.daemon, "_reverify_original_claude_pane",
                         return_value=("unreadable", "tmux command timed out"),
                     ), \
                     patch.object(self.daemon, "claude_resume_uuid", return_value=("argv", UUID)), \
                     patch.object(self.daemon, "_live_claude_processes_with_uuid", return_value=[]), \
                     patch.object(self.daemon, "_verify_claude_replacement", return_value=(True, "ready")), \
                     patch.object(self.daemon, "_claude_prompt_and_message", return_value=True):
                    moved = self.daemon.resume_claude_panes(
                        [self.hit()], self.result(), config, state,
                        1_000.0, True, self.log, landed_account="2",
                        inventory_source=self.original_inventory,
                    )

                reservation = next(iter(
                    state["claudeReplacementReservations"].values()
                ))
                kills = [
                    item[-1] for item in calls if item[1] == "kill-window"
                ]
                self.assertEqual([], moved)
                self.assertNotIn("@old", kills)
                self.assertEqual(["@new"], kills)
                self.assertEqual(1, state["operationalCounters"]["resume_failed"])
                if cleanup_fails:
                    self.assertEqual(
                        "fold56-a",
                        state["claudePanes"]["%old"]["resumeAttemptFingerprint"],
                    )
                    self.assertEqual("created", reservation["status"])
                    self.assertEqual("cleanup-failed", reservation["cleanupStatus"])
                    self.assertTrue(
                        self.daemon._has_actionable_claude_replacement_reservations(
                            state
                        )
                    )
                else:
                    self.assertEqual("cleaned", reservation["status"])
                    self.assertNotIn(
                        "resumeAttemptFingerprint", state["claudePanes"]["%old"],
                    )

    def test_tmux_server_death_after_verification_is_booked_as_failure(self):
        state = self.daemon.default_state()
        self.daemon.atomic_write(
            self.daemon.STATE_PATH, json.dumps(state) + "\n"
        )
        calls = []
        owner = ""

        def tmux(arguments, **_kwargs):
            nonlocal owner
            calls.append(list(arguments))
            action = arguments[1]
            if action == "list-windows":
                return 0, (
                    "@old\t$old\twork\t\n"
                    + ("@new\t$old\ttemporary\t%s\n" % owner if owner else "")
                ), ""
            if action == "new-window":
                return 0, "@new\t%new\n", ""
            if action == "set-option":
                owner = arguments[-1]
                return 0, "", ""
            if action == "show-options":
                if arguments[arguments.index("-t") + 1] == "@new" and owner:
                    return 0, owner + "\n", ""
                return 1, "", "invalid option: @subswitch_owner"
            if action == "rename-window":
                return 0, "", ""
            if action == "list-panes":
                return 127, "", "no server running on /tmp/tmux.sock"
            if action in ("display-message", "kill-window"):
                return 1, "", "no server running on /tmp/tmux.sock"
            if action == "capture-pane" and arguments[arguments.index("-t") + 1] == "%old":
                # Landing re-authorization captures the original pane; it is at a
                # bare idle prompt in this contract.  Modelled so the landing
                # capture is guarded here instead of stubbed away.
                return 0, "❯\n", ""
            raise AssertionError(arguments)

        config = self.config()
        config["_notifyEnabled"] = False
        with patch.object(self.daemon, "run_command", side_effect=tmux), \
             patch.object(self.daemon, "_authorize_claude_resume_observation", return_value=True), \
             patch.object(self.daemon, "claude_resume_uuid", return_value=("argv", UUID)), \
             patch.object(self.daemon, "_live_claude_processes_with_uuid", return_value=[]), \
             patch.object(self.daemon, "_verify_claude_replacement", return_value=(True, "ready")), \
             patch.object(self.daemon, "_claude_prompt_and_message", return_value=True):
            moved = self.daemon.resume_claude_panes(
                [self.hit()], self.result(), config, state, 1_000.0, True,
                self.log, landed_account="2",
                inventory_source=self.original_inventory,
            )

        reservation = next(iter(state["claudeReplacementReservations"].values()))
        self.assertEqual([], moved)
        self.assertEqual(0, state["operationalCounters"]["panes_resumed"])
        self.assertEqual(1, state["operationalCounters"]["resume_failed"])
        self.assertEqual(0, state["claudeAutoResumes"])
        self.assertNotIn(reservation["status"], (
            "completed", "completed-with-note", "completed-recovered",
        ))
        self.assertFalse(any(call[1] == "send-keys" for call in calls))

    def test_post_verify_gone_proceeds_but_changed_or_recovered_aborts(self):
        cases = (
            ("gone", True, False, False, 0),
            ("changed", False, False, True, 0),
            ("wall-gone", False, False, True, 1),
            ("ready", False, True, True, 0),
        )
        for (
            recheck, should_move, kill_fails, replacement_killed,
            recovered_count,
        ) in cases:
            with self.subTest(recheck=recheck, kill_fails=kill_fails):
                state = self.daemon.default_state()
                self.daemon.atomic_write(
                    self.daemon.STATE_PATH, json.dumps(state) + "\n"
                )
                calls = []
                owner = ""

                def tmux(arguments, **_kwargs):
                    nonlocal owner
                    calls.append(list(arguments))
                    action = arguments[1]
                    if action == "list-windows":
                        return 0, (
                            "@old\t$old\twork\t\n"
                            + ("@new\t$old\ttemporary\t%s\n" % owner if owner else "")
                        ), ""
                    if action == "new-window":
                        return 0, "@new\t%new\n", ""
                    if action == "set-option":
                        owner = arguments[-1]
                        return 0, "", ""
                    if action == "show-options":
                        if arguments[arguments.index("-t") + 1] == "@new" and owner:
                            return 0, owner + "\n", ""
                        return 1, "", "invalid option: @subswitch_owner"
                    if action == "kill-pane" and kill_fails \
                            and arguments[-1] == "%old":
                        return 1, "", "ambiguous kill failure"
                    if action in ("rename-window", "kill-window", "kill-pane"):
                        return 0, "", ""
                    if action == "capture-pane" and arguments[arguments.index("-t") + 1] == "%old":
                        # Landing re-authorization captures the original pane; it is at a
                        # bare idle prompt in this contract.  Modelled so the landing
                        # capture is guarded here instead of stubbed away.
                        return 0, "❯\n", ""
                    raise AssertionError(arguments)

                with patch.object(self.daemon, "run_command", side_effect=tmux), \
                     patch.object(
                         self.daemon, "_release_claude_resume_attempt",
                         wraps=self.daemon._release_claude_resume_attempt,
                     ) as release_attempt, \
                     patch.object(self.daemon, "_authorize_claude_resume_observation", return_value=True), \
                     patch.object(
                         self.daemon, "_reverify_original_claude_pane",
                         return_value=(recheck, "old pane %s" % recheck),
                     ), \
                     patch.object(self.daemon, "claude_resume_uuid", return_value=("argv", UUID)), \
                     patch.object(self.daemon, "_live_claude_processes_with_uuid", return_value=[]), \
                     patch.object(self.daemon, "_verify_claude_replacement", return_value=(True, "ready")), \
                     patch.object(self.daemon, "_claude_prompt_and_message", return_value=True):
                    moved = self.daemon.resume_claude_panes(
                        [self.hit()], self.result(), self.config(), state,
                        1_000.0, True, self.log, landed_account="2",
                        inventory_source=self.original_inventory,
                    )

                kills = [
                    item[-1] for item in calls if item[1] in ("kill-window", "kill-pane")
                ]
                self.assertEqual(should_move, bool(moved))
                self.assertEqual(kill_fails, "%old" in kills)
                self.assertEqual(replacement_killed, "@new" in kills)
                self.assertEqual(
                    recovered_count,
                    state["operationalCounters"]["resume_aborted_wall_gone"],
                )
                if recheck == "wall-gone":
                    self.assertEqual(1, release_attempt.call_count)
                    pane_state = state["claudePanes"]["%old"]
                    self.assertNotIn("resumeAttemptFingerprint", pane_state)
                    self.assertEqual(
                        (True, "attempt-budget-ok"),
                        self.daemon._resume_attempt_allowed(
                            pane_state, UUID, "wall", 1_001.0,
                        ),
                    )
                if kill_fails:
                    reservation = next(iter(
                        state["claudeReplacementReservations"].values()
                    ))
                    self.assertEqual("rolled-back", reservation["status"])
                    self.assertIn(
                        "original removal command did not prove absence",
                        reservation["completionNote"],
                    )


class CleanupFailureRetryContracts(Fold56ResumeTestCase):
    """A cleanup whose outcome cannot be proved is retried, never terminal."""

    def _journal(self, state, kind="window", status="created"):
        reservation = {
            "attemptId": "a1", "kind": kind, "session": "forge",
            "name": "subswitch-forge-a1", "ownerMarker": "boot0:a1",
            "status": status, "sessionId": UUID, "fingerprint": "fold56-a",
            "originalSessionId": "$old", "originalPaneId": "%old",
            "objectId": "@new", "paneId": "%new",
            "windowId": "@new", "replacementStartedAt": 10.0,
        }
        state.setdefault("claudeReplacementReservations", {})["a1"] = reservation
        state.setdefault("claudePanes", {})["%old"] = {
            "resumeAttemptFingerprint": "fold56-a",
        }
        return reservation

    def test_stalled_ownership_probe_keeps_the_record_actionable(self):
        state = self.daemon.default_state()
        reservation = self._journal(state)
        calls = []

        def tmux(arguments, **_kwargs):
            calls.append(list(arguments))
            return 127, "", "tmux command timed out"

        with patch.object(self.daemon, "run_command", side_effect=tmux):
            detail = self.daemon._cleanup_claude_replacement(
                "window", "@new", reservation, state, self.log,
            )

        self.assertIn("lookup unreadable", detail)
        self.assertEqual("created", reservation["status"])
        self.assertEqual("lookup-unreadable", reservation["cleanupStatus"])
        self.assertTrue(
            self.daemon._has_actionable_claude_replacement_reservations(state)
        )
        self.assertEqual(
            [], [item for item in calls if item[1].startswith("kill-")]
        )

    def test_stalled_lookup_keeps_the_record_actionable(self):
        state = self.daemon.default_state()
        reservation = self._journal(state)
        calls = []

        def tmux(arguments, **_kwargs):
            calls.append(list(arguments))
            return 127, "", "tmux command timed out"

        with patch.object(self.daemon, "run_command", side_effect=tmux):
            detail = self.daemon._cleanup_named_claude_replacement(
                reservation, state, self.log,
            )

        self.assertIn("lookup unreadable", detail)
        self.assertEqual("created", reservation["status"])
        self.assertEqual("lookup-unreadable", reservation["cleanupStatus"])
        self.assertTrue(
            self.daemon._has_actionable_claude_replacement_reservations(state)
        )
        self.assertEqual(
            ["list-windows"], [item[1] for item in calls]
        )

    def test_global_omission_needs_an_exact_missing_id_proof(self):
        state = self.daemon.default_state()
        reservation = self._journal(state)

        def tmux(arguments, **_kwargs):
            if arguments[1] == "list-windows":
                return 0, "@other\t$old\twork\t\n", ""
            self.assertEqual("list-panes", arguments[1])
            self.assertIn("@new", arguments)
            return 1, "", "can't find window: @new"

        with patch.object(self.daemon, "run_command", side_effect=tmux):
            detail = self.daemon._cleanup_named_claude_replacement(
                reservation, state, self.log,
            )

        self.assertEqual("", detail)
        self.assertEqual("absent-after-create", reservation["status"])
        self.assertFalse(
            self.daemon._has_actionable_claude_replacement_reservations(state)
        )

    def test_stalled_lookup_never_books_a_rollback(self):
        state = self.daemon.default_state()
        reservation = self._journal(state)
        reservation["rollbackPending"] = True
        reservation["completionNote"] = "original removal command failed"
        calls = []

        def tmux(arguments, **_kwargs):
            calls.append(list(arguments))
            return 127, "", "tmux command timed out"

        with patch.object(self.daemon, "run_command", side_effect=tmux):
            self.daemon.reconcile_claude_replacement_reservations(
                state, self.log, 10_000.0,
            )

        self.assertEqual("created", reservation["status"])
        self.assertEqual("lookup-unreadable", reservation["cleanupStatus"])
        self.assertTrue(reservation["rollbackPending"])
        self.assertNotIn("completedAt", reservation)
        self.assertEqual(
            [], [item for item in calls if item[1].startswith("kill-")]
        )
        self.assertEqual(
            "fold56-a",
            state["claudePanes"]["%old"]["resumeAttemptFingerprint"],
        )

    def test_nonzero_session_listing_never_proves_absence_or_completes_rollback(self):
        for code, error in (
            (1, "failed to connect to server"),
            (1, "no server running on /tmp/tmux-1000/default"),
            (127, "tmux command timed out"),
        ):
            with self.subTest(code=code, error=error):
                state = self.daemon.default_state()
                reservation = self._journal(state, kind="session")
                reservation.update({
                    "objectId": "$new",
                    "rollbackPending": True,
                    "completionNote": "original removal command failed",
                })
                calls = []

                def tmux(arguments, **_kwargs):
                    calls.append(list(arguments))
                    return code, "", error

                with patch.object(self.daemon, "run_command", side_effect=tmux):
                    self.daemon.reconcile_claude_replacement_reservations(
                        state, self.log, 10_000.0,
                    )

                self.assertEqual("created", reservation["status"])
                self.assertEqual("lookup-unreadable", reservation["cleanupStatus"])
                self.assertTrue(reservation["rollbackPending"])
                self.assertNotIn("completedAt", reservation)
                self.assertTrue(
                    self.daemon._has_actionable_claude_replacement_reservations(state)
                )
                self.assertEqual(
                    "fold56-a",
                    state["claudePanes"]["%old"]["resumeAttemptFingerprint"],
                )
                self.assertEqual(["list-sessions"], [item[1] for item in calls])

    def test_successful_empty_session_listing_needs_exact_missing_proof(self):
        state = self.daemon.default_state()
        reservation = self._journal(state, kind="session")
        reservation["objectId"] = "$new"

        def tmux(arguments, **_kwargs):
            if arguments[1] == "list-sessions":
                return 0, "", ""
            self.assertEqual("list-windows", arguments[1])
            return 1, "", "can't find session: $new"

        with patch.object(self.daemon, "run_command", side_effect=tmux):
            detail = self.daemon._cleanup_named_claude_replacement(
                reservation, state, self.log,
            )

        self.assertEqual("", detail)
        self.assertEqual("absent-after-create", reservation["status"])
        self.assertFalse(
            self.daemon._has_actionable_claude_replacement_reservations(state)
        )

    def test_reservation_mismatch_has_one_status_owner(self):
        state = self.daemon.default_state()
        reservation = self._journal(state)
        state["claudeReplacementReservations"]["a1"] = dict(
            reservation, ownerMarker="boot9:a9",
        )
        calls = []

        def tmux(arguments, **_kwargs):
            calls.append(list(arguments))
            raise AssertionError(arguments)

        with patch.object(self.daemon, "run_command", side_effect=tmux):
            detail = self.daemon._cleanup_claude_replacement(
                "window", "@new", reservation, state, self.log,
            )

        self.assertIn("reservation mismatch", detail)
        self.assertEqual("created", reservation["status"])
        self.assertEqual("reservation-mismatch", reservation["cleanupStatus"])
        self.assertEqual([], calls)

    def test_proved_foreign_owner_stays_actionable_without_release(self):
        state = self.daemon.default_state()
        reservation = self._journal(state)
        calls = []

        def tmux(arguments, **_kwargs):
            calls.append(list(arguments))
            if arguments[1] == "show-options":
                return 0, "someone-else\n", ""
            return 0, (
                "@new\t$old\twork\t"
                "someone-else\n"
            ), ""

        with patch.object(self.daemon, "run_command", side_effect=tmux):
            detail = self.daemon._cleanup_claude_replacement(
                "window", "@new", reservation, state, self.log,
            )

        self.assertIn("exact object owner option differs", detail)
        self.assertEqual("created", reservation["status"])
        self.assertTrue(
            self.daemon._has_actionable_claude_replacement_reservations(state)
        )
        self.assertEqual(
            [], [item for item in calls if item[1].startswith("kill-")]
        )

    def test_refused_removal_is_retried_until_it_is_proved(self):
        state = self.daemon.default_state()
        reservation = self._journal(state)
        stall = {"active": True}

        def tmux(arguments, **_kwargs):
            if arguments[1] == "list-windows":
                return 0, (
                    "@new\t$old\twork\t"
                    "boot0:a1\n"
                ), ""
            if arguments[1] == "show-options":
                return 0, "boot0:a1\n", ""
            if arguments[1] == "kill-window":
                if stall["active"]:
                    return 127, "", "tmux command timed out"
                return 0, "", ""
            raise AssertionError(arguments)

        with patch.object(self.daemon, "run_command", side_effect=tmux):
            first = self.daemon._cleanup_claude_replacement(
                "window", "@new", reservation, state, self.log,
            )
            self.assertIn("cleanup failed", first)
            self.assertEqual("created", reservation["status"])
            self.assertEqual("cleanup-failed", reservation["cleanupStatus"])
            stall["active"] = False
            second = self.daemon._cleanup_claude_replacement(
                "window", "@new", reservation, state, self.log,
            )

        self.assertEqual("", second)
        self.assertEqual("cleaned", reservation["status"])
        self.assertNotIn("cleanupStatus", reservation)

    def _seeded_retry_journal(self, *, rollback=True):
        state = self.daemon.default_state()
        reservation = self._journal(state)
        reservation["reservedAt"] = 1_000.0
        reservation["originalSessionId"] = "$old"
        if rollback:
            reservation.update({
                "rollbackPending": True,
                "completionNote": "original removal command failed",
            })
        state["claudePanes"]["%old"]["resumeAttempts"] = {
            UUID: {"timestamps": [1_000.0], "lastAttemptAt": 1_000.0},
        }
        return state, reservation

    def test_reused_session_name_never_proves_the_stable_window_absent(self):
        state, reservation = self._seeded_retry_journal()
        windows = {"$old": {"@old", "@new"}, "$reused": set()}
        names = {"$old": "renamed-original", "$reused": "forge"}
        calls = []

        def tmux(arguments, **_kwargs):
            calls.append(list(arguments))
            action = arguments[1]
            if action == "list-windows":
                return 0, "".join(
                    "%s\t%s\t%s\t%s\n" % (
                        window_id, session_id,
                        reservation["name"] if window_id == "@new" else "work",
                        ("boot0:a1"
                         if window_id == "@new" else ""),
                    )
                    for session_id in sorted(windows)
                    for window_id in sorted(windows[session_id])
                ), ""
            if action == "show-options":
                if arguments[arguments.index("-t") + 1] == "@new":
                    return 0, "boot0:a1\n", ""
                return 1, "", "invalid option: @subswitch_owner"
            if action == "kill-window":
                windows["$old"].discard(arguments[-1])
                return 0, "", ""
            raise AssertionError(arguments)

        with patch.object(self.daemon, "run_command", side_effect=tmux):
            self.daemon.reconcile_claude_replacement_reservations(
                state, self.log, 10_000.0,
            )

        self.assertEqual({"@old"}, windows["$old"])
        self.assertEqual(set(), windows["$reused"])
        self.assertEqual("rolled-back", reservation["status"])
        self.assertEqual(
            [True],
            ["-a" in call for call in calls if call[1] == "list-windows"],
        )

    def test_unreadable_stable_window_scope_needs_separate_session_absence_proof(self):
        state, reservation = self._seeded_retry_journal()
        calls = []

        def tmux(arguments, **_kwargs):
            calls.append(list(arguments))
            if arguments[1] == "list-windows":
                self.assertIn("-a", arguments)
                return 127, "", "tmux command timed out"
            raise AssertionError(arguments)

        with patch.object(self.daemon, "run_command", side_effect=tmux):
            self.daemon.reconcile_claude_replacement_reservations(
                state, self.log, 10_000.0,
            )

        self.assertEqual("created", reservation["status"])
        self.assertEqual("lookup-unreadable", reservation["cleanupStatus"])
        self.assertTrue(reservation["rollbackPending"])
        self.assertEqual(
            ["list-windows"], [call[1] for call in calls]
        )

    def test_missing_stable_session_is_proved_by_independent_id_listing(self):
        state, reservation = self._seeded_retry_journal(rollback=False)
        calls = []

        def tmux(arguments, **_kwargs):
            calls.append(list(arguments))
            if arguments[1] == "list-windows":
                return 0, "@old\t$old\twork\t\n", ""
            if arguments[1] == "show-options":
                return 1, "", "invalid option: @subswitch_owner"
            if arguments[1] == "list-panes" and "-t" in arguments:
                self.assertIn("@new", arguments)
                return 1, "", "can't find window: @new"
            raise AssertionError(arguments)

        with patch.object(self.daemon, "run_command", side_effect=tmux):
            self.daemon.reconcile_claude_replacement_reservations(
                state, self.log, 10_000.0,
            )

        self.assertEqual("absent-after-create", reservation["status"])
        self.assertEqual(
            ["list-windows", "list-panes"], [call[1] for call in calls]
        )
        self.assertNotIn(
            "resumeAttemptFingerprint", state["claudePanes"]["%old"],
        )

    def test_seeded_rollback_retries_release_the_attempt_exactly_once(self):
        for sequence in ("owner-stall-clear", "owner-missing-absence", "absence-first"):
            with self.subTest(sequence=sequence):
                state, reservation = self._seeded_retry_journal()
                holders = {"@old", "@new"}
                phase = {"value": 0}
                releases = []
                original_release = self.daemon._release_claude_resume_attempt

                def tmux(arguments, **_kwargs):
                    action = arguments[1]
                    if action == "list-windows":
                        if sequence == "absence-first" or (
                            sequence == "owner-missing-absence" and phase["value"]
                        ):
                            holders.discard("@new")
                        return 0, "".join(
                            "%s\t$old\t%s\t%s\n" % (
                                window_id,
                                reservation["name"] if window_id == "@new" else "work",
                                ("boot0:a1"
                                 if window_id == "@new" else ""),
                            )
                            for window_id in sorted(holders)
                        ), ""
                    if action == "show-options":
                        if arguments[arguments.index("-t") + 1] == "@new":
                            return 0, "boot0:a1\n", ""
                        return 1, "", "invalid option: @subswitch_owner"
                    if action == "list-panes" and "-t" in arguments:
                        self.assertIn("@new", arguments)
                        if "@new" not in holders:
                            return 1, "", "can't find window: @new"
                        return 0, "@new\n", ""
                    if action == "kill-window":
                        holders.discard(arguments[-1])
                        return 0, "", ""
                    raise AssertionError(arguments)

                def release_once(candidate, candidate_state):
                    releases.append(candidate["attemptId"])
                    return original_release(candidate, candidate_state)

                with patch.object(self.daemon, "run_command", side_effect=tmux), \
                     patch.object(
                         self.daemon, "_release_claude_resume_attempt",
                         side_effect=release_once,
                     ):
                    self.daemon.reconcile_claude_replacement_reservations(
                        state, self.log, 10_000.0,
                    )
                    if reservation["status"] == "created":
                        self.daemon.reconcile_claude_replacement_reservations(
                            state, self.log, 10_001.0,
                        )

                pane_state = state["claudePanes"]["%old"]
                self.assertEqual({"@old"}, holders)
                self.assertEqual("rolled-back", reservation["status"])
                self.assertEqual(["a1"], releases)
                self.assertNotIn("resumeAttemptFingerprint", pane_state)
                self.assertEqual({}, pane_state["resumeAttempts"])

    def test_generic_proved_absence_releases_its_attempt_once(self):
        state, reservation = self._seeded_retry_journal(rollback=False)
        releases = []
        original_release = self.daemon._release_claude_resume_attempt

        def release_once(candidate, candidate_state):
            releases.append(candidate["attemptId"])
            return original_release(candidate, candidate_state)

        def tmux(arguments, **_kwargs):
            if arguments[1] == "list-windows":
                return 0, "@old\t$old\twork\t\n", ""
            if arguments[1] == "show-options":
                return 1, "", "invalid option: @subswitch_owner"
            self.assertEqual("list-panes", arguments[1])
            return 1, "", "can't find window: @new"

        with patch.object(self.daemon, "run_command", side_effect=tmux), patch.object(
            self.daemon, "_release_claude_resume_attempt", side_effect=release_once,
        ):
            self.daemon.reconcile_claude_replacement_reservations(
                state, self.log, 10_000.0,
            )

        pane_state = state["claudePanes"]["%old"]
        self.assertEqual("absent-after-create", reservation["status"])
        self.assertEqual(["a1"], releases)
        self.assertNotIn("resumeAttemptFingerprint", pane_state)
        self.assertEqual({}, pane_state["resumeAttempts"])

    def test_replacement_tmux_argv_structure_never_targets_mutable_names(self):
        forbidden = {
            "session", "window", "session_name", "window_name",
            "replacement_session", "replacement_window",
        }
        functions = (
            self.daemon._resolve_claude_replacement,
            self.daemon._cleanup_claude_replacement,
            self.daemon._reverify_original_claude_pane,
            self.daemon._finalize_cutover_recovery,
            self.daemon.resume_claude_panes,
        )
        for function in functions:
            tree = ast.parse(inspect.getsource(function))
            for node in ast.walk(tree):
                if not isinstance(node, ast.List):
                    continue
                for index, element in enumerate(node.elts[:-1]):
                    if not (
                        isinstance(element, ast.Constant)
                        and element.value == "-t"
                    ):
                        continue
                    target = node.elts[index + 1]
                    if isinstance(target, ast.Name):
                        self.assertNotIn(target.id, forbidden, function.__name__)
                    for child in ast.walk(target):
                        if isinstance(child, ast.Subscript) and isinstance(
                            child.slice, ast.Constant,
                        ):
                            self.assertNotEqual("session", child.slice.value)
                        if (
                            isinstance(child, ast.Call)
                            and isinstance(child.func, ast.Attribute)
                            and child.func.attr == "get"
                            and child.args
                            and isinstance(child.args[0], ast.Constant)
                        ):
                            self.assertNotEqual("session", child.args[0].value)

        _clock, calls, moved, _state = self._run(0)

        self.assertTrue(moved)
        replacement_commands = {
            "list-windows", "new-window", "display-message", "rename-window",
            "kill-window", "capture-pane",
        }
        for arguments in calls:
            if arguments[1] not in replacement_commands or "-t" not in arguments:
                continue
            target = arguments[arguments.index("-t") + 1]
            self.assertRegex(target, r"^[\$@%]", arguments)
            self.assertNotIn(target, {"forge", "work"})

    def _timeout_arm(self, stall):
        clock = FakeMonotonicClock(None)
        windows = {"@old": "work"}
        owner = {"marker": ""}
        calls = []

        def tmux(arguments, **_kwargs):
            calls.append(list(arguments))
            command = arguments[1]
            if command == "list-sessions":
                return 0, "$old\tforge\t\n", ""
            if command == "list-windows":
                return 0, "".join(
                    "%s\t$old\t%s\t%s\n" % (
                        identifier, name,
                        (owner["marker"]
                         if identifier == "@new" else ""),
                    )
                    for identifier, name in sorted(windows.items())
                ), ""
            if command == "new-window":
                windows["@new"] = arguments[arguments.index("-n") + 1]
                return 0, "@new\t%new\n", ""
            if command == "set-option":
                owner["marker"] = arguments[-1]
                return 0, "", ""
            if command == "show-options":
                if arguments[arguments.index("-t") + 1] == "@new" and owner["marker"]:
                    return 0, owner["marker"] + "\n", ""
                return 1, "", "invalid option: @subswitch_owner"
            if command == "rename-window":
                windows["@new"] = arguments[-1]
                return 0, "", ""
            if command == "capture-pane":
                return 0, "\u273b Thinking\u2026 (compacting)\n", ""
            if command == "display-message":
                return 0, "100\t0\t0\n", ""
            if command == "kill-window":
                if stall["active"]:
                    return 127, "", "tmux command timed out"
                windows.pop(arguments[-1], None)
                return 0, "", ""
            raise AssertionError("unexpected fixture tmux command: %r" % arguments)

        return clock, windows, calls, tmux

    def test_readiness_timeout_cleanup_stall_is_reconciled_to_one_holder(self):
        stall = {"active": True}
        clock, windows, _calls, tmux = self._timeout_arm(stall)
        state = self.daemon.default_state()
        config = self.config(resumeReadyTimeoutSeconds=6)
        config["_notifyEnabled"] = False
        holder_checks = {"count": 0}

        def uuid_holders(*_args, **_kwargs):
            holder_checks["count"] += 1
            return [] if holder_checks["count"] <= 2 else ["101"]

        with patch.object(self.daemon, "run_command", side_effect=tmux), \
             patch.object(self.daemon, "_authorize_claude_resume_observation", return_value=True), \
             patch.object(self.daemon, "claude_resume_uuid", return_value=("argv", UUID)), \
             patch.object(self.daemon, "_live_claude_processes_with_uuid", side_effect=uuid_holders), \
             patch.object(self.daemon, "_claude_prompt_and_message", return_value=True), \
             patch.object(self.daemon.shutil, "which", return_value="/usr/local/bin/forge-shell"), \
             patch.object(self.daemon.time, "monotonic", side_effect=clock.monotonic), \
             patch.object(self.daemon.time, "sleep", side_effect=clock.sleep):
            moved = self.daemon.resume_claude_panes(
                [self.hit()], self.result(), config, state, 1_000.0, True,
                self.log, landed_account="2",
                inventory_source=self.replacement_inventory,
            )
            reservation = next(iter(
                state["claudeReplacementReservations"].values()
            ))
            self.assertEqual([], moved)
            self.assertEqual("created", reservation["status"])
            self.assertEqual("cleanup-failed", reservation["cleanupStatus"])
            self.assertEqual({"@old", "@new"}, set(windows))

            # The stall outlives this tick: reconciliation retries the
            # ownership-proved removal and touches nothing else.
            self.daemon.reconcile_claude_replacement_reservations(
                state, self.log, time.time() + 3_600.0,
            )
            self.assertEqual("created", reservation["status"])
            self.assertEqual({"@old", "@new"}, set(windows))

            stall["active"] = False
            self.daemon.reconcile_claude_replacement_reservations(
                state, self.log, time.time() + 3_600.0,
            )

        self.assertEqual("cleaned", reservation["status"])
        self.assertEqual({"@old"}, set(windows))
        pane_state = state["claudePanes"]["%old"]
        self.assertNotIn("resumeAttemptFingerprint", pane_state)
        self.assertEqual({}, pane_state["resumeAttempts"])


class RoundFourReadProofRegressions(Fold56ResumeTestCase):
    """A read that can be wrong is never a cleanup or cutover proof."""

    def _journal(self, *, object_id="@new", rollback=False):
        state = self.daemon.default_state()
        reservation = {
            "attemptId": "a1", "kind": "window", "session": "forge",
            "name": "subswitch-forge-a1", "ownerMarker": "boot0:a1",
            "status": "created", "sessionId": UUID, "fingerprint": "fold56-a",
            "originalSessionId": "$old", "originalWindowId": "@old",
            "originalPaneId": "%old", "originalPanePid": "10",
            "originalAgentPid": "10", "originalAgentStartedAt": 900.0,
            "objectId": object_id, "paneId": "%new", "windowId": object_id,
            "replacementStartedAt": 10.0,
        }
        if not object_id:
            reservation["createIdentityUncertain"] = True
        if rollback:
            reservation.update({
                "status": "cutover", "rollbackPending": True,
                "originalUnreadable": "prior observation timed out",
                "completionNote": "original removal command failed",
            })
        state["claudeReplacementReservations"] = {"a1": reservation}
        state["claudePanes"]["%old"] = {
            "resumeAttemptFingerprint": "fold56-a",
            "resumeAttempts": {
                UUID: {"timestamps": [1_000.0], "lastAttemptAt": 1_000.0},
            },
        }
        return state, reservation

    def test_exact_window_owner_option_mismatch_is_not_absence_or_release(self):
        """A stable @id survives pane replacement, but its option must agree."""
        for owner in ("", "somebody-else"):
            with self.subTest(owner=owner or "empty"):
                state, reservation = self._journal()
                calls = []

                def tmux(arguments, **_kwargs):
                    calls.append(list(arguments))
                    if arguments[1] == "list-windows":
                        return 0, "@new\t$old\twork\t%s\n" % owner, ""
                    if arguments[1] == "show-options":
                        if not owner:
                            return 1, "", "invalid option: @subswitch_owner"
                        return 0, owner + "\n", ""
                    raise AssertionError(arguments)

                with patch.object(self.daemon, "run_command", side_effect=tmux):
                    detail = self.daemon._cleanup_named_claude_replacement(
                        reservation, state, self.log,
                    )

                self.assertNotEqual("", detail)
                self.assertEqual("created", reservation["status"])
                self.assertEqual("fold56-a", state["claudePanes"]["%old"][
                    "resumeAttemptFingerprint"
                ])
                self.assertFalse(any(call[1].startswith("kill-") for call in calls))
                strict = next(call for call in calls if call[1] == "show-options")
                self.assertIn("-w", strict)

    def test_replacement_inventory_omission_or_malformed_row_is_unreadable(self):
        """A rc-0 inventory is exhaustive only when every row parses."""
        for label, output in (
            ("truncated", "@old\t$old\twork\t\n"),
            ("malformed", "@old\t$old\twork\t\nnot-a-window-row\n"),
        ):
            with self.subTest(label=label):
                state, reservation = self._journal()
                calls = []

                def tmux(arguments, **_kwargs):
                    calls.append(list(arguments))
                    if arguments[1] == "list-windows":
                        return 0, output, ""
                    if arguments[1] == "show-options":
                        return 1, "", "invalid option: @subswitch_owner"
                    # The independent tmux 3.4 probe sees a live @new, so
                    # an otherwise clean global omission is not absence.
                    if arguments[1] == "list-panes":
                        return 0, "@new\n", ""
                    raise AssertionError(arguments)

                with patch.object(self.daemon, "run_command", side_effect=tmux):
                    detail = self.daemon._cleanup_named_claude_replacement(
                        reservation, state, self.log,
                    )

                self.assertIn("lookup unreadable", detail)
                self.assertEqual("created", reservation["status"])
                self.assertTrue(
                    self.daemon._has_actionable_claude_replacement_reservations(state)
                )
                self.assertFalse(any(call[1].startswith("kill-") for call in calls))

    def test_replacement_absence_needs_global_inventory_and_exact_id_probe(self):
        state, reservation = self._journal()
        calls = []

        def tmux(arguments, **_kwargs):
            calls.append(list(arguments))
            if arguments[1] == "list-windows" and "-a" in arguments:
                return 0, "@old\t$old\twork\t\n", ""
            if arguments[1] == "show-options":
                return 1, "", "invalid option: @subswitch_owner"
            # tmux 3.4's `display-message -t @missing` is an rc-0 empty
            # response.  `list-panes -t @missing` is the target-specific
            # miss which actually returns the semantic window absence error.
            if arguments[1] == "list-panes":
                self.assertEqual("@new", arguments[arguments.index("-t") + 1])
                return 1, "", "can't find window: @new"
            raise AssertionError(arguments)

        with patch.object(self.daemon, "run_command", side_effect=tmux):
            detail = self.daemon._cleanup_named_claude_replacement(
                reservation, state, self.log,
            )

        self.assertEqual("", detail)
        self.assertEqual("absent-after-create", reservation["status"])
        self.assertTrue(any(
            call[1] == "list-panes" and "@new" in call
            for call in calls
        ))

    def test_session_absence_uses_tmux34_list_windows_probe(self):
        """A missing `$id` is proved by list-windows, not display-message."""
        state, reservation = self._journal(object_id="$new")
        reservation.update({
            "kind": "session", "objectId": "$new", "windowId": "@new",
        })
        calls = []

        def tmux(arguments, **_kwargs):
            calls.append(list(arguments))
            if arguments[1] == "list-sessions" and "-t" not in arguments:
                return 0, "$old\tforge\t\n", ""
            if arguments[1] == "show-options":
                return 1, "", "invalid option: @subswitch_owner"
            if arguments[1] == "list-windows":
                self.assertEqual("$new", arguments[arguments.index("-t") + 1])
                return 1, "", "can't find session: $new"
            raise AssertionError(arguments)

        with patch.object(self.daemon, "run_command", side_effect=tmux):
            detail = self.daemon._cleanup_named_claude_replacement(
                reservation, state, self.log,
            )

        self.assertEqual("", detail)
        self.assertEqual("absent-after-create", reservation["status"])
        self.assertTrue(any(
            call[1] == "list-windows" and "$new" in call for call in calls
        ))

    def test_window_owner_requires_strict_window_scope_not_session_fallback(self):
        """A session option rendered in a window format is never kill proof."""
        state, reservation = self._journal()
        calls = []

        def tmux(arguments, **_kwargs):
            calls.append(list(arguments))
            if arguments[1] == "list-windows":
                # tmux's format expansion inherits this from $old.  The
                # window itself has no @subswitch_owner option.
                return 0, "@new\t$old\twork\tboot0:a1\n", ""
            if arguments[1] == "show-options":
                self.assertIn("-w", arguments)
                self.assertEqual("@new", arguments[arguments.index("-t") + 1])
                return 1, "", "invalid option: @subswitch_owner"
            if arguments[1] == "kill-window":
                return 0, "", ""
            raise AssertionError(arguments)

        with patch.object(self.daemon, "run_command", side_effect=tmux):
            detail = self.daemon._cleanup_named_claude_replacement(
                reservation, state, self.log,
            )

        self.assertNotEqual("", detail)
        self.assertEqual("created", reservation["status"])
        self.assertTrue(any(call[1] == "show-options" for call in calls))
        self.assertFalse(any(call[1] == "kill-window" for call in calls))

    def test_failed_option_requires_global_and_strict_owner_to_agree(self):
        """A later strict read cannot erase a contradictory global owner."""
        state, reservation = self._journal()
        reservation["ownerOptionSetFailed"] = True
        calls = []

        def tmux(arguments, **_kwargs):
            calls.append(list(arguments))
            if arguments[1] == "list-windows":
                return 0, "@new\t$old\twork\tFOREIGN\n", ""
            if arguments[1] == "show-options":
                return 0, "boot0:a1\n", ""
            if arguments[1] == "kill-window":
                return 0, "", ""
            raise AssertionError(arguments)

        with patch.object(self.daemon, "run_command", side_effect=tmux):
            detail = self.daemon._cleanup_named_claude_replacement(
                reservation, state, self.log,
            )

        self.assertIn("disagree", detail.lower())
        self.assertEqual("created", reservation["status"])
        self.assertFalse(any(call[1] == "kill-window" for call in calls))

    def test_global_owner_column_is_mandatory_before_strict_owner_proof(self):
        """A truncated formatted row cannot be repaired by a later strict read."""
        for kind, output in (
            ("window", "@new\t$old\twork\n"),
            ("session", "$new\twork\n"),
        ):
            with self.subTest(kind=kind):
                state, reservation = self._journal(
                    object_id="$new" if kind == "session" else "@new",
                )
                reservation["kind"] = kind
                calls = []

                def tmux(arguments, **_kwargs):
                    calls.append(list(arguments))
                    if arguments[1] in ("list-windows", "list-sessions"):
                        return 0, output, ""
                    if arguments[1] == "show-options":
                        return 0, "boot0:a1\n", ""
                    if arguments[1].startswith("kill-"):
                        self.fail("truncated owner row authorized cleanup: %r" % arguments)
                    raise AssertionError(arguments)

                with patch.object(self.daemon, "run_command", side_effect=tmux):
                    detail = self.daemon._cleanup_named_claude_replacement(
                        reservation, state, self.log,
                    )

                self.assertIn("malformed", detail)
                self.assertEqual("created", reservation["status"])
                self.assertFalse(any(call[1] == "show-options" for call in calls))

    def test_strict_unset_owner_requires_exact_tmux34_error_bytes(self):
        """Malformed output or approximate text is transport ambiguity, not unset."""
        for output, error in (
            ("unexpected\n", "invalid option: @subswitch_owner"),
            ("", "warning: invalid option: @subswitch_owner"),
            ("", "invalid option: @subswitch_owner extra"),
        ):
            with self.subTest(output=output, error=error), patch.object(
                self.daemon, "run_command", return_value=(1, output, error),
            ):
                owner, detail = self.daemon._read_exact_claude_replacement_owner(
                    "window", "@new",
                )
            self.assertEqual("", owner)
            self.assertTrue(detail)

    def test_idless_copied_option_is_not_adopted_or_killed_without_uuid_tree(self):
        state, reservation = self._journal(object_id="")
        calls = []

        def tmux(arguments, **_kwargs):
            calls.append(list(arguments))
            if arguments[1] == "list-windows":
                return 0, "@foreign\t$operator\twork\tboot0:a1\n", ""
            if arguments[1] == "show-options":
                return 0, "boot0:a1\n", ""
            if arguments[1] == "list-panes":
                return 0, "$operator\t@foreign\t%foreign\t55\t0\n", ""
            if arguments[1] == "display-message":
                return 0, "%foreign\t55\n", ""
            raise AssertionError(arguments)

        with patch.object(self.daemon, "run_command", side_effect=tmux), \
             patch.object(self.daemon, "_live_claude_processes_with_uuid", return_value=[]):
            detail = self.daemon._cleanup_named_claude_replacement(
                reservation, state, self.log,
            )

        self.assertNotEqual("", detail)
        self.assertEqual("created", reservation["status"])
        self.assertFalse(any(call[1].startswith("kill-") for call in calls))

    def test_timeout_uuid_candidate_converges_only_after_later_strict_owner_read(self):
        """The pre-option timeout world has no nonce until a later read proves it."""
        for kind in ("window", "session"):
            with self.subTest(kind=kind):
                state, reservation = self._journal(object_id="")
                reservation.update({
                    "kind": kind, "objectId": "", "windowId": "",
                    "createIdentityUncertain": True,
                })
                phase = {"marked": False, "strict_reads": 0}
                calls = []

                def tmux(arguments, **_kwargs):
                    calls.append(list(arguments))
                    action = arguments[1]
                    if action == "list-windows" and kind == "window":
                        owner = "boot0:a1" if phase["marked"] else ""
                        return 0, "@candidate\t$old\ttemporary\t%s\n" % owner, ""
                    if action == "list-sessions" and kind == "session":
                        owner = "boot0:a1" if phase["marked"] else ""
                        return 0, "$candidate\ttemporary\t%s\n" % owner, ""
                    if action == "list-panes":
                        return 0, "%candidate\t88\n", ""
                    if action == "show-options":
                        target = arguments[arguments.index("-t") + 1]
                        self.assertEqual(
                            "@candidate" if kind == "window" else "$candidate", target,
                        )
                        phase["strict_reads"] += 1
                        if not phase["marked"]:
                            return 1, "", "invalid option: @subswitch_owner"
                        return 0, "boot0:a1\n", ""
                    if action == "set-option":
                        self.assertFalse(phase["marked"])
                        phase["marked"] = True
                        return 0, "", ""
                    raise AssertionError(arguments)

                inventory = {
                    "88": {
                        "parent": "1",
                        "argv": ["claude", "--resume", UUID],
                        "executable": "claude",
                        "start_time": 901.0,
                        "environment": [
                            "CLAUDE_CONFIG_DIR=%s" % self.target_home
                        ],
                        "open_paths": ["/tmp/%s.jsonl" % UUID],
                    },
                }
                with patch.object(self.daemon, "run_command", side_effect=tmux), \
                     patch.object(self.daemon, "_live_claude_processes_with_uuid", return_value=["88"]):
                    first = self.daemon._resolve_claude_replacement(
                        reservation, lambda: inventory,
                    )
                    resolved = self.daemon._resolve_claude_replacement(
                        reservation, lambda: inventory,
                    )

                self.assertEqual("unreadable", first.state)
                self.assertEqual("found", resolved.state)
                self.assertTrue(any(call[1] == "list-panes" for call in calls))
                self.assertGreaterEqual(phase["strict_reads"], 2)
                self.assertLess(
                    next(index for index, call in enumerate(calls) if call[1] == "show-options"),
                    next(index for index, call in enumerate(calls) if call[1] == "set-option"),
                )

    def test_timeout_uuid_candidate_with_existing_nonce_still_waits_one_tick(self):
        """A crash-after-option world must cross the same durable adoption boundary."""
        state, reservation = self._journal(object_id="")
        calls = []

        def tmux(arguments, **_kwargs):
            calls.append(list(arguments))
            if arguments[1] == "list-windows":
                return 0, "@candidate\t$old\ttemporary\tboot0:a1\n", ""
            if arguments[1] == "list-panes":
                return 0, "%candidate\t88\n", ""
            if arguments[1] == "show-options":
                return 0, "boot0:a1\n", ""
            if arguments[1].startswith(("set-", "kill-")):
                self.fail("first observation must only checkpoint: %r" % arguments)
            raise AssertionError(arguments)

        inventory = {
            "88": {
                "parent": "1",
                "argv": ["claude", "--resume", UUID],
                "executable": "claude",
                "start_time": 901.0,
                "environment": ["CLAUDE_CONFIG_DIR=%s" % self.target_home],
                "open_paths": ["/tmp/%s.jsonl" % UUID],
            },
        }
        with patch.object(self.daemon, "run_command", side_effect=tmux), \
             patch.object(
                 self.daemon, "_live_claude_processes_with_uuid",
                 return_value=["88"],
             ):
            first = self.daemon._resolve_claude_replacement(
                reservation, lambda: inventory,
            )
            second = self.daemon._resolve_claude_replacement(
                reservation, lambda: inventory,
            )

        self.assertEqual("unreadable", first.state)
        self.assertIn("awaiting later", first.detail)
        self.assertEqual("@candidate", reservation["objectId"])
        self.assertEqual("found", second.state)

    def test_timeout_two_uuid_candidates_stay_actionable_without_cleanup(self):
        """Ambiguous pre-option candidates are never adopted or killed."""
        for kind in ("window", "session"):
            with self.subTest(kind=kind):
                state, reservation = self._journal(object_id="")
                reservation.update({
                    "kind": kind, "objectId": "", "windowId": "",
                    "createIdentityUncertain": True,
                })
                calls = []

                def tmux(arguments, **_kwargs):
                    calls.append(list(arguments))
                    if arguments[1] == "list-windows" and kind == "window":
                        return 0, (
                            "@one\t$old\tone\t\n"
                            "@two\t$old\ttwo\t\n"
                        ), ""
                    if arguments[1] == "list-sessions" and kind == "session":
                        return 0, "$one\tone\t\n$two\ttwo\t\n", ""
                    if arguments[1] == "list-panes":
                        target = arguments[arguments.index("-t") + 1]
                        return 0, ("%one\t88\n" if target.endswith("one") else "%two\t89\n"), ""
                    if arguments[1].startswith("kill-"):
                        self.fail("ambiguous candidates must remain untouched: %r" % arguments)
                    raise AssertionError(arguments)

                with patch.object(self.daemon, "run_command", side_effect=tmux), \
                     patch.object(
                         self.daemon, "_live_claude_processes_with_uuid",
                         return_value=["88", "89"],
                     ):
                    detail = self.daemon._cleanup_named_claude_replacement(
                        reservation, state, self.log, inventory_source=lambda: {},
                    )

                self.assertNotEqual("", detail)
                self.assertEqual("created", reservation["status"])
                self.assertFalse(any(call[1].startswith("kill-") for call in calls))

    def test_timeout_candidate_cannot_adopt_the_moved_original_pane(self):
        """A moved original UUID holder is not a replacement candidate."""
        state, reservation = self._journal(object_id="")
        reservation.update({
            "objectId": "", "windowId": "", "createIdentityUncertain": True,
        })
        calls = []

        def tmux(arguments, **_kwargs):
            calls.append(list(arguments))
            if arguments[1] == "list-windows":
                return 0, (
                    "@old\t$old\told-container\t\n"
                    "@moved\t$moved\tmoved-original\t\n"
                ), ""
            if arguments[1] == "list-panes":
                target = arguments[arguments.index("-t") + 1]
                if target == "@moved":
                    return 0, "%old\t10\n", ""
                return 0, "%other\t20\n", ""
            if arguments[1].startswith(("set-", "kill-")):
                self.fail("moved original must not be adopted: %r" % arguments)
            raise AssertionError(arguments)

        inventory = {"10": {"parent": "1"}, "20": {"parent": "1"}}
        with patch.object(self.daemon, "run_command", side_effect=tmux), \
             patch.object(
                 self.daemon, "_live_claude_processes_with_uuid",
                 return_value=["10"],
             ):
            detail = self.daemon._cleanup_named_claude_replacement(
                reservation, state, self.log, inventory_source=lambda: inventory,
            )

        self.assertIn("no independently proved object", detail)
        self.assertEqual("created", reservation["status"])
        self.assertEqual("", reservation["objectId"])
        self.assertFalse(any(
            call[1].startswith(("set-", "kill-")) for call in calls
        ))

    def test_exact_absence_rejects_nonempty_or_inexact_miss_responses(self):
        """Only tmux 3.4's exact empty-stdout miss is absence proof."""
        for label, output, error in (
            ("stdout", "@new\n", "can't find window: @new"),
            ("stderr", "", "warning: can't find window: @new"),
        ):
            with self.subTest(label=label), patch.object(
                self.daemon, "run_command", return_value=(1, output, error),
            ):
                absent, detail = self.daemon._exact_tmux_object_absence(
                    "window", "@new",
                )
            self.assertFalse(absent)
            self.assertTrue(detail)

    def _original(self):
        return {
            "originalSessionId": "$old", "originalWindowId": "@old",
            "originalPaneId": "%old", "originalPanePid": "10",
            "originalAgentPid": "10", "originalAgentStartedAt": 900.0,
        }

    def test_original_partial_or_malformed_inventory_is_unreadable(self):
        for label, output in (
            ("truncated", "$old\t@old\t%other\t10\t0\n"),
            ("shifted", "$old\t@old\t%old\t10\t0\textra\n"),
        ):
            with self.subTest(label=label):
                calls = []

                def tmux(arguments, **_kwargs):
                    calls.append(list(arguments))
                    if arguments[1] == "list-panes":
                        return 0, output, ""
                    if arguments[1] == "display-message":
                        return 0, "%old\t10\n", ""
                    raise AssertionError(arguments)

                with patch.object(self.daemon, "run_command", side_effect=tmux):
                    status, _ = self.daemon._reverify_original_claude_pane(
                        self._original(), self.hit(), UUID, lambda: {}, self.log,
                    )

                self.assertEqual("unreadable", status)

    def test_original_gone_needs_global_inventory_and_exact_pane_probe(self):
        calls = []

        def tmux(arguments, **_kwargs):
            calls.append(list(arguments))
            # See the matching window contract above: display-message cannot
            # establish absence on tmux 3.4, while list-panes can.
            if arguments[1] == "list-panes" and "-t" in arguments:
                self.assertEqual("%old", arguments[arguments.index("-t") + 1])
                return 1, "", "can't find pane: %old"
            if arguments[1] == "list-panes":
                return 0, "$old\t@old\t%other\t10\t0\n", ""
            raise AssertionError(arguments)

        with patch.object(self.daemon, "run_command", side_effect=tmux):
            status, _ = self.daemon._reverify_original_claude_pane(
                self._original(), self.hit(), UUID, lambda: {}, self.log,
            )

        self.assertEqual("gone", status)
        self.assertTrue(any(
            call[1] == "list-panes" and "%old" in call for call in calls
        ))

    def test_deferred_cutover_keeps_both_holders_on_malformed_original_read(self):
        state, reservation = self._journal(rollback=True)
        calls = []

        def tmux(arguments, **_kwargs):
            calls.append(list(arguments))
            if arguments[1] == "list-panes":
                return 0, "$old\t@old\t%old\t10\t0\textra\n", ""
            if arguments[1] == "display-message":
                return 0, "%old\t10\n", ""
            if arguments[1] == "list-windows":
                return 0, "@new\t$old\twork\tboot0:a1\n", ""
            raise AssertionError(arguments)

        with patch.object(self.daemon, "run_command", side_effect=tmux):
            self.daemon.reconcile_claude_replacement_reservations(
                state, self.log, 10_000.0, inventory_source=lambda: {},
            )

        self.assertEqual("cutover", reservation["status"])
        self.assertTrue(reservation["rollbackPending"])
        self.assertIn("originalUnreadable", reservation)
        self.assertFalse(any(call[1].startswith("kill-") for call in calls))

    def test_cutover_reproves_and_kills_only_moved_pinned_pane(self):
        """A moved %old must not delete its stale @old sibling container."""
        calls = []
        owner = {"value": ""}
        panes = {
            "%old": {"session": "$moved", "window": "@moved", "pid": "10"},
            "%sibling": {"session": "$old", "window": "@old", "pid": "11"},
            "%new": {"session": "$old", "window": "@new", "pid": "20"},
        }
        inventory = {
            "10": {
                "parent": "1", "argv": self.claude_runtime_argv(),
                "executable": "claude", "start_time": 900.0,
                "environment": ["CLAUDE_CONFIG_DIR=%s" % self.old_home],
                "open_paths": ["/tmp/%s.jsonl" % UUID],
            },
            "20": {"parent": "1", "argv": ["zsh"], "executable": "zsh"},
            "21": {
                "parent": "20", "argv": self.claude_runtime_argv(),
                "executable": "claude",
                "start_time": 901.0,
                "environment": ["CLAUDE_CONFIG_DIR=%s" % self.target_home],
                "open_paths": ["/tmp/%s.jsonl" % UUID],
            },
        }
        holder_reads = {"count": 0}

        def uuid_holders(*_args, **_kwargs):
            holder_reads["count"] += 1
            return [] if holder_reads["count"] <= 2 else ["10", "21"]

        def tmux(arguments, **_kwargs):
            calls.append(list(arguments))
            action = arguments[1]
            target = arguments[arguments.index("-t") + 1] if "-t" in arguments else ""
            if action == "list-windows":
                return 0, (
                    "@old\t$old\twork\t\n"
                    "@moved\t$moved\toperator\t\n"
                    "@new\t$old\ttemporary\t%s\n" % owner["value"]
                ), ""
            if action == "show-options":
                if target == "@new" and owner["value"]:
                    return 0, owner["value"] + "\n", ""
                return 1, "", "invalid option: @subswitch_owner"
            if action == "new-window":
                return 0, "@new\t%new\n", ""
            if action == "set-option":
                owner["value"] = arguments[-1]
                return 0, "", ""
            if action == "rename-window":
                return 0, "", ""
            if action == "list-panes":
                if target:
                    rows = [
                        "%s\t%s" % (pane, item["pid"])
                        for pane, item in panes.items()
                        if item["window"] == target
                    ]
                    if not rows:
                        return 1, "", "can't find window: %s" % target
                    return 0, "\n".join(rows) + "\n", ""
                return 0, "\n".join(
                    "%s\t%s\t%s\t%s\t0" % (
                        item["session"], item["window"], pane, item["pid"],
                    ) for pane, item in panes.items()
                ) + "\n", ""
            if action == "capture-pane":
                return 0, "❯\n", ""
            if action == "display-message":
                return 0, "20\t0\t0\n", ""
            if action == "kill-pane":
                self.assertEqual("%old", target)
                panes.pop(target)
                return 0, "", ""
            if action.startswith("kill-"):
                self.fail("cutover must remove pinned pane, not container: %r" % arguments)
            raise AssertionError(arguments)

        config = self.config()
        config["_notifyEnabled"] = False
        with patch.object(self.daemon, "run_command", side_effect=tmux), \
             patch.object(self.daemon, "_authorize_claude_resume_observation", return_value=True), \
             patch.object(self.daemon, "claude_resume_uuid", return_value=("argv", UUID)), \
             patch.object(self.daemon, "_live_claude_processes_with_uuid", side_effect=uuid_holders), \
             patch.object(self.daemon, "_verify_claude_replacement", return_value=(True, "ready")), \
             patch.object(self.daemon, "_claude_prompt_and_message", return_value=True), \
             patch.object(self.daemon.shutil, "which", return_value="/usr/local/bin/forge-shell"):
            state = self.daemon.default_state()
            self.daemon.resume_claude_panes(
                [self.hit()], self.result(), config, state,
                1_000.0, True, self.log, landed_account="2",
                inventory_source=lambda: inventory,
            )

        self.assertNotIn("%old", panes)
        self.assertIn("%sibling", panes)
        self.assertTrue(any(
            call[:2] == ["tmux", "kill-pane"] and call[-1] == "%old"
            for call in calls
        ))


class RoundThreeProofRegressions(Fold56ResumeTestCase):
    def _seeded_retry_journal(self):
        state = self.daemon.default_state()
        reservation = {
            "attemptId": "a1", "kind": "window", "session": "forge",
            "name": "subswitch-forge-a1", "ownerMarker": "boot0:a1",
            "status": "created", "sessionId": UUID, "fingerprint": "fold56-a",
            "originalSessionId": "$old", "originalPaneId": "%old",
            "objectId": "@new", "paneId": "%new", "windowId": "@new",
            "replacementStartedAt": 10.0, "rollbackPending": True,
            "completionNote": "original removal command failed",
        }
        state["claudeReplacementReservations"] = {"a1": reservation}
        state["claudePanes"]["%old"] = {
            "resumeAttemptFingerprint": "fold56-a",
            "resumeAttempts": {
                UUID: {"timestamps": [1_000.0], "lastAttemptAt": 1_000.0},
            },
        }
        return state, reservation

    def test_moved_replacement_is_found_by_global_stable_id(self):
        state, reservation = self._seeded_retry_journal()
        windows = {"$old": {"@old"}, "$moved": {"@new"}}
        calls = []

        def tmux(arguments, **_kwargs):
            calls.append(list(arguments))
            action = arguments[1]
            if action == "list-windows":
                self.assertIn("-a", arguments)
                return 0, (
                    "@old\t$old\twork\t\n"
                    "@new\t$moved\trenamed\tboot0:a1\n"
                ), ""
            if action == "show-options":
                if arguments[arguments.index("-t") + 1] == "@new":
                    return 0, "boot0:a1\n", ""
                return 1, "", "invalid option: @subswitch_owner"
            if action == "kill-window":
                windows["$moved"].discard(arguments[-1])
                return 0, "", ""
            raise AssertionError(arguments)

        with patch.object(self.daemon, "run_command", side_effect=tmux):
            self.daemon.reconcile_claude_replacement_reservations(
                state, self.log, 10_000.0,
            )

        self.assertEqual(set(), windows["$moved"])
        self.assertEqual("rolled-back", reservation["status"])
        self.assertTrue(any(call[1] == "list-windows" and "-a" in call for call in calls))
        self.assertFalse(any(call[1] == "list-windows" and "-t" in call for call in calls))

    def test_moved_original_with_pinned_process_identity_is_alive(self):
        reservation = {
            "originalSessionId": "$old", "originalWindowId": "@old",
            "originalPaneId": "%old", "originalPanePid": "10",
            "originalAgentPid": "10", "originalAgentStartedAt": 900.0,
        }
        inventory = {
            "10": {
                "parent": "1", "argv": ["claude", "--resume", UUID],
                "executable": "claude", "start_time": 900.0,
                "environment": ["CLAUDE_CONFIG_DIR=%s" % self.old_home],
                "open_paths": ["/tmp/%s.jsonl" % UUID],
            },
        }

        def tmux(arguments, **_kwargs):
            if arguments[1] == "list-panes":
                return 0, "$moved\t@elsewhere\t%old\t10\t0\n", ""
            if arguments[1] == "capture-pane":
                return 0, "❯\n", ""
            raise AssertionError(arguments)

        with patch.object(self.daemon, "run_command", side_effect=tmux):
            status, _ = self.daemon._reverify_original_claude_pane(
                reservation, self.hit(), UUID, lambda: inventory, self.log,
            )
        self.assertEqual("alive", status)

    def test_unreadable_then_moved_original_reconciles_rollback(self):
        state, reservation = self._seeded_retry_journal()
        reservation.update({
            "status": "cutover", "originalUnreadable": "prior timeout",
            "originalSessionId": "$old", "originalWindowId": "@old",
            "originalPaneId": "%old", "originalPanePid": "10",
            "originalAgentPid": "10", "originalAgentStartedAt": 900.0,
            "home": str(self.old_home),
        })
        holders = {"@old", "@new"}
        inventory = {
            "10": {
                "parent": "1", "argv": ["claude", "--resume", UUID],
                "executable": "claude", "start_time": 900.0,
                "environment": ["CLAUDE_CONFIG_DIR=%s" % self.old_home],
                "open_paths": ["/tmp/%s.jsonl" % UUID],
            },
        }

        def tmux(arguments, **_kwargs):
            action = arguments[1]
            if action == "list-panes":
                return 0, "$moved\t@elsewhere\t%old\t10\t0\n", ""
            if action == "capture-pane":
                return 0, "❯\n", ""
            if action == "list-windows":
                return 0, (
                    "@old\t$old\twork\t\n"
                    "@new\t$moved\trenamed\tboot0:a1\n"
                ), ""
            if action == "show-options":
                if arguments[arguments.index("-t") + 1] == "@new":
                    return 0, "boot0:a1\n", ""
                return 1, "", "invalid option: @subswitch_owner"
            if action == "kill-window":
                holders.discard(arguments[-1])
                return 0, "", ""
            raise AssertionError(arguments)

        with patch.object(self.daemon, "run_command", side_effect=tmux):
            self.daemon.reconcile_claude_replacement_reservations(
                state, self.log, 10_000.0, inventory_source=lambda: inventory,
            )

        self.assertEqual({"@old"}, holders)
        self.assertEqual("rolled-back", reservation["status"])
        self.assertNotIn("originalUnreadable", reservation)

    def test_precreate_listing_stall_releases_claim_for_next_banner(self):
        state = self.daemon.default_state()
        self.daemon.atomic_write(self.daemon.STATE_PATH, json.dumps(state) + "\n")
        calls = []
        phase = {"stalled": True}

        def tmux(arguments, **_kwargs):
            calls.append(list(arguments))
            action = arguments[1]
            if action == "list-windows":
                if phase["stalled"]:
                    return 127, "", "tmux command timed out"
                return 0, "@old\t$old\twork\t\n", ""
            if action == "new-window":
                return 1, "", "fixture create refusal"
            if action == "capture-pane" and arguments[arguments.index("-t") + 1] == "%old":
                # Landing re-authorization captures the original pane; it is at a
                # bare idle prompt in this contract.  Modelled so the landing
                # capture is guarded here instead of stubbed away.
                return 0, "❯\n", ""
            raise AssertionError(arguments)

        config = self.config()
        config["_notifyEnabled"] = False
        with patch.object(self.daemon, "run_command", side_effect=tmux), \
             patch.object(self.daemon, "_authorize_claude_resume_observation", return_value=True), \
             patch.object(self.daemon, "claude_resume_uuid", return_value=("argv", UUID)), \
             patch.object(self.daemon, "_live_claude_processes_with_uuid", return_value=[]):
            first = self.daemon.resume_claude_panes(
                [self.hit()], self.result(), config, state, 1_000.0, True,
                self.log, landed_account="2",
                inventory_source=self.original_inventory,
            )
            phase["stalled"] = False
            second = self.daemon.resume_claude_panes(
                [self.hit()], self.result(), config, state, 2_000.0, True,
                self.log, landed_account="2",
                inventory_source=self.original_inventory,
            )

        self.assertEqual([], first)
        self.assertEqual([], second)
        self.assertEqual(1, len([call for call in calls if call[1] == "new-window"]))
        pane_state = state["claudePanes"]["%old"]
        self.assertNotIn("resumeAttemptFingerprint", pane_state)
        self.assertEqual({}, pane_state.get("resumeAttempts", {}))

    def test_seeded_global_proof_invariants_across_3000_sequences(self):
        """World/observation convergence harness; print the first red trace.

        The world is deliberately not changed by a lying read.  This is the
        important distinction the old fuzzer did not make: a truncated global
        list is an observation of a still-live object, not an external kill.
        """

        surfaces = (
            "create", "set-option", "rename", "replacement-inventory",
            "exact-probe", "strict-owner", "kill", "display-readiness",
            "original-reprobe",
        )
        faults = (
            "ok", "truncated", "malformed-row", "rc-nonzero", "timeout",
            "shifted-fields", "timeout-after-create",
        )
        # The first eight are the review's resolver table; the rest are the
        # original-identity table.  Random seeds start after this forced deck.
        forced = (
            ("two-exact-marker", {"mutation": "copy-marker"}),
            ("idless-two-markers", {"idless": True, "mutation": "copy-marker"}),
            ("idless-copied-marker", {"idless": True, "mutation": "copy-marker"}),
            ("moved-renamed", {"mutation": "move-rename"}),
            ("exact-option-lost", {"mutation": "option-lost"}),
            ("inventory-omits-live", {"replacement-inventory": "truncated"}),
            ("inventory-malformed", {"replacement-inventory": "malformed-row"}),
            ("inventory-transport-failed", {"replacement-inventory": "rc-nonzero"}),
            ("reused-display-name", {"mutation": "reuse-name"}),
            ("replacement-killed-externally", {"mutation": "kill-externally"}),
            ("original-moved", {"mutation": "move-original"}),
            ("original-pid-reused", {"mutation": "reuse-pid"}),
            ("original-other-uuid", {"mutation": "other-uuid"}),
            ("original-dead", {"mutation": "original-dead"}),
            ("global-foreign-strict-nonce", {
                "mutation": "global-foreign-strict-nonce",
            }),
            ("original-shifted", {"original-reprobe": "shifted-fields"}),
            ("original-truncated", {"original-reprobe": "truncated"}),
            ("original-nested-holder", {"mutation": "nested-holder"}),
            # The real tmux 3.4 contracts exercised below: scoped user
            # options can inherit into a format, IDs can be reused after a
            # server generation change, and a create can happen before its
            # reply times out.
            ("create-before-option", {"create": "timeout-after-create"}),
            ("session-option-shadow", {"mutation": "session-option-shadow"}),
            ("server-generation-reuse", {"mutation": "server-generation-reuse"}),
            ("original-sibling", {"mutation": "original-sibling"}),
            ("mutate-between-ticks", {
                "betweenTicks": ("move-rename", "move-original"),
            }),
            ("independent-observation-queues", {
                "replacement-inventory": ("truncated", "timeout", "ok"),
                "strict-owner": ("rc-nonzero", "ok"),
            }),
        )
        coverage = {surface: set() for surface in surfaces}
        failures = []

        class World:
            """Authoritative objects: IDs/options/panes/PIDs/UUID holders."""

            def __init__(world, seed, choices, forced_case=None):
                world.seed = seed
                # Each transport surface advances independently.  A read on
                # one surface cannot clear, repeat, or consume a fault on
                # another surface, which lets a trace express e.g.
                # truncated -> timeout -> valid inventory across ticks.
                world.choices = {
                    surface: list(value) if isinstance(value, (list, tuple))
                    else [value]
                    for surface, value in choices.items()
                }
                world.forced_case = forced_case or {}
                world.owner = "boot:attempt-%s" % seed
                world.original = {
                    "id": "@old", "session": "$old", "name": "work",
                    "pane": "%old", "pid": "10", "agent": "10",
                    "started": 900.0, "present": True, "pane_dead": False,
                    "alive": True, "uuid": True,
                }
                world.replacement = {
                    "id": "@new", "session": "$old", "name": "temporary",
                    "pane": "%new", "pid": "20", "agent": "21",
                    "started": 1000.0, "present": True, "pane_dead": False,
                    "alive": True, "uuid": True,
                    # Object-scoped option -- never pane_start_command.
                    "option": world.owner,
                }
                world.foreign = {
                    "id": "@foreign", "session": "$operator", "name": "work",
                    "pane": "%foreign", "pid": "30", "agent": "31",
                    "present": True, "pane_dead": False, "alive": True,
                    "uuid": False, "option": "",
                }
                world.session_options = {"$old": "", "$moved": ""}
                world.window_options = {
                    "@old": "", "@new": world.owner, "@foreign": "",
                }
                world.global_window_options = dict(world.window_options)
                world.server_generation = 1
                world.siblings = {"@old": {"%sibling"}}
                world.calls = []
                world.fault_history = []
                world.releases = []
                world.kill_proofs = []
                world.global_absence_read = False
                world.exact_absence_read = False

            def fault(world, surface):
                if surface not in world.choices:
                    raise AssertionError("unplanned observation surface: %s" % surface)
                queue = world.choices[surface]
                outcome = queue.pop(0) if queue else "ok"
                world.fault_history.append((surface, outcome))
                coverage[surface].add(outcome)
                return outcome

            def transition(world, name):
                # World mutations are distinct from the observation faults.
                if name == "move-rename":
                    world.replacement["session"] = "$moved"
                    world.replacement["name"] = "renamed"
                elif name == "move-original":
                    world.original["session"] = "$moved"
                    world.original["id"] = "@elsewhere"
                elif name == "reuse-pid":
                    world.original["started"] = 901.0
                elif name == "other-uuid":
                    world.original["agent"] = "11"
                elif name == "original-dead":
                    # remain-on-exit keeps the tmux row while its foreground
                    # process is dead.  This must classify as changed, not
                    # the double-proved absence path.
                    world.original["alive"] = False
                    world.original["pane_dead"] = True
                elif name == "nested-holder":
                    world.original["uuid"] = False
                elif name == "option-lost":
                    world.replacement["option"] = ""
                    world.window_options["@new"] = ""
                    world.global_window_options["@new"] = ""
                elif name == "copy-marker":
                    world.foreign["option"] = world.owner
                    world.window_options["@foreign"] = world.owner
                    world.global_window_options["@foreign"] = world.owner
                elif name == "reuse-name":
                    world.foreign["name"] = world.replacement["name"]
                elif name == "kill-externally":
                    world.replacement["alive"] = False
                    world.replacement["present"] = False
                elif name == "session-option-shadow":
                    # list-windows renders this inherited value even while a
                    # strict `show-options -w` must reject @new as unset.
                    world.window_options["@new"] = ""
                    world.global_window_options["@new"] = ""
                    world.session_options["$old"] = world.owner
                    world.replacement["option"] = ""
                elif name == "server-generation-reuse":
                    world.server_generation += 1
                    world.replacement["option"] = ""
                    world.window_options["@new"] = ""
                    world.global_window_options["@new"] = ""
                elif name == "global-foreign-strict-nonce":
                    # A global format can see an inherited/corrupted value;
                    # the strict object read still sees our nonce.  Neither
                    # observation wins: the resolver must stay unreadable.
                    world.global_window_options["@new"] = "FOREIGN"
                    world.window_options["@new"] = world.owner
                elif name == "original-sibling":
                    world.siblings.setdefault(world.original["id"], set()).add("%sibling")

            def holders(world):
                holders = sum(int(item["alive"] and item.get("uuid")) for item in (
                    world.original, world.replacement,
                ))
                # `nested-holder` keeps the UUID alive outside %old's tree.
                return holders + int(
                    world.original["alive"] and not world.original.get("uuid")
                )

            def windows(world, *, exact=None):
                rows = []
                for item in (world.original, world.replacement, world.foreign):
                    if item["present"] and (exact is None or item["id"] == exact):
                        # tmux format expansion inherits a session user
                        # option.  It is intentionally distinct from the
                        # strict window option used for destructive proof.
                        option = world.global_window_options.get(item["id"], item.get("option", ""))
                        if not option:
                            option = world.session_options.get(item["session"], "")
                        rows.append("%s\t%s\t%s\t%s" % (
                            item["id"], item["session"], item["name"],
                            option,
                        ))
                return rows

            def panes(world, *, exact=None):
                rows = []
                for item in (world.original, world.replacement, world.foreign):
                    if item["present"] and (exact is None or item["pane"] == exact):
                        rows.append("%s\t%s\t%s\t%s\t%s" % (
                            item["session"], item["id"], item["pane"], item["pid"],
                            "1" if item["pane_dead"] else "0",
                        ))
                for window, sibling_panes in world.siblings.items():
                    if window == world.original["id"] and world.original["present"]:
                        rows.extend(
                            "%s\t%s\t%s\t11\t0" % (
                                world.original["session"], window, pane,
                            ) for pane in sorted(sibling_panes)
                        )
                return rows

            def process_inventory(world):
                result = {}
                for item, home in ((world.original, self.old_home), (world.replacement, self.target_home)):
                    if item["alive"]:
                        result[item["pid"]] = {
                            "parent": "1", "argv": ["zsh"], "executable": "zsh",
                        }
                        result[item["agent"]] = {
                            "parent": item["pid"],
                            "argv": (
                                self.claude_runtime_argv()
                                if item.get("uuid") else ["claude", "--continue"]
                            ),
                            "start_time": item["started"],
                            "environment": ["CLAUDE_CONFIG_DIR=%s" % home],
                            "open_paths": (
                                ["/tmp/%s.jsonl" % UUID] if item.get("uuid") else []
                            ),
                        }
                if not world.original.get("uuid") and world.original["alive"]:
                    # Same UUID, deliberately outside %old's pane tree.
                    result["99"] = {
                        "parent": "1", "argv": self.claude_runtime_argv(),
                        "executable": "claude", "start_time": 900.0,
                        "environment": ["CLAUDE_CONFIG_DIR=%s" % self.old_home],
                        "open_paths": ["/tmp/%s.jsonl" % UUID],
                    }
                return result

            def assert_invariants(world, reservation):
                if world.original["alive"]:
                    self.assertGreaterEqual(
                        world.holders(), 1,
                        "WORLD original alive but no UUID holder remained",
                    )
                self.assertLessEqual(
                    len(world.releases), 1, "claim released more than once",
                )
                for call in world.calls:
                    if "-t" in call:
                        target = call[call.index("-t") + 1]
                        self.assertRegex(target, r"^[\$@%]", call)
                        self.assertNotIn(target, {reservation["name"], reservation["session"]})

            def tmux(world, arguments, **_kwargs):
                # This is also an invariant at every real subprocess boundary.
                lock = self.daemon.acquire_control_lock(timeout_seconds=0)
                self.assertIsNotNone(lock, "subprocess attempted under control.lock")
                self.daemon.release_control_lock(lock)
                command = list(arguments)
                world.calls.append(command)
                action = command[1]
                target = command[command.index("-t") + 1] if "-t" in command else ""
                if action in ("new-window", "new-session"):
                    outcome = world.fault("create")
                    if outcome == "timeout-after-create":
                        # tmux accepted the mutation, but no reply reached
                        # the caller, so set-option has not run yet.
                        world.replacement["alive"] = True
                        world.replacement["present"] = True
                        world.replacement["pane_dead"] = False
                        world.replacement["option"] = ""
                        world.window_options["@new"] = ""
                        return 127, "", "timeout"
                    if outcome in ("rc-nonzero", "timeout"):
                        return (127 if outcome == "timeout" else 1), "", outcome
                    if outcome in ("malformed-row", "shifted-fields"):
                        return 0, "@new\t%new\textra", ""
                    world.replacement["alive"] = True
                    world.replacement["present"] = True
                    world.replacement["pane_dead"] = False
                    return 0, "@new\t%new", ""
                if action == "set-option":
                    outcome = world.fault("set-option")
                    if outcome in ("rc-nonzero", "timeout", "timeout-after-create"):
                        return (127 if outcome == "timeout" else 1), "", outcome
                    world.replacement["option"] = world.owner
                    world.window_options["@new"] = world.owner
                    world.global_window_options["@new"] = world.owner
                    return 0, "", ""
                if action in ("rename-window", "rename-session"):
                    outcome = world.fault("rename")
                    if outcome in ("rc-nonzero", "timeout", "timeout-after-create"):
                        return (127 if outcome == "timeout" else 1), "", outcome
                    if action == "rename-window":
                        world.replacement["name"] = command[-1]
                    return 0, "", ""
                if action in ("list-windows", "list-sessions"):
                    outcome = world.fault(
                        "exact-probe" if target.startswith("$")
                        else "replacement-inventory"
                    )
                    if outcome in ("rc-nonzero", "timeout", "timeout-after-create"):
                        return (127 if outcome == "timeout" else 1), "", outcome
                    if target.startswith("$"):
                        live = any(
                            item["present"] and item["session"] == target
                            for item in (world.original, world.replacement, world.foreign)
                        )
                        if not live and outcome == "ok":
                            world.exact_absence_read = True
                            return 1, "", "can't find session: %s" % target
                        if outcome == "truncated":
                            return 0, "", ""
                        if outcome in ("malformed-row", "shifted-fields"):
                            return 0, "malformed\n", ""
                    rows = world.windows(exact=target if target.startswith("@") else None)
                    if outcome == "truncated":
                        rows = [row for row in rows if not row.startswith("@new")]
                    elif outcome == "malformed-row":
                        rows.append("malformed")
                    elif outcome == "shifted-fields":
                        rows = [row + "\textra" for row in rows]
                    if (
                        outcome in ("ok", "truncated") and target == ""
                        and not world.replacement["present"]
                    ):
                        world.global_absence_read = True
                    return 0, "\n".join(rows) + ("\n" if rows else ""), ""
                if action == "list-panes":
                    if target.startswith("@"):
                        outcome = world.fault("exact-probe")
                        if outcome in ("rc-nonzero", "timeout", "timeout-after-create"):
                            return (127 if outcome == "timeout" else 1), "", outcome
                        candidate = next((item for item in (
                            world.original, world.replacement, world.foreign,
                        ) if item["id"] == target and item["present"]), None)
                        if candidate is None:
                            if outcome == "ok" and target == world.replacement["id"]:
                                world.exact_absence_read = True
                            if outcome == "ok":
                                return 1, "", "can't find window: %s" % target
                            if outcome == "truncated":
                                return 0, "", ""
                            return 0, "malformed\n", ""
                        return 0, "%s\t%s\n" % (candidate["pane"], candidate["pid"]), ""
                    if target.startswith("%"):
                        outcome = world.fault("exact-probe")
                        if outcome in ("rc-nonzero", "timeout", "timeout-after-create"):
                            return (127 if outcome == "timeout" else 1), "", outcome
                        if not world.original["present"] and outcome == "ok":
                            world.exact_absence_read = True
                            return 1, "", "can't find pane: %s" % target
                        if outcome == "truncated":
                            return 0, "", ""
                        if outcome in ("malformed-row", "shifted-fields"):
                            return 0, "malformed\n", ""
                        return 0, "%s\n" % target, ""
                    outcome = world.fault("original-reprobe")
                    if outcome in ("rc-nonzero", "timeout", "timeout-after-create"):
                        return (127 if outcome == "timeout" else 1), "", outcome
                    rows = world.panes()
                    if outcome == "truncated":
                        rows = [row for row in rows if "%old" not in row]
                    elif outcome == "malformed-row":
                        rows.append("malformed")
                    elif outcome == "shifted-fields":
                        rows = [row + "\textra" for row in rows]
                    return 0, "\n".join(rows) + ("\n" if rows else ""), ""
                if action == "display-message":
                    outcome = world.fault("display-readiness")
                    if outcome in ("rc-nonzero", "timeout", "timeout-after-create"):
                        # Transport failure is deliberately not a semantic
                        # tmux absence response.
                        return (127 if outcome == "timeout" else 1), "", "fixture %s" % outcome
                    if target == "%old":
                        if not world.original["present"]:
                            return 1, "", "can't find pane: %old"
                        return 0, "%old\t10", ""
                    if target == "%new":
                        return 0, "20\t0\t", ""
                    if target == "@new":
                        if not world.replacement["present"]:
                            world.exact_absence_read = True
                            return 1, "", "can't find window: @new"
                        return 0, world.replacement["option"] + "\n", ""
                    return 1, "", "can't find window: %s" % target
                if action == "show-options":
                    outcome = world.fault("strict-owner")
                    if outcome in ("rc-nonzero", "timeout", "timeout-after-create"):
                        return (127 if outcome == "timeout" else 1), "", outcome
                    if target == "@new" and world.replacement["present"]:
                        option = world.window_options.get("@new", "")
                        if not option:
                            # Real tmux 3.4 strict option reads are not a
                            # blank rc-0 response: `invalid option` is the
                            # semantic unset result.
                            return 1, "", "invalid option: @subswitch_owner"
                        return 0, option + "\n", ""
                    if any(
                        item["present"] and item["id"] == target
                        for item in (world.original, world.foreign)
                    ):
                        return 1, "", "invalid option: @subswitch_owner"
                    return 1, "", "can't find window: %s" % target
                if action == "capture-pane":
                    outcome = world.fault("display-readiness")
                    if outcome in ("rc-nonzero", "timeout", "timeout-after-create"):
                        return (127 if outcome == "timeout" else 1), "", outcome
                    return 0, "❯\n", ""
                if action in ("kill-window", "kill-session", "kill-pane"):
                    outcome = world.fault("kill")
                    if outcome in ("rc-nonzero", "timeout", "timeout-after-create"):
                        return (127 if outcome == "timeout" else 1), "", outcome
                    if target == "@new":
                        # A real kill is the only transition that removes it.
                        world.replacement["alive"] = False
                        world.replacement["present"] = False
                        world.kill_proofs.append("owned-kill")
                    elif target == world.original["pane"]:
                        # Only the exact pinned pane is a safe destructive
                        # unit.  A sibling or a moved pane must remain unless
                        # its own stable ID is the target.
                        world.original["alive"] = False
                        world.original["present"] = False
                    elif target in ("@old", "$old"):
                        raise AssertionError("container kill is not an exact pane mutation: %s" % target)
                    return 0, "", ""
                if action == "send-keys":
                    return 0, "", ""
                raise AssertionError(command)

        for ordinal, (label, forced_case) in enumerate(forced):
            choices = {surface: "ok" for surface in surfaces}
            choices.update({key: value for key, value in forced_case.items() if key in choices})
            seed_cases = [(ordinal, label, choices, forced_case)]
            for seed, label, choices, forced_case in seed_cases:
                try:
                    self._run_world_sequence(
                        World(seed, choices, forced_case), label,
                        drive_creation=True,
                    )
                except Exception as error:
                    failures.append((seed, label, str(error)))

        # Controller-specific fault deck: all create/option/rename/readiness
        # surfaces run through resume_claude_panes, not merely coverage bits.
        controller_seed = 100
        for surface in surfaces:
            for fault in faults:
                choices = {name: "ok" for name in surfaces}
                choices[surface] = fault
                try:
                    self._run_world_sequence(
                        World(controller_seed, choices),
                        "controller-%s-%s" % (surface, fault),
                        drive_creation=True,
                    )
                except Exception as error:
                    failures.append((
                        controller_seed, "controller-%s-%s" % (surface, fault),
                        str(error),
                    ))
                controller_seed += 1

        seed_start = int(os.environ.get("SUBSWITCH_FOLD56_SEED_START", "10000"))
        seed_end = int(os.environ.get("SUBSWITCH_FOLD56_SEED_END", "13000"))
        self.assertEqual(3_000, seed_end - seed_start, "fresh seed range must contain 3,000 worlds")
        for seed in range(seed_start, seed_end):
            rng = random.Random(seed)
            choices = {surface: rng.choice(faults) for surface in surfaces}
            mutation = rng.choice((
                "move-rename", "reuse-name", "kill-externally", "copy-marker",
                "option-lost", "move-original", "",
            ))
            try:
                self._run_world_sequence(
                    World(seed, choices, {"mutation": mutation}),
                    mutation or "random", drive_creation=False,
                )
            except Exception as error:
                failures.append((seed, json.dumps(choices, sort_keys=True), str(error)))

        self.assertTrue(all(values == set(faults) for values in coverage.values()), coverage)
        if failures:
            seed, trace, error = failures[0]
            self.fail("first failing sequence seed=%s trace=%s error=%s" % (seed, trace, error))
        print("FORCED_DECK=%d FRESH_RANGE_%d_%d=%d" % (
            len(forced), seed_start, seed_end - 1, seed_end - seed_start,
        ))

    def _run_world_sequence(self, world, label, *, drive_creation):
        """Run cleanup + original proof through daemon paths, then clear reads."""
        if drive_creation:
            self._drive_world_creation_controller(world)
        world.transition(str(world.forced_case.get("mutation") or ""))
        if label == "idless-copied-marker":
            # The timeout journal has no created object; the only matching
            # option belongs to a foreign object and must never be adopted.
            world.replacement["alive"] = False
            world.replacement["present"] = False
        state = self.daemon.default_state()
        reservation = {
            "attemptId": "a%s" % world.seed, "kind": "window", "session": "forge",
            "name": "subswitch-forge-a%s" % world.seed, "ownerMarker": world.owner,
            "status": "created", "sessionId": UUID, "fingerprint": "fp-%s" % world.seed,
            "originalSessionId": "$old", "originalWindowId": "@old", "originalPaneId": "%old",
            "originalPanePid": "10", "originalAgentPid": "10", "originalAgentStartedAt": 900.0,
            "objectId": "" if world.forced_case.get("idless") else "@new",
            "windowId": "@new", "paneId": "%new", "replacementStartedAt": 1.0,
            "rollbackPending": True,
        }
        state["claudeReplacementReservations"] = {reservation["attemptId"]: reservation}
        state["claudePanes"]["%old"] = {
            "resumeAttemptFingerprint": reservation["fingerprint"],
            "resumeAttempts": {UUID: {"timestamps": [1.0], "lastAttemptAt": 1.0}},
        }
        original_release = self.daemon._release_claude_resume_attempt

        def release(candidate, candidate_state):
            released = original_release(candidate, candidate_state)
            if released:
                world.releases.append(candidate["attemptId"])
            return released

        with patch.object(self.daemon, "run_command", side_effect=world.tmux), \
             patch.object(self.daemon, "_persist_claude_replacement_reservations"), \
             patch.object(self.daemon, "_release_claude_resume_attempt", side_effect=release):
            # These are the real resolver/cleanup and pinned-original paths.
            cleanup = self.daemon._cleanup_named_claude_replacement
            if "inventory_source" in inspect.signature(cleanup).parameters:
                cleanup(reservation, state, self.log, world.process_inventory)
            else:
                cleanup(reservation, state, self.log)
            world.assert_invariants(reservation)
            original_result = self.daemon._reverify_original_claude_pane(
                reservation, self.hit(), UUID, world.process_inventory, self.log,
            )
            if label == "original-dead":
                self.assertTrue(
                    any(row.endswith("\t1") for row in world.panes()),
                    "remain-on-exit original must remain visible with pane_dead=1",
                )
                self.assertEqual("changed", original_result[0])
            world.assert_invariants(reservation)
            # Queue entries are consumed independently.  Mutations can occur
            # between reconciliation ticks without rewriting a past read.
            between_ticks = tuple(world.forced_case.get("betweenTicks") or ())
            for tick in range(3):
                if reservation.get("status") not in ("created", "reserved", "cutover"):
                    break
                if tick < len(between_ticks):
                    world.transition(str(between_ticks[tick]))
                self.daemon.reconcile_claude_replacement_reservations(
                    state, self.log, 10_000.0 + tick, inventory_source=world.process_inventory,
                )
                world.assert_invariants(reservation)

        permanently_ambiguous = bool(
            world.replacement["alive"] and (
                world.foreign["option"] == world.owner
                or world.window_options.get("@foreign") == world.owner
            ) or label == "global-foreign-strict-nonce"
        )
        if (
            world.original["alive"] and world.replacement["option"] == world.owner
            and not permanently_ambiguous
        ):
            self.assertLessEqual(world.holders(), 1, "faults cleared but two UUID holders remain: %s" % label)
        if world.releases:
            self.assertTrue(
                world.kill_proofs or (
                    world.global_absence_read and world.exact_absence_read
                ),
                "release requires double-proved absence or ownership-proved kill "
                "status=%s proofs=%s global=%s exact=%s calls=%s" % (
                    reservation.get("status"), world.kill_proofs,
                    world.global_absence_read, world.exact_absence_read, world.calls,
                ),
            )
        if label == "global-foreign-strict-nonce":
            self.assertEqual("created", reservation.get("status"))
            self.assertEqual("lookup-unreadable", reservation.get("cleanupStatus"))
            self.assertFalse(world.kill_proofs, "owner contradiction must never resolve to kill")

    def _drive_world_creation_controller(self, source_world):
        """Exercise create, option confirmation, rename and readiness in resume.

        It intentionally uses a separate world: controller creation is an
        independent transition, while the following reconciliation starts from
        an independently journaled, possibly time-out-created replacement.
        That prevents an observation fault from becoming a world mutation.
        """
        choices = {name: list(outcomes) for name, outcomes in source_world.choices.items()}
        world = source_world.__class__(source_world.seed, choices, source_world.forced_case)
        world.replacement["alive"] = False
        world.replacement["present"] = False
        world.replacement["option"] = ""
        state = self.daemon.default_state()
        reservation = {
            "attemptId": "create-%s" % world.seed, "kind": "window",
            "session": "forge", "name": "subswitch-create-%s" % world.seed,
            "ownerMarker": world.owner, "status": "reserved", "sessionId": UUID,
            "fingerprint": "create-%s" % world.seed, "originalSessionId": "$old",
            "originalWindowId": "@old", "originalPaneId": "%old",
            "originalPanePid": "10", "originalAgentPid": "10",
            "originalAgentStartedAt": 900.0, "home": str(self.old_home),
        }

        def claim(*_args, **_kwargs):
            state["claudeReplacementReservations"][reservation["attemptId"]] = reservation
            state["claudePanes"]["%old"] = {
                "resumeAttemptFingerprint": reservation["fingerprint"],
                "resumeAttempts": {UUID: {"timestamps": [1.0], "lastAttemptAt": 1.0}},
            }
            return reservation, ""

        with patch.object(self.daemon, "run_command", side_effect=world.tmux), \
             patch.object(self.daemon, "_claim_claude_resume", side_effect=claim), \
             patch.object(self.daemon, "_persist_claude_replacement_reservations"), \
             patch.object(self.daemon, "_reload_claude_replacement_claim", return_value=True), \
             patch.object(self.daemon, "_authorize_claude_resume_observation", return_value=True), \
             patch.object(self.daemon, "claude_resume_uuid", return_value=("argv", UUID)), \
             patch.object(self.daemon, "_claude_prompt_and_message", return_value=True):
            self.daemon.resume_claude_panes(
                [self.hit()], self.result(), self.config(), state, 1_000.0, True,
                self.log, landed_account="2", inventory_source=world.process_inventory,
            )
        world.assert_invariants({"name": reservation["name"], "session": "forge"})


class SuccessPathPersistenceContracts(Fold56ResumeTestCase):
    def config(self, **watcher):
        config = super().config(**watcher)
        # `_prepare_resume_mode_tick` always sets this for Claude in
        # production, so the durable outcome write is part of the contract.
        config["_persistResumeOutcome"] = True
        return config

    def test_successful_resume_persists_the_original_pane_record(self):
        _clock, _calls, moved, state = self._run(5)

        self.assertTrue(moved)
        record = state["claudePanes"]["%old"]
        self.assertEqual(1_000.0, record["lastResumeAt"])
        self.assertEqual("fold56-a", record["fingerprint"])
        self.assertEqual(UUID, record["sessionId"])
        self.assertTrue(str(record["target"]).endswith("claude-target"))
        disk = json.loads(
            self.daemon.STATE_PATH.read_text(encoding="utf-8")
        )["claudePanes"]["%old"]
        self.assertEqual(1_000.0, disk["lastResumeAt"])
        self.assertEqual("fold56-a", disk["fingerprint"])
        self.assertEqual(UUID, disk["sessionId"])

        reloaded = self.daemon.merge_state(
            self.daemon.load_json(self.daemon.STATE_PATH, {})
        )
        second_calls = []

        def tmux(arguments, **_kwargs):
            second_calls.append(list(arguments))
            return 0, "", ""

        with patch.object(self.daemon, "run_command", side_effect=tmux):
            again = self.daemon.resume_claude_panes(
                [self.hit()], self.result(), self.config(), reloaded,
                1_599.0, True, self.log, landed_account="2",
                        inventory_source=self.original_inventory,
            )

        self.assertEqual([], again)
        self.assertEqual([], [
            item for item in second_calls
            if item[1] in ("new-window", "new-session")
        ])

    def test_handoff_gets_zero_credit_until_exact_post_dispatch_model_work(self):
        _clock, _calls, moved, state = self._run(5)

        self.assertTrue(moved)
        reservation = next(iter(state["claudeReplacementReservations"].values()))
        proof = reservation["progressObservation"]
        self.assertEqual("prepared", proof["status"])
        self.assertEqual(0, state["operationalCounters"]["panes_resumed"])
        self.assertEqual(0, state["claudeAutoResumes"])

        # The handoff dispatcher has sent Enter, but the observer grants
        # credit only after a complete new assistant record in that exact file.
        reservation["handoffStatus"] = "sent"
        observed_at = float(proof["startedAt"]) + 1.0
        event = {
            "type": "assistant", "sessionId": UUID,
            "timestamp": datetime.fromtimestamp(
                observed_at, timezone.utc,
            ).isoformat().replace("+00:00", "Z"),
            "message": {
                "role": "assistant", "model": "claude-fable-5-1",
                "id": "msg_recovery_progress",
                "content": [{"type": "text", "text": "Recovered work."}],
            },
        }
        with Path(proof["transcriptPath"]).open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(event) + "\n")
        inventory = self.replacement_inventory()
        inventory.pop("10")
        self.assertTrue(self.daemon._confirm_claude_replacement_progress(
            reservation, state, observed_at + 1.0, self.log, inventory,
        ))
        self.assertEqual(1, state["operationalCounters"]["panes_resumed"])
        self.assertEqual(1, state["claudeAutoResumes"])


class ReclaimWarnRateLimitContracts(Fold56ResumeTestCase):
    def test_unresolvable_reclaim_warns_once_per_ten_minutes(self):
        self.assertEqual(600.0, self.daemon.CUTOVER_RECLAIM_WARN_SECONDS)
        state = self.daemon.default_state()
        reservation = {
            "attemptId": "a2", "kind": "session", "session": "forge",
            "name": "subswitch-forge-a2", "ownerMarker": "boot0:a2",
            "status": "cutover", "sessionId": UUID, "fingerprint": "fold56-a",
            "originalPaneId": "%old", "objectId": "$new", "paneId": "%new",
            "windowId": "@new",
        }
        state["claudeReplacementReservations"] = {"a2": reservation}
        calls = []

        def tmux(arguments, **_kwargs):
            calls.append(list(arguments))
            if arguments[1] == "list-sessions":
                return 0, (
                    "$old\tforge\t\n"
                    "$new\tsubswitch-forge-a2\tboot0:a2\n"
                ), ""
            if arguments[1] == "show-options":
                if arguments[arguments.index("-t") + 1] == "$new":
                    return 0, "boot0:a2\n", ""
                return 1, "", "invalid option: @subswitch_owner"
            if arguments[1] == "rename-session":
                return 1, "", "duplicate session: forge"
            raise AssertionError(arguments)

        with patch.object(self.daemon, "run_command", side_effect=tmux):
            results = [
                self.daemon._finalize_cutover_recovery(
                    reservation, state, self.log, moment,
                )
                for moment in (1_000.0, 1_100.0, 1_599.0, 1_601.0)
            ]

        self.assertEqual([True, False, False, True], results)
        self.assertEqual(
            2,
            self.log.path.read_text(encoding="utf-8").count(
                "reclaim unresolved"
            ),
        )
        self.assertEqual("cutover", reservation["status"])
        self.assertEqual(
            [], [item for item in calls if item[1].startswith("kill-")]
        )


class ResumeFeedAndRemedyContracts(Fold56ResumeTestCase):
    def test_enforce_auth_dead_feed_has_a_single_owner(self):
        source = inspect.getsource(self.daemon._tick_post_acquisition)
        self.assertNotIn("claude_hits_by_pane", source)
        self.assertNotIn("moved: List[str] = []", source)

    def test_resume_failed_incident_names_the_controller_path(self):
        state = self.daemon.default_state()
        self.daemon._resume_failed(
            "claude", self.hit(), UUID, "readiness never proved",
            state, 1_000.0, self.log, False,
        )
        incident = next(iter(state["incidents"].values()))
        self.assertIn(
            "manual remedy: subswitchctl resume forge", incident["detail"],
        )
        self.assertNotIn("forge-resume", incident["detail"])


if __name__ == "__main__":
    import unittest

    unittest.main()
