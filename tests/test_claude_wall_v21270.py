"""Claude Code 2.1.270 Fable wall and bash-wrapper discovery regressions."""

import copy
import json
import tempfile

from pathlib import Path
from unittest.mock import patch

from tests.test_subswitchd_unit import SubswitchdTestCase


UUID = "123e4567-3fad-4420-80a5-e2024ef5fac1"
WRAPPER_PID = "2367324"
CLAUDE_PID = "2367347"
HOME = "/home/fixture/.claude-1"
FIXTURE = (
    Path(__file__).parent / "fixtures" / "claude-v21270-fable-wall.txt"
)
MANUAL_FIXTURE = (
    Path(__file__).parent / "fixtures" / "claude-v21270-fable-manual-wall.txt"
)
V21274_AUTO_UPDATE_FAILED_FIXTURE = (
    Path(__file__).parent / "fixtures" /
    "claude-v21274-fable-auto-update-failed-wall.txt"
)


class ClaudeWallV21270Tests(SubswitchdTestCase):
    def _capture(self):
        return FIXTURE.read_text(encoding="utf-8")

    def _manual_capture(self):
        return MANUAL_FIXTURE.read_text(encoding="utf-8")

    def test_v21274_auto_update_failure_is_current_chrome_after_fable_wall(self):
        """The captured 2.1.274 updater failure does not make the wall history."""

        capture = V21274_AUTO_UPDATE_FAILED_FIXTURE.read_text(encoding="utf-8")

        walked = self.daemon._claude_tui_status_walk(capture.splitlines())

        self.assertTrue(walked.wall_is_current)
        self.assertEqual("current", walked.wall_recognition_reason)
        self.assertEqual("fable", walked.wall_match.kind)
        self.assertIsNotNone(self.daemon._claude_wall_match(capture))

        pane_line = (
            f"%2274\t{WRAPPER_PID}\tbash\t42\towned-wait-cancel\twork\t/work\t@1\t$1\tbash\n"
        )
        with patch.object(
            self.daemon, "run_command",
            side_effect=[(0, pane_line, ""), (0, capture, "")],
        ), patch.object(self.daemon, "refresh_forge_registry"):
            hits = self.daemon.scan_claude_panes(
                self.daemon.default_state(), 1000.0, self.log,
                inventory_source=self._inventory, config={"homes": [HOME]},
            )

        self.assertEqual(1, len(hits))
        self.assertEqual("fable", hits[0]["wallKind"])

    def test_v21274_auto_update_failure_never_overrides_a_draft_or_spinner(self):
        capture = V21274_AUTO_UPDATE_FAILED_FIXTURE.read_text(encoding="utf-8")
        variants = {
            "draft": capture.replace("❯\u00a0", "❯ preserve unsent draft"),
            "compact": capture.replace(
                "✻ Baked for 0s · done 4:25 AM", "✻ Thinking… (compacting)",
            ),
        }

        for label, variant in variants.items():
            with self.subTest(label=label):
                walked = self.daemon._claude_tui_status_walk(variant.splitlines())
                self.assertFalse(walked.wall_is_current)
                self.assertIsNone(self.daemon._claude_wall_match(variant))

    def test_v21274_full_width_auto_update_failure(self):
        capture = V21274_AUTO_UPDATE_FAILED_FIXTURE.read_text(encoding="utf-8")
        capture = capture.replace("@anthropic-a…", "@anthropic-ai/claude-code")
        self.assertTrue(self.daemon._claude_tui_status_walk(capture.splitlines()).wall_is_current)
        self.assertIsNotNone(self.daemon._claude_wall_match(capture))

    def _inventory(self):
        return {
            WRAPPER_PID: {
                "parent": "1",
                "argv": ["bash", str(Path.home() / ".local/bin/forge-shell"), "customer-a-2", "--b64", "fixture-command"],
                "executable": "bash",
            },
            CLAUDE_PID: {
                "parent": WRAPPER_PID,
                "argv": [
                    "/usr/bin/claude", "--model", "claude-fable-5-1",
                    "--permission-mode", "bypassPermissions", "--resume", UUID,
                ],
                "executable": "claude",
                "environment": ["CLAUDE_CONFIG_DIR=" + HOME],
                "start_time": 1234.0,
            },
        }

    def _scan_unrecognized_history(self, capture, transcript, *, session=True, now=2000.0):
        """Scan a redacted terminal shape with optional exact JSONL proof."""

        pane_line = (
            f"%1220\t{WRAPPER_PID}\tbash\t42\tredacted-work\twork\t/work\t@1\t$1\tbash\n"
        )
        commands = []

        def command(arguments, **_kwargs):
            commands.append(list(arguments))
            if arguments[0:2] == ["tmux", "list-panes"]:
                return 0, pane_line, ""
            if arguments[0:2] == ["tmux", "capture-pane"]:
                return 0, capture, ""
            raise AssertionError(arguments)

        candidates = []
        with patch.object(self.daemon, "run_command", side_effect=command), \
                patch.object(self.daemon, "refresh_forge_registry"), \
                patch.object(
                    self.daemon, "claude_live_uuid",
                    return_value=("argv", UUID) if session else ("", None),
                ), patch.object(
                    self.daemon, "_claude_transcript_evidence", return_value=transcript,
                ), patch.object(
                    self.daemon, "_proc_start_epoch", return_value=900.0,
                ):
            state = self.daemon.default_state()
            hits = self.daemon.scan_claude_panes(
                state, now, self.log, inventory_source=self._inventory,
                config={"homes": [HOME]}, pane_inventory=candidates,
            )
        return state, hits, candidates, commands

    def _unrecognized_historical_capture(self, banner=None):
        banner = banner or (
            "You've reached your Fable limit. Switch to another model, or manage "
            "usage credits at claude.ai/settings/usage?from=cc_cli_limit_message, to continue."
        )
        # Synthetic/redacted: old banner, later work/monitor chrome, and an
        # unsent draft reproduce the structural wall without customer text.
        return (
            "  ⎿  " + banner + "\n"
            "     /usage-credits to finish what you're working on.\n"
            "● Assistant progress after the earlier rejection.\n"
            "  redacted completed work\n"
            "● Monitor: 2 monitors active\n"
            "  Fable 5.1 | ctx: 2k/10k | redacted\n"
            "  ⏵⏵ bypass permissions on · ← for agents\n"
            "❯ redacted unsent draft\n"
        )

    def test_exact_transcript_progress_suppresses_historical_grammar_capture(self):
        capture = self._unrecognized_historical_capture()
        frame = self.daemon._claude_tui_status_walk(capture.splitlines())
        self.assertIsNone(frame.wall_recognition_reason)
        banner = self.daemon._claude_visible_wall_match(capture)[0]
        evidence = {
            "wallStatus": banner, "wallKind": "fable", "wallAt": 1000.0,
            "progress": True, "progressAt": 1500.0, "structuredQuota": False,
        }

        state, hits, candidates, commands = self._scan_unrecognized_history(capture, evidence)

        self.assertEqual([], hits)
        self.assertFalse(state.get("wallMissCaptures"))
        self.assertEqual(0, state["operationalCounters"].get("wall_panes_unrecognized", 0))
        self.assertEqual(capture, candidates[0]["screenCapture"])
        self.assertFalse(any(command[1] == "send-keys" for command in commands))

    def test_new_or_unproven_unrecognized_wall_keeps_grammar_telemetry(self):
        capture = self._unrecognized_historical_capture()
        banner = self.daemon._claude_visible_wall_match(capture)[0]
        cases = {
            "different-old-wall": {
                "wallStatus": "You've hit your weekly limit", "wallAt": 1000.0,
                "progress": True, "progressAt": 1500.0,
            },
            "future-progress": {
                "wallStatus": banner, "wallAt": 1000.0,
                "progress": True, "progressAt": 2500.0,
            },
            "new-same-banner-rejection": {
                "wallStatus": banner, "wallAt": 1700.0,
                "progress": False, "progressAt": 1500.0,
            },
            "missing-progress-time": {
                "wallStatus": banner, "wallAt": 1000.0, "progress": True,
            },
            "unrecognized-current-draft": {},
        }
        for label, evidence in cases.items():
            with self.subTest(label=label):
                state, hits, candidates, _ = self._scan_unrecognized_history(
                    capture, evidence, session=label != "unrecognized-current-draft",
                )
                self.assertEqual([], hits)
                self.assertTrue(state.get("wallMissCaptures"))
                self.assertEqual(1, state["operationalCounters"]["wall_panes_unrecognized"])
                self.assertEqual(capture, candidates[0]["screenCapture"])

    def test_nonwall_transcript_receipt_does_not_become_unknown_wall_evidence(self):
        """A user-turn receipt is diagnostic/progress context, not a wall."""

        capture = self._unrecognized_historical_capture()
        with tempfile.TemporaryDirectory() as tmp:
            transcript = Path(tmp) / (UUID + ".jsonl")
            transcript.write_text(json.dumps({
                "type": "user", "sessionId": UUID,
                "timestamp": "1970-01-01T00:25:00Z",
                "message": {"role": "user", "content": "redacted work"},
            }) + "\n")
            receipt = self.daemon._claude_jsonl_tail_evidence(
                str(transcript), expected_session=UUID,
            )

        self.assertEqual(1500.0, receipt["latestUserAt"])
        self.assertIsNone(receipt["wallAt"])
        self.assertFalse(receipt["progress"])
        state, hits, _, _ = self._scan_unrecognized_history(capture, receipt)

        self.assertEqual([], hits)
        self.assertNotIn("transcriptWall", state["claudePanes"]["%1220"])

        # Preserve report-only handling of a genuine but malformed wall: its
        # event clock is evidence even when its status text is unavailable.
        state, hits, _, _ = self._scan_unrecognized_history(capture, {
            "wallAt": 1000.0,
            "progress": False,
            "structuredQuota": False,
        })
        self.assertEqual([], hits)
        malformed = state["claudePanes"]["%1220"]["transcriptWall"]
        self.assertEqual(1000.0, malformed["observedAt"])
        self.assertEqual("", malformed["wallStatus"])

    def test_historical_native_quota_text_with_later_real_progress_suppresses_old_banner_telemetry(self):
        """The real JSONL reader distinguishes a cleared native wall from a new one."""

        banner = "You've hit your weekly limit · resets Sep 17, 4pm (Europe/Berlin)"
        capture = self._unrecognized_historical_capture(banner)
        native = {
            "type": "assistant", "sessionId": UUID,
            "timestamp": "2026-09-14T15:00:00Z", "apiErrorStatus": 429,
            "error": "rate_limit", "isApiErrorMessage": True,
            "quotaLimits": {"status": "rejected", "rateLimitType": "seven_day",
                            "resetsAt": 1789653600},
            "message": {"role": "assistant", "model": "<synthetic>",
                        "content": [{"type": "text", "text": banner}]},
        }
        user = {"type": "user", "sessionId": UUID,
                "timestamp": "2026-09-14T15:00:02Z",
                "message": {"role": "user", "content": "redacted later request"}}
        progress = {"type": "assistant", "sessionId": UUID,
                    "timestamp": "2026-09-14T15:00:03Z",
                    "message": {"role": "assistant", "model": "claude-opus-5",
                                "id": "msg_real_progress",
                                "content": [{"type": "tool_use", "id": "toolu_real",
                                             "name": "Bash"}]}}
        now = self.daemon.iso_epoch("2026-09-14T15:00:10Z")
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / ".claude"
            transcript = home / "projects" / "-redacted" / (UUID + ".jsonl")
            transcript.parent.mkdir(parents=True)
            transcript.write_text("".join(json.dumps(row) + "\n" for row in (native, user, progress)))
            inventory = self._inventory()
            inventory[CLAUDE_PID]["environment"] = ["CLAUDE_CONFIG_DIR=" + str(home)]
            inventory[CLAUDE_PID]["open_paths"] = [str(transcript)]
            pane_line = f"%1220\t{WRAPPER_PID}\tbash\t42\tredacted-work\twork\t/work\t@1\t$1\tbash\n"

            def command(arguments, **_kwargs):
                if arguments[0:2] == ["tmux", "list-panes"]:
                    return 0, pane_line, ""
                if arguments[0:2] == ["tmux", "capture-pane"]:
                    return 0, capture, ""
                raise AssertionError(arguments)

            evidence = self.daemon._claude_jsonl_tail_evidence(
                str(transcript), expected_session=UUID,
            )
            self.assertIsNone(evidence["wallStatus"])
            self.assertIsNone(evidence["wallAt"])
            self.assertTrue(evidence["progress"])
            self.assertEqual(banner, evidence["historicalWallStatus"])
            self.assertEqual(self.daemon.iso_epoch(native["timestamp"]), evidence["historicalWallAt"])

            state = self.daemon.default_state()
            with patch.object(self.daemon, "run_command", side_effect=command), \
                    patch.object(self.daemon, "refresh_forge_registry"), \
                    patch.object(self.daemon, "_proc_start_epoch", return_value=now - 100):
                hits = self.daemon.scan_claude_panes(
                    state, now, self.log, inventory_source=lambda: inventory,
                    config={"homes": [str(home)]},
                )

            fresh = copy.deepcopy(native)
            fresh["timestamp"] = "2026-09-14T15:00:04Z"
            different = copy.deepcopy(native)
            different["message"]["content"][0]["text"] = "You've hit your session limit"
            quoted = copy.deepcopy(native)
            quoted["isApiErrorMessage"] = False
            quoted["message"]["model"] = "claude-opus-5"
            future = copy.deepcopy(progress)
            future["timestamp"] = "2026-09-14T16:00:00Z"
            for label, rows in {
                "fresh-same-banner": (native, user, progress, fresh),
                "different-banner": (different, user, progress),
                "quoted-banner": (quoted, user, progress),
                "future-progress": (native, user, future),
            }.items():
                with self.subTest(label=label):
                    transcript.write_text("".join(json.dumps(row) + "\n" for row in rows))
                    other_evidence = self.daemon._claude_jsonl_tail_evidence(
                        str(transcript), expected_session=UUID,
                    )
                    other_state, _, _, _ = self._scan_unrecognized_history(
                        capture, other_evidence, now=now,
                    )
                    self.assertTrue(other_state.get("wallMissCaptures"))
            older = copy.deepcopy(different)
            older["timestamp"] = "2026-09-14T14:00:00Z"
            transcript.write_text("".join(json.dumps(row) + "\n"
                                        for row in (native, user, progress, older)))
            ordered = self.daemon._claude_jsonl_tail_evidence(
                str(transcript), expected_session=UUID,
            )
            self.assertEqual(banner, ordered["historicalWallStatus"])

            multiline = copy.deepcopy(native)
            multiline["message"]["content"][0]["text"] += "\n/usage-credits to finish what you're working on."
            for label, rows in {
                "multiline-cleared": (multiline, user, progress),
                "automatic-without-new-user": (native, progress),
            }.items():
                with self.subTest(label=label):
                    transcript.write_text("".join(json.dumps(row) + "\n" for row in rows))
                    retained = self.daemon._claude_jsonl_tail_evidence(
                        str(transcript), expected_session=UUID,
                    )
                    self.assertEqual(banner, retained["historicalWallStatus"])
                    retained_state, _, _, _ = self._scan_unrecognized_history(
                        capture, retained, now=now,
                    )
                    self.assertFalse(retained_state.get("wallMissCaptures"))
                    if label == "automatic-without-new-user":
                        self.assertTrue(retained["structuredQuota"])
                        self.assertIsNotNone(retained["wallAt"])

        self.assertEqual([], hits)
        self.assertFalse(state.get("wallMissCaptures"))
        self.assertEqual(0, state["operationalCounters"].get("wall_panes_unrecognized", 0))
        self.assertNotIn("transcriptWall", state["claudePanes"]["%1220"])

    def test_actual_v21270_wall_is_current_through_bash_wrapper_scan(self):
        pane_line = (
            f"%1690\t{WRAPPER_PID}\tbash\t42\\tcustomer-a-2\twork\t/work\t@1\t$1\tbash\n"
        )
        walked = self.daemon._claude_tui_status_walk(self._capture().splitlines())
        self.assertTrue(walked.wall_is_current)

        with patch.object(
            self.daemon, "run_command", side_effect=[(0, pane_line, ""), (0, self._capture(), "")],
        ), patch.object(self.daemon, "refresh_forge_registry"):
            hits = self.daemon.scan_claude_panes(
                self.daemon.default_state(), 1000.0, self.log,
                inventory_source=self._inventory, config={"homes": [HOME]},
            )

        self.assertEqual(1, len(hits))
        self.assertEqual("%1690", hits[0]["pane"])
        self.assertEqual(CLAUDE_PID, hits[0]["agentPid"])
        self.assertEqual(UUID, hits[0]["sessionId"])
        self.assertEqual("fable", hits[0]["wallKind"])

    def test_actual_v21270_manual_footer_promotes_wall_and_preserves_manual_mode(self):
        """The installed manual badge is current chrome, not a grammar miss."""

        capture = self._manual_capture()
        pane_line = (
            f"%2204\t{WRAPPER_PID}\tbash\t42\tinstalled-claude-canary\twork\t/work\t@1\t$1\tbash\n"
        )
        inventory = self._inventory()
        inventory[CLAUDE_PID]["argv"] = [
            "/usr/bin/claude", "--model", "claude-opus-5",
            "--permission-mode", "bypassPermissions", "--resume", UUID,
        ]

        walked = self.daemon._claude_tui_status_walk(capture.splitlines())
        self.assertTrue(walked.wall_is_current)
        self.assertEqual("❯", walked.prompt.strip())
        self.assertEqual("manual", self.daemon._claude_footer_permission_mode(capture))
        with patch.object(
            self.daemon, "run_command",
            side_effect=[(0, pane_line, ""), (0, capture, "")],
        ), patch.object(self.daemon, "refresh_forge_registry"):
            hits = self.daemon.scan_claude_panes(
                self.daemon.default_state(), 1000.0, self.log,
                inventory_source=lambda: inventory, config={"homes": [HOME]},
            )

        self.assertEqual(1, len(hits))
        self.assertEqual("fable", hits[0]["wallKind"])
        # The native badge proves permission, not the current model. A
        # historical startup banner must never override a later /model choice.
        self.assertIsNone(self.daemon._claude_recovery_argv(
            (inventory[CLAUDE_PID]["argv"], HOME), UUID, capture, HOME, HOME,
        ))
        current = capture.replace(
            "  ⏸ manual mode on", "  Fable 5.1 | ctx: 1.0k/1000.0k (0%) | master\n  ⏸ manual mode on",
        )
        argv = self.daemon._claude_recovery_argv(
            (inventory[CLAUDE_PID]["argv"], HOME), UUID, current, HOME, HOME,
        )
        self.assertIsNotNone(argv)
        self.assertIn("claude-fable-5-1", argv)
        self.assertNotIn("claude-opus-5", argv)
        self.assertEqual("manual", argv[argv.index("--permission-mode") + 1])

    def test_actual_manual_footer_with_configured_statusline(self):
        capture = (Path(__file__).parent / "fixtures" /
                   "claude-v21270-fable-manual-statusline-wall.txt").read_text()
        frame = self.daemon._claude_tui_status_walk(capture.splitlines())
        self.assertTrue(frame.wall_is_current)
        self.assertEqual("claude-fable-5-1", self.daemon._claude_footer_model(capture))
        self.assertEqual("manual", self.daemon._claude_footer_permission_mode(capture))
        argv = self.daemon._claude_recovery_argv(
            (["/usr/bin/claude", "--model", "claude-fable-5-1", "--session-id", UUID,
              "--permission-mode", "manual", "Reply once without tools"], HOME),
            UUID, capture, HOME, HOME,
        )
        self.assertIsNotNone(argv)
        self.assertEqual("manual", argv[argv.index("--permission-mode") + 1])
        self.assertEqual(UUID, argv[argv.index("--resume") + 1])
        self.assertNotIn("Reply once without tools", argv)

    def test_actual_manual_draft_footer_keeps_editor_visible(self):
        capture = (Path(__file__).parent / "fixtures" /
                   "claude-v21270-manual-owned-draft.txt").read_text()
        frame = self.daemon._claude_tui_status_walk(capture.splitlines())
        self.assertIsNotNone(frame.prompt_index)
        self.assertIsNone(self.daemon.PANE_IDLE_PROMPT_RE.fullmatch(frame.prompt))
        self.assertEqual("manual", self.daemon._claude_footer_permission_mode(capture))
        self.assertEqual("claude-fable-5-1", self.daemon._claude_footer_model(capture))
        unknown = capture.replace("  ⏸ manual mode on", "  ⏸ manual mode waiting approval")
        self.assertIsNone(self.daemon._claude_footer_permission_mode(unknown))

    def test_resumed_history_does_not_latch_new_account_capacity(self):
        capture = (Path(__file__).parent / "fixtures" /
                   "claude-v21270-fable-manual-statusline-wall.txt").read_text()
        pane_line = f"%2208\t{WRAPPER_PID}\tbash\t42\twork\twork\t/work\t@1\t$1\tbash\n"
        evidence = dict(progress=False, wallAt=1000.0, wallKind="fable",
                        wallStatus="You've reached your Fable limit. Run /usage-credits to continue or switch models with /model.",
                        structuredQuota=False)
        for at, source_digest, proof, expected_hits in (
            (1000.0, "a" * 64, True, 0), (2500.0, "a" * 64, True, 1),
            # A synthetic turn predating this process is history regardless
            # of whether a replacement reservation survived the move.
            (1000.0, "b" * 64, True, 0), (1000.0, "a" * 64, False, 0),
            (1000.0, "b" * 64, False, 0), (1000.0, "", False, 0),
        ):
            state = self.daemon.default_state()
            state["claudeLaneBindings"] = {HOME: {"digest": "b" * 64}}
            state["claudePanes"]["%old"] = dict(
                accountDigest=source_digest, wallSessionId=UUID,
                wallAgentPid="999", wallAgentStartedAt=100.0,
                wallHome="/home/fixture/.claude-source",
                wallStatus=evidence["wallStatus"],
            )
            if proof:
                state["claudeReplacementReservations"] = {"owned": dict(
                    sessionId=UUID, replacementHome=HOME, replacementAgentPid=CLAUDE_PID,
                    replacementAgentStartedAt=1234.0, originalPaneId="%old",
                    originalAgentPid="999", originalAgentStartedAt=100.0,
                )}
            with self.subTest(at=at, source=source_digest, proof=proof), patch.object(
                self.daemon, "run_command", side_effect=[(0, pane_line, ""), (0, capture, "")],
            ), patch.object(self.daemon, "refresh_forge_registry"), patch.object(
                self.daemon, "_claude_transcript_evidence", return_value=dict(evidence, wallAt=at),
            ), patch.object(self.daemon, "_proc_start_epoch", return_value=2000.0), patch.object(
                self.daemon, "_locked_verified_claude_profile", return_value={"verified": True},
            ):
                hits = self.daemon.scan_claude_panes(
                    state, 3000.0, self.log, inventory_source=self._inventory,
                    config={"homes": [HOME]},
                )
                self.assertEqual(expected_hits, len(hits))
                if not expected_hits:
                    self.assertNotIn("transcriptWall", state["claudePanes"]["%2208"])

    def test_replay_turn_rule_excludes_operations_and_queued_rows(self):
        lines = [
            "  ⎿  You've hit your weekly limit · resets Sep 25, 12pm (Europe/Berlin)",
            "     /usage-credits to finish what you’re working on.",
            "❯ queued text", "────────────────────────", "❯\u00a0",
        ]
        self.assertEqual((), self.daemon._claude_submitted_prompt_indices(lines))
        lines = [
            lines[0], lines[1], "❯ later submitted turn",
            "● A real assistant reply.", "✻ Churned for 31s · done 8:54 PM", "❯ /compact",
            "────────────────────────", "❯\u00a0",
        ]
        self.assertEqual((2,), self.daemon._claude_submitted_prompt_indices(lines))

    def test_manual_history_never_proves_current_model(self):
        capture = self._manual_capture()
        for variant in (capture, capture + "\n  ● main\n", capture.replace(
            "▝▜██████▀  Fable 5.1 · Claude Max", "",
        )):
            self.assertIsNone(self.daemon._claude_footer_model(variant))
        current = capture.replace(
            "  ⏸ manual mode on", "  Opus 5 | ctx: 1.0k/1000.0k (0%) | master\n  ⏸ manual mode on",
        ) + "\n  ● main\n"
        self.assertEqual("claude-opus-5", self.daemon._claude_footer_model(current))
        args = self.daemon._claude_recovery_argv(
            (["/usr/bin/claude", "--model", "claude-fable-5-1", "--resume", UUID], HOME),
            UUID, current, HOME, HOME,
        )
        self.assertIsNotNone(args)
        self.assertNotIn("claude-fable-5-1", args)
        self.assertEqual("claude-opus-5", args[args.index("--model") + 1])
        self.assertEqual("manual", args[args.index("--permission-mode") + 1])

    def test_manual_footer_requires_the_exact_native_badge_and_empty_editor(self):
        capture = self._manual_capture()
        before_terminal_prompt, after_terminal_prompt = capture.rsplit("\n❯", 1)
        variants = {
            "unknown-badge": capture.replace(
                "manual mode on · ? for shortcuts · ← for agents",
                "manual mode waiting for approval · ? for shortcuts · ← for agents",
            ),
            "spinner": capture.replace(
                "✻ Cooked for 0s · done 11:36 PM",
                "✻ Thinking… (compacting)",
            ),
        }
        for label, variant in variants.items():
            with self.subTest(label=label):
                self.assertIsNone(self.daemon._claude_wall_match(variant))
        draft = before_terminal_prompt + "\n❯ keep this unsent draft" + after_terminal_prompt
        frame = self.daemon._claude_tui_status_walk(draft.splitlines())
        self.assertIsNone(self.daemon.PANE_IDLE_PROMPT_RE.fullmatch(frame.prompt))

    def test_quoted_historical_v21270_wall_and_nearby_prose_are_not_current(self):
        old = self._capture()
        banner = (
            "You've reached your Fable limit. Switch to another model, or manage usage credits at "
            "claude.ai/settings/usage?from=cc_cli_limit_message, to continue."
        )
        quoted_history = old.replace(
            "  ⎿  You've reached your Fable limit. Switch to another model, or manage usage credits at\n"
            "     claude.ai/settings/usage?from=cc_cli_limit_message, to continue.\n"
            "     /usage-credits to finish what you’re working on.\n",
            "● Earlier transcript quoted this completed wall:\n"
            "  " + banner + "\n"
            "  /usage-credits to finish what you’re working on.\n"
            "● The recovery already completed; this is ordinary assistant prose.\n",
        )
        self.assertIsNone(self.daemon._claude_wall_match(quoted_history))
        self.assertFalse(self.daemon._claude_tui_status_walk(quoted_history.splitlines()).wall_is_current)

        prose = old.replace(
            "  ⎿  You've reached your Fable limit. Switch to another model, or manage usage credits at\n"
            "     claude.ai/settings/usage?from=cc_cli_limit_message, to continue.\n",
            "● This prose mentions that we may switch to another model or manage usage credits, but it is not a wall.\n",
        )
        self.assertIsNone(self.daemon._claude_wall_match(prose))

    def test_only_the_evidenced_bash_wrapper_can_expose_its_unique_direct_child(self):
        inventory = self._inventory()
        foreign_foreground = (
            f"%1690\t{WRAPPER_PID}\tpython\t42\\tcustomer-a-2\twork\t/work\t@1\t$1\tpython\n"
        )
        with patch.object(self.daemon, "run_command", return_value=(0, foreign_foreground, "")) as command:
            hits = self.daemon.scan_claude_panes(
                self.daemon.default_state(), 1000.0, self.log,
                inventory_source=lambda: inventory, config={"homes": [HOME]},
            )
        self.assertEqual([], hits)
        self.assertEqual(1, command.call_count)  # list only: no pane capture

        inventory["2367999"] = dict(inventory[CLAUDE_PID], parent=WRAPPER_PID)
        self.assertIsNone(self.daemon._pane_claude_info(WRAPPER_PID, inventory))

    def test_ordinary_shell_with_background_claude_is_not_a_wrapper(self):
        inventory = self._inventory()
        inventory[WRAPPER_PID]["argv"] = ["bash", "-i"]
        pane_line = f"%1690\t{WRAPPER_PID}\tbash\t42\twork\twork\t/work\t@1\t$1\tbash\n"
        with patch.object(self.daemon, "run_command", side_effect=[(0, pane_line, ""), (0, self._capture(), "")]), patch.object(self.daemon, "refresh_forge_registry"):
            hits = self.daemon.scan_claude_panes(self.daemon.default_state(), 1000.0, self.log, inventory_source=lambda: inventory, config={"homes": [HOME]})
        self.assertEqual([], hits)

    def test_unresolved_foreground_claude_retains_visibility_uncertainty(self):
        """A listed Claude is not proved absent just because ownership is unknown."""

        pane_line = f"%1690\t{CLAUDE_PID}\tclaude\t42\twork\twork\t/work\t@1\t$1\tclaude\n"
        retained = [{"pane": "%1690", "home": HOME}]
        state = self.daemon.default_state()
        with patch.object(
            self.daemon, "run_command", return_value=(0, pane_line, ""),
        ) as command:
            self.assertEqual([], self.daemon.scan_claude_panes(
                state, 1000.0, self.log, inventory_source=lambda: {},
                config={"homes": [HOME]},
            ))

        self.assertEqual(["%1690"], state["claudePaneScan"]["panes"])
        self.assertEqual([], state["claudePaneScan"]["capturedPanes"])
        self.assertEqual(retained, self.daemon.claude_visibility_wall_hits(
            state, [], retained, 1000.0,
        ))
        self.assertEqual(1, command.call_count)  # ownership is unknown: no capture

    def _ordinary_bash_receipt_inventory(self):
        """An unwrapped `bash -c 'claude ...; exec bash'` final shell."""

        inventory = self._inventory()
        inventory[WRAPPER_PID]["argv"] = ["bash"]
        inventory[CLAUDE_PID].update({
            "terminal": {"pgrp": 42, "tpgid": 42, "tty": 34823},
            "pidDomain": "linux:fixture:pid:[4026531836]",
            "sessionRecordHome": HOME,
            "sessionRecord": {
                "pid": CLAUDE_PID,
                "sessionId": UUID,
                "procStart": 1234.0,
                "pidDomain": "linux:fixture:pid:[4026531836]",
                "tmux": "work:@1.%1690",
                "kind": "interactive",
            },
        })
        return inventory

    def _scan_ordinary_bash_receipt(self, inventory):
        pane_line = f"%1690\t{WRAPPER_PID}\tbash\t42\twork\twork\t/work\t@1\t$1\tbash\n"
        commands = []

        def command(arguments, **_kwargs):
            commands.append(list(arguments))
            if arguments[0:2] == ["tmux", "list-panes"]:
                return 0, pane_line, ""
            if arguments[0:2] == ["tmux", "capture-pane"]:
                return 0, self._capture(), ""
            raise AssertionError(arguments)

        state = self.daemon.default_state()
        with patch.object(self.daemon, "run_command", side_effect=command), \
                patch.object(self.daemon, "refresh_forge_registry"):
            hits = self.daemon.scan_claude_panes(
                state, 1000.0, self.log, inventory_source=lambda: inventory,
                config={"homes": [HOME]},
            )
        return state, hits, commands

    def test_ordinary_bash_foreground_direct_receipt_is_discovered_before_capture(self):
        state, hits, commands = self._scan_ordinary_bash_receipt(
            self._ordinary_bash_receipt_inventory()
        )

        self.assertEqual(1, len(hits))
        self.assertEqual("%1690", hits[0]["pane"])
        self.assertEqual(CLAUDE_PID, hits[0]["agentPid"])
        self.assertEqual(UUID, hits[0]["sessionId"])
        self.assertEqual("session-record", hits[0]["sessionIdSource"])
        self.assertEqual(HOME, hits[0]["home"])
        self.assertTrue(any(command[1] == "capture-pane" for command in commands))

    def test_renamed_session_keeps_exact_foreground_receipt(self):
        inventory = self._ordinary_bash_receipt_inventory()
        inventory[CLAUDE_PID]["sessionRecord"]["tmux"] = "old-name:@1.%1690"
        _, hits, _ = self._scan_ordinary_bash_receipt(inventory)
        self.assertEqual(1, len(hits))
        self.assertEqual(UUID, hits[0]["sessionId"])

    def test_ordinary_bash_receipt_requires_foreground_unique_fresh_exact_evidence(self):
        variants = {
            "background-pgrp": lambda inventory: inventory[CLAUDE_PID]["terminal"].update(
                pgrp=41, tpgid=42),
            "missing-pgrp": lambda inventory: inventory[CLAUDE_PID]["terminal"].pop("pgrp"),
            "missing-tty": lambda inventory: inventory[CLAUDE_PID]["terminal"].pop("tty"),
            "malformed-receipt": lambda inventory: inventory[CLAUDE_PID]["sessionRecord"].update(
                kind="batch"),
            "wrong-receipt-pid": lambda inventory: inventory[CLAUDE_PID]["sessionRecord"].update(
                pid="2367998"),
            "stale-birth": lambda inventory: inventory[CLAUDE_PID]["sessionRecord"].update(
                procStart=1233.0),
            "wrong-pid-domain": lambda inventory: inventory[CLAUDE_PID]["sessionRecord"].update(
                pidDomain="linux:fixture:pid:[4026539999]"),
            "wrong-tmux-location": lambda inventory: inventory[CLAUDE_PID]["sessionRecord"].update(
                tmux="work:@9.%1690"),
            "unconfigured-home": lambda inventory: inventory[CLAUDE_PID].update(
                environment=["CLAUDE_CONFIG_DIR=/home/fixture/.claude-other"],
                sessionRecordHome="/home/fixture/.claude-other"),
            "ambiguous-claude-children": lambda inventory: inventory.update({
                "2367999": dict(inventory[CLAUDE_PID], sessionRecord=dict(
                    inventory[CLAUDE_PID]["sessionRecord"], pid="2367999"),
                    parent=WRAPPER_PID),
            }),
        }
        for label, mutate in variants.items():
            with self.subTest(label=label):
                inventory = self._ordinary_bash_receipt_inventory()
                mutate(inventory)
                state, hits, commands = self._scan_ordinary_bash_receipt(inventory)
                self.assertEqual([], hits)
                self.assertNotIn("%1690", state.get("claudePanes", {}))
                self.assertFalse(any(command[1] == "capture-pane" for command in commands))

    def test_linux_inventory_collects_procfs_foreground_terminal_evidence(self):
        """The scanner's foreground check derives from the isolated proc fixture."""

        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp) / "proc"
            process = proc / CLAUDE_PID
            process.mkdir(parents=True)
            (proc / "uptime").write_text("1000.00 0.00\n")
            (process / "cmdline").write_bytes(b"claude\0")
            (process / "environ").write_bytes(b"PATH=/usr/bin\0")
            uid = self.daemon.os.geteuid()
            (process / "status").write_text(
                "PPid:\t%s\nUid:\t%d\t%d\t%d\t%d\n" % (
                    WRAPPER_PID, uid, uid, uid, uid,
                )
            )
            stat = ["S", WRAPPER_PID, "42", "99", "34823", "42"] + ["0"] * 13 + ["123"]
            (process / "stat").write_text(
                "%s (claude) %s\n" % (CLAUDE_PID, " ".join(stat))
            )

            with patch.object(self.daemon.Path, "home", return_value=Path(tmp) / "home"):
                inventory = self.daemon._linux_claude_inventory(
                    proc, Path(tmp) / "bin", 999999, uid,
                )

        self.assertEqual(
            {"pgrp": 42, "tty": 34823, "tpgid": 42},
            inventory[CLAUDE_PID]["terminal"],
        )
        self.assertTrue(inventory[CLAUDE_PID]["raw"])

    def test_linux_inventory_reads_terminal_evidence_only_for_claude(self):
        """The broad proc census does not re-read stat for unrelated processes."""

        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp) / "proc"
            proc.mkdir()
            (proc / "uptime").write_text("1000.00 0.00\n")
            uid = self.daemon.os.geteuid()
            for pid, argv in (("101", b"bash\0"), (CLAUDE_PID, b"claude\0")):
                process = proc / pid
                process.mkdir()
                (process / "cmdline").write_bytes(argv)
                (process / "environ").write_bytes(b"PATH=/usr/bin\0")
                (process / "status").write_text(
                    "PPid:\t1\nUid:\t%d\t%d\t%d\t%d\n" % (uid, uid, uid, uid)
                )
                stat = ["S", "1", "42", "99", "34823", "42"] + ["0"] * 13 + ["123"]
                (process / "stat").write_text(
                    "%s (fixture) %s\n" % (pid, " ".join(stat))
                )

            terminal_reads = []
            with patch.object(
                self.daemon, "_linux_process_terminal",
                side_effect=lambda process: terminal_reads.append(process.name) or {
                    "pgrp": 42, "tty": 34823, "tpgid": 42,
                },
            ):
                self.daemon._linux_claude_inventory(
                    proc, Path(tmp) / "bin", 999999, uid,
                )

        self.assertEqual([CLAUDE_PID], terminal_reads)

    def test_linux_inventory_uses_fd_home_before_default_session_receipt(self):
        """A stale default-home receipt cannot poison a FD-proven nondefault Claude."""

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proc = root / "proc"
            process = proc / CLAUDE_PID
            fd_home = root / "claude-fd"
            default_home = root / "default" / ".claude"
            process.mkdir(parents=True)
            (proc / "uptime").write_text("1000.00 0.00\n")
            (process / "cmdline").write_bytes(
                ("claude\0--resume\0" + UUID + "\0").encode()
            )
            (process / "environ").write_bytes(b"PATH=/usr/bin\0")
            uid = self.daemon.os.geteuid()
            (process / "status").write_text(
                "PPid:\t1\nUid:\t%d\t%d\t%d\t%d\n" % (uid, uid, uid, uid)
            )
            stat = ["S", "1", "42", "99", "34823", "42"] + ["0"] * 13 + ["123"]
            (process / "stat").write_text(
                "%s (claude) %s\n" % (CLAUDE_PID, " ".join(stat))
            )
            (process / "fd").mkdir()
            (process / "fd" / "3").symlink_to(fd_home / ".credentials.json")
            (process / "ns").mkdir()
            (process / "ns" / "pid").symlink_to("pid:[4026531836]")
            receipt = {
                "pid": CLAUDE_PID, "sessionId": UUID, "procStart": 123,
                "pidDomain": "linux:fixture:pid:[4026531836]",
                "tmux": "work:@1.%1690", "kind": "interactive",
            }
            with patch.object(self.daemon.Path, "home", return_value=default_home.parent), \
                    patch.object(self.daemon, "_linux_process_pid_domain",
                                 return_value=receipt["pidDomain"]), \
                    patch.object(self.daemon, "_linux_claude_session_record",
                                 return_value=receipt) as read_receipt:
                inventory = self.daemon._linux_claude_inventory(
                    proc, root / "bin", 999999, uid,
                )

        self.assertEqual(
            [(str(fd_home.resolve()), CLAUDE_PID)],
            [call.args for call in read_receipt.call_args_list],
        )
        self.assertEqual(str(fd_home.resolve()), inventory[CLAUDE_PID]["sessionRecordHome"])
        source, session_id = self.daemon.claude_live_uuid({
            "pane": "%1690", "session": "work", "windowId": "@1",
            "claudePid": CLAUDE_PID, "pids": [CLAUDE_PID],
            "home": str(fd_home),
        }, self.log, inventory_source=lambda: inventory)
        self.assertEqual("argv", source)
        self.assertEqual(UUID, session_id)

    def test_linux_inventory_omits_receipt_when_pid_namespace_is_unreadable(self):
        """An unverifiable receipt cannot become a hard mismatch sentinel."""

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proc = root / "proc"
            process = proc / CLAUDE_PID
            default_home = root / "default" / ".claude"
            process.mkdir(parents=True)
            (proc / "uptime").write_text("1000.00 0.00\n")
            (process / "cmdline").write_bytes(
                ("claude\0--resume\0" + UUID + "\0").encode()
            )
            (process / "environ").write_bytes(b"PATH=/usr/bin\0")
            uid = self.daemon.os.geteuid()
            (process / "status").write_text(
                "PPid:\t1\nUid:\t%d\t%d\t%d\t%d\n" % (uid, uid, uid, uid)
            )
            stat = ["S", "1", "42", "99", "34823", "42"] + ["0"] * 13 + ["123"]
            (process / "stat").write_text(
                "%s (claude) %s\n" % (CLAUDE_PID, " ".join(stat))
            )
            (process / "fd").mkdir()
            receipt = {
                "pid": CLAUDE_PID, "sessionId": UUID, "procStart": 123,
                "pidDomain": "linux:fixture:pid:[4026531836]",
                "tmux": "work:@1.%1690", "kind": "interactive",
            }
            with patch.object(self.daemon.Path, "home", return_value=default_home.parent), \
                    patch.object(self.daemon, "_linux_process_pid_domain", return_value=""), \
                    patch.object(self.daemon, "_linux_claude_session_record",
                                 return_value=receipt):
                inventory = self.daemon._linux_claude_inventory(
                    proc, root / "bin", 999999, uid,
                )

        self.assertNotIn("sessionRecord", inventory[CLAUDE_PID])
        source, session_id = self.daemon.claude_live_uuid({
            "pane": "%1690", "session": "work", "windowId": "@1",
            "claudePid": CLAUDE_PID, "pids": [CLAUDE_PID],
            "home": str(default_home),
        }, self.log, inventory_source=lambda: inventory)
        self.assertEqual("argv", source)
        self.assertEqual(UUID, session_id)

    def test_forge_interactive_shell_phase_remains_discoverable(self):
        inventory = self._inventory()
        inventory[WRAPPER_PID]["argv"] = ["bash", "--rcfile", str(Path.home() / ".config/forge/bashrc"), "-i"]
        pane_line = f"%1690\t{WRAPPER_PID}\tbash\t42\twork\twork\t/work\t@1\t$1\tbash\n"
        with patch.object(self.daemon, "run_command", side_effect=[(0, pane_line, ""), (0, self._capture(), "")]), patch.object(self.daemon, "refresh_forge_registry"):
            hits = self.daemon.scan_claude_panes(self.daemon.default_state(), 1000.0, self.log, inventory_source=lambda: inventory, config={"homes": [HOME]})
        self.assertEqual(1, len(hits))

    def test_detached_recovery_session_has_readable_dimensions(self):
        argv = self.daemon.tmux_argv_new_session("recovery", "work", "claude")
        self.assertEqual("140", argv[argv.index("-x") + 1])
        self.assertEqual("45", argv[argv.index("-y") + 1])

    def test_configured_wrapper_path_is_the_discovery_authority(self):
        inventory = self._inventory()
        inventory[WRAPPER_PID]["argv"] = ["bash", "/custom/bin/agent-shell", "work"]
        pane_line = f"%1690\t{WRAPPER_PID}\tbash\t42\twork\twork\t/work\t@1\t$1\tbash\n"
        with patch.object(self.daemon, "run_command", side_effect=[(0, pane_line, ""), (0, self._capture(), "")]), patch.object(self.daemon, "refresh_forge_registry"):
            hits = self.daemon.scan_claude_panes(self.daemon.default_state(), 1000.0, self.log, inventory_source=lambda: inventory, config={"homes": [HOME], "watcher": {"wrapperProgram": "/custom/bin/agent-shell"}})
        self.assertEqual(1, len(hits))
