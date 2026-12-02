#!/usr/bin/env python3
"""Fold 55: complete Claude wall grammar and post-reset nudges."""

import hashlib
import inspect
import json
import textwrap
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from tests.test_subswitchd_unit import SubswitchdTestCase


FIXTURES = Path(__file__).resolve().parent / "fixtures" / "live-walls"
EXPECTED = json.loads(
    (FIXTURES / "fold55-expected.json").read_text(encoding="utf-8")
)
NOW = datetime(2026, 9, 4, 6, 23, tzinfo=timezone.utc).timestamp()
RESET = datetime(2026, 9, 4, 5, 20, tzinfo=timezone.utc).timestamp()
WALL = (
    "  ⎿ \u00a0You've hit your session limit · resets 7:20am "
    "(Europe/Berlin)\n"
    "     /usage-credits to finish what you’re working on.\n"
)
ARTIFACT_URL = (
    "https://claude.ai/code/artifact/123e4567-864a-45ec-8e62-bf4e1b71c733"
)
CUSTOMER_FAILED_COMPACT_CAPTURE = (
    Path(__file__).resolve().parent / "fixtures" / "customer-a-failed-compact-0921.txt"
).read_text(encoding="utf-8")
# Claude Code 2.1.260 server bundle constant-pool offsets 91956440-91959188;
# this is the Linux equivalent of the 2.1.258 source switch at 178924000-178929000.
ARTIFACT_NOTICE_RENDERINGS = (
    f"Artifact comment monitor for {ARTIFACT_URL} didn't resume: automatic "
    "replies are turned off in this session.",
    f"Artifact comment monitor for {ARTIFACT_URL} is still off — watching this "
    "Artifact was stopped earlier in this session. Ask Claude to watch it again; "
    "automatic replies resume with the next publish after that.",
    f"Artifact comment monitor for {ARTIFACT_URL} didn't resume: this session was "
    "in the background too long. Publish the Artifact again to turn automatic "
    "replies back on.",
    f"Artifact comment monitor for {ARTIFACT_URL} didn't resume: comments aren't "
    "available in this session. Publish the Artifact again to turn automatic "
    "replies back on.",
    f"Artifact comment monitor for {ARTIFACT_URL} didn't resume: only a publisher's "
    "earlier decision carries across a resume or a handoff, and this account can't "
    "publish to that Artifact, so it cannot reply to its comments automatically "
    "from here.",
    f"Artifact comment monitor for {ARTIFACT_URL} didn't resume its automatic "
    "replies: this session couldn't confirm that no other session of this "
    "conversation is already replying for it. If no other session is running, "
    "publish the Artifact again here to turn them back on.",
    f"Artifact comment monitor for {ARTIFACT_URL} didn't resume its automatic "
    "replies here: this conversation is also open in another session on this "
    "machine, which may already be replying to this artifact's comments. Close "
    "that session and resume again here to move the replies, or keep using it there.",
    f"Artifact comment monitor for {ARTIFACT_URL} didn't resume its automatic "
    "replies here: this conversation is also open in another session on this "
    "machine, which may already be replying to this Artifact's comments. Close "
    "that session and resume again here to move the replies, or keep using it there.",
    f"Artifact comment monitor for {ARTIFACT_URL} didn't resume its automatic "
    "replies here: they were last turned on from a background agent of this "
    "conversation, which keeps them while it runs. If that agent has ended, "
    "publish the artifact again here to turn them back on.",
    f"Artifact comment monitor for {ARTIFACT_URL} didn't resume its automatic "
    "replies here: they were last turned on from a background agent of this "
    "conversation, which keeps them while it runs (see `claude agents`). If that "
    "agent has ended, publish the Artifact again here to turn them back on.",
    f"Artifact comment monitor for {ARTIFACT_URL} didn't resume: this artifact is "
    "in another of your organizations. Sign in to that organization, then publish "
    "it again here to turn automatic replies back on.",
    f"Artifact comment monitor for {ARTIFACT_URL} didn't resume: this Artifact is "
    "in another of your organizations. Run /login and sign in to that organization, "
    "then publish it again here to turn automatic replies back on.",
    f"Artifact comment monitor for {ARTIFACT_URL} didn't resume: this session can "
    "watch at most 10 Artifacts at once. Ask Claude to stop watching one, then "
    "publish the Artifact again to turn automatic replies back on.",
    f"Artifact comment monitor for {ARTIFACT_URL} didn't resume: it couldn't restart "
    "in this session. Publish the Artifact again to turn automatic replies back on.",
)
AUTOMATIC_REPLY_UNKNOWN_RENDERINGS = (
    f"● Automatic replies for {ARTIFACT_URL} are still off — they were stopped "
    "last time. Ask Claude to watch it again; replies come back with the next "
    "publish after that.",
    f"● Automatic replies for {ARTIFACT_URL} were not resumed: this conversation's "
    "saved watch state was incomplete. Ask Claude to watch it again; replies come "
    "back with the next publish after that.",
    f"● Automatic replies for {ARTIFACT_URL} are still starting up; /tasks will "
    "show whether they came back.",
    f"● Automatic replies were not resumed for {ARTIFACT_URL} and another Artifact.",
)


class CustomerNativeChromeRegressionTests(SubswitchdTestCase):
    def test_failed_compact_accepts_only_bound_auto_update_chrome(self):
        """The native updater row is chrome, not an arbitrary ignored row."""
        match = self.daemon._claude_failed_compact_match(
            CUSTOMER_FAILED_COMPACT_CAPTURE
        )
        self.assertIsNotNone(match)
        self.assertEqual(
            "You've hit your weekly limit · resets Sep 23, 3pm (Europe/Berlin)",
            match.banner,
        )
        self.assertIsNotNone(
            self.daemon._claude_wall_match(CUSTOMER_FAILED_COMPACT_CAPTURE)
        )

        chrome = CUSTOMER_FAILED_COMPACT_CAPTURE.split("❯ /compact", 1)[1]
        normal = (
            "  ⎿  You've hit your weekly limit · resets Sep 23, 3pm "
            "(Europe/Berlin)\n"
            "     /usage-credits to finish what you’re working on.\n"
            + chrome.split("\n", 2)[2]
        )
        self.assertIsNotNone(self.daemon._claude_wall_match(normal))

        for name, capture in {
            "unknown-prose": CUSTOMER_FAILED_COMPACT_CAPTURE.replace(
                "✘ Auto-update failed · Try claude doctor or npm i -g @anthropic-a…",
                "✘ Auto-update failed · arbitrary quoted prose",
            ),
            "quoted-operation": CUSTOMER_FAILED_COMPACT_CAPTURE.replace(
                "❯ /compact", "  ❯ /compact", 1
            ),
            "later-progress": CUSTOMER_FAILED_COMPACT_CAPTURE.replace(
                "                                         ✘ Auto-update failed",
                "● The original request completed.\n"
                "                                         ✘ Auto-update failed",
            ),
        }.items():
            with self.subTest(case=name):
                self.assertIsNone(self.daemon._claude_failed_compact_match(capture))
                self.assertIsNone(self.daemon._claude_wall_match(capture))

    def test_owned_compact_draft_keeps_only_exact_native_updater_chrome(self):
        """Enter may retain the wall only for daemon-owned exact `/compact`."""

        sent = CUSTOMER_FAILED_COMPACT_CAPTURE.replace('❯\u00a0', '❯ /compact', 1)
        self.assertIsNotNone(self.daemon._claude_failed_compact_match(
            sent, owned_draft='/compact',
        ))
        before_editor, after_editor = sent.rsplit('❯ /compact', 1)
        changed_editor = before_editor + '❯ /compact --changed' + after_editor
        self.assertEqual(sent, changed_editor.replace('❯ /compact --changed', '❯ /compact'))
        self.assertIsNotNone(self.daemon._claude_failed_compact_match(
            changed_editor, owned_draft='/compact --changed',
        ))
        for name, capture in {
            'changed-text': changed_editor,
            'quoted-updater': sent.replace(
                '✘ Auto-update failed', 'quoted updater: ✘ Auto-update failed', 1,
            ),
            'unknown-updater': sent.replace(
                '✘ Auto-update failed · Try claude doctor or npm i -g @anthropic-a…',
                '✘ Auto-update failed · unknown updater output', 1,
            ),
            'later-progress': sent.replace(
                '                                         ✘ Auto-update failed',
                '● Original owned request completed.\n'
                '                                         ✘ Auto-update failed', 1,
            ),
        }.items():
            with self.subTest(case=name):
                self.assertIsNone(self.daemon._claude_failed_compact_match(
                    capture, owned_draft='/compact',
                ))


class Fold55FixtureGrammarTests(SubswitchdTestCase):
    def test_live_capture_sha256s_are_immutable(self):
        for name, expected in EXPECTED.items():
            with self.subTest(fixture=name):
                capture = (FIXTURES / name).read_bytes()
                self.assertEqual(
                    expected["sha256"], hashlib.sha256(capture).hexdigest()
                )

    def test_live_capture_verdicts(self):
        for name, expected in EXPECTED.items():
            with self.subTest(fixture=name):
                capture = (FIXTURES / name).read_text(encoding="utf-8")
                lines = capture.splitlines()[-self.daemon.CLAUDE_WALL_CAPTURE_LINES:]
                walked = self.daemon._claude_tui_status_walk(lines)
                wall = self.daemon._claude_wall_match(capture)
                fingerprint = self.daemon.claude_limit_fingerprint(
                    capture, 400, NOW
                )

                self.assertEqual(expected["currentWall"], wall is not None)
                self.assertEqual(
                    expected.get("recognitionReason", "current"),
                    walked.wall_recognition_reason,
                )
                self.assertEqual(expected["busy"], walked.spinner_index is not None)
                self.assertEqual(
                    expected["backgroundPending"], walked.background_pending,
                )
                self.assertIsNotNone(walked.prompt_index)
                self.assertEqual(
                    expected["draft"],
                    self.daemon.PANE_IDLE_PROMPT_RE.fullmatch(walked.prompt) is None,
                )
                self.assertEqual(
                    expected["idle"],
                    bool(
                        walked.prompt_index is not None
                        and self.daemon.PANE_IDLE_PROMPT_RE.fullmatch(walked.prompt)
                        and walked.spinner_index is None
                        and not walked.background_pending
                    ),
                )
                self.assertEqual(expected["fingerprint"], fingerprint is not None)
                reset_at = self.daemon._claude_post_reset_at(wall, NOW)
                self.assertEqual(expected.get("resetAt", RESET), reset_at)
                self.assertEqual(
                    expected["resetPassed"],
                    reset_at is not None and reset_at <= NOW,
                )

        shell = self.daemon._claude_wall_match(
            (FIXTURES / "fold55-shell-152002-565.txt").read_text(encoding="utf-8")
        )
        self.assertIn("7:20am", shell.banner)
        self.assertEqual(45, shell.banner_index)

    def test_shared_walker_labels_history_without_promoting_it(self):
        capture = (
            WALL
            + "❯ explain the result\n"
            + "● The release is ready and every guarded check passed.\n"
            + "  No retry or manual intervention was needed.\n"
            + "❯\n"
        )
        walked = self.daemon._claude_tui_status_walk(capture.splitlines())

        self.assertIsNotNone(walked.wall_match)
        self.assertFalse(walked.wall_is_current)
        self.assertEqual(
            "history:assistant-reply", walked.wall_recognition_reason
        )
        self.assertIsNone(self.daemon._claude_wall_match(capture))

    def test_closed_positive_history_reasons_are_recorded(self):
        captures = {
            "history:user-turn-output": (
                WALL + "❯ submitted later turn\nplain transcript output\n❯\n"
            ),
            "history:tool-output": WALL + "  Ran 1 shell command\n❯\n",
        }
        for reason, capture in captures.items():
            with self.subTest(reason=reason):
                walked = self.daemon._claude_tui_status_walk(
                    capture.splitlines()
                )
                self.assertFalse(walked.wall_is_current)
                self.assertEqual(reason, walked.wall_recognition_reason)

    def test_notice_family_is_chrome_but_assistant_bullets_are_turns(self):
        notices = (
            "● Goal check-in: background work no longer running",
            "● Goal check-in: background work still running",
            '● Background command "gate" completed (exit code 0)',
            '● Background command "gate" failed (exit code 2)',
            '● Background command "gate" stopped',
            '● Background command "gate" stream ended',
            '● Monitor "gate" stream ended',
            '● Monitor "gate" stopped',
            '● Monitor "gate" ended without producing output',
            '● Monitor "gate" ended without producing output (exit 0)',
            '● Monitor "gate" script failed',
            '● Monitor "gate" script failed (exit 2)',
            (
                "● Artifact comment monitor for\n"
                "  https://claude.ai/code/artifact/123e4567-864a-45ec-8e62-bf4e1b71c733 "
                "didn't\n  resume: it couldn't restart in this session. Publish the "
                "Artifact again to turn\n  automatic replies back on."
            ),
        )
        for notice in notices:
            with self.subTest(notice=notice.splitlines()[0]):
                capture = WALL + "\n✻ Worked for 1s · done 7:19 AM\n" + notice + "\n❯\n"
                self.assertIsNotNone(self.daemon._claude_wall_match(capture))

        for bullet in (
            "● Assistant completed the background command",
            "● Artifact comment monitor for a made-up place",
            "● This is an assistant response",
        ):
            with self.subTest(bullet=bullet):
                capture = WALL + "\n" + bullet + "\n❯\n"
                self.assertIsNone(self.daemon._claude_wall_match(capture))

    def test_all_fourteen_bundle_artifact_monitor_renderings_are_closed_notices(self):
        for notice in ARTIFACT_NOTICE_RENDERINGS:
            with self.subTest(notice=notice):
                wrapped = "\n  ".join(textwrap.wrap(notice, width=68))
                capture = WALL + "● " + wrapped + "\n❯\n"
                walked = self.daemon._claude_tui_status_walk(
                    capture.splitlines()
                )
                self.assertTrue(walked.wall_is_current)
                self.assertEqual("current", walked.wall_recognition_reason)

    def test_unknown_bullets_default_to_unrecognized(self):
        for unknown in (
            *AUTOMATIC_REPLY_UNKNOWN_RENDERINGS,
            '● Monitor "gate" novel state',
            '✔ Future product status',
            '● Future product status unknown',
            '● Foo bar',
        ):
            with self.subTest(unknown=unknown):
                capture = WALL + unknown + "\n❯\n"
                walked = self.daemon._claude_tui_status_walk(capture.splitlines())
                self.assertIsNotNone(walked.wall_match)
                self.assertFalse(walked.wall_is_current)
                self.assertIsNone(walked.wall_recognition_reason)

        capture = WALL + "❯ inspect this\n● Foo bar\n❯\n"
        walked = self.daemon._claude_tui_status_walk(capture.splitlines())
        self.assertFalse(walked.wall_is_current)
        self.assertIsNone(walked.wall_recognition_reason)

    def test_unbounded_system_notice_and_update_suffixes_are_transcript_turns(self):
        """Only product-owned, complete notice forms may leave a wall current."""

        for transcript in (
            "● Goal check-in: background work no longer running "
            "assistant reply: deployment is complete.",
            '● Monitor "gate" ended assistant reply: deployment is complete.',
            "✔ Update installed package foo",
        ):
            with self.subTest(transcript=transcript):
                capture = WALL + transcript + "\n❯\n"
                self.assertIsNone(self.daemon._claude_wall_match(capture))

    def test_running_frames_updates_and_footer_chrome_are_bounded(self):
        for running in (
            "● Running 1 shell command…",
            "● Running 12 shell commands…",
            "✻ Running scheduled task (Sep 4 7:19am)",
        ):
            with self.subTest(running=running):
                walked = self.daemon._claude_tui_status_walk([running])
                self.assertIsNotNone(walked.spinner_index)

        for update in (
            "✔ Update installed",
            "✔ Update installed · Restart to apply",
            "✔ Update installed · Restart to update",
            "✓ Update installed via npm · Restart to apply",
        ):
            capture = WALL + update + "\n❯\n  /rc\n  ⧉ workspace\n"
            with self.subTest(update=update):
                self.assertIsNotNone(self.daemon._claude_wall_match(capture))

        capture = WALL + "❯\n  /not-rc\n  ⧉ workspace\n"
        self.assertIsNone(self.daemon._claude_wall_match(capture))

    def test_completed_scheduled_work_supersedes_an_older_running_frame(self):
        capture = (
            WALL
            + "✻ Running scheduled task (Sep 4 7:19am)\n"
            + "✻ Worked for 1s · done 7:20am\n"
            + "❯\n"
        )

        walked = self.daemon._claude_tui_status_walk(capture.splitlines())

        self.assertIsNone(walked.spinner_index)
        self.assertTrue(walked.wall_is_current)
        self.assertIsNotNone(self.daemon._claude_wall_match(capture))

    def test_wrapped_banner_joins_at_most_two_deeper_continuations(self):
        wrapped = (
            "  ⎿ \u00a0You've hit your session limit · resets\n"
            "     7:20am\n"
            "     (Europe/Berlin)\n"
            "     /usage-credits to finish what you’re working on.\n"
            "❯\n"
        )
        match = self.daemon._claude_wall_match(wrapped)
        self.assertIsNotNone(match)
        self.assertEqual(
            "You've hit your session limit · resets 7:20am (Europe/Berlin)",
            match.banner,
        )

        too_many = wrapped.replace(
            "7:20am\n", "7:\n     20\n     am\n", 1
        )
        self.assertIsNone(self.daemon._claude_wall_match(too_many))

    def test_clock_only_session_reset_uses_adjacent_zoned_occurrence(self):
        match = self.daemon.ClaudeWallMatch(
            "You've hit your session limit · resets 7:20am (Europe/Berlin)",
            "/usage-credits to finish what you're working on.",
            "session",
            0,
        )
        before = datetime(2026, 9, 4, 5, 19, tzinfo=timezone.utc).timestamp()
        after = datetime(2026, 9, 4, 5, 21, tzinfo=timezone.utc).timestamp()
        self.assertGreater(self.daemon._claude_post_reset_at(match, before), before)
        self.assertLess(self.daemon._claude_post_reset_at(match, after), after)

        fallback = self.daemon.ClaudeWallMatch(
            "You've hit your session limit · resets 2:30am (Europe/Berlin)",
            match.helper,
            "session",
            0,
        )
        between_folds = datetime(
            2026, 10, 25, 0, 40, tzinfo=timezone.utc
        ).timestamp()
        after_folds = datetime(
            2026, 10, 25, 2, 0, tzinfo=timezone.utc
        ).timestamp()
        self.assertEqual(
            datetime(2026, 10, 25, 1, 30, tzinfo=timezone.utc).timestamp(),
            self.daemon._claude_post_reset_at(fallback, between_folds),
        )
        self.assertLess(
            self.daemon._claude_post_reset_at(fallback, after_folds), after_folds
        )

    def test_clock_only_usage_and_fable_resets_are_parsed_after_the_clock(self):
        before = datetime(2026, 9, 4, 5, 19, tzinfo=timezone.utc).timestamp()
        after = before + 2 * 60
        for kind, label in (
            ("usage", "usage"),
            ("fable", "Fable 5"),
        ):
            match = self.daemon.ClaudeWallMatch(
                f"You've hit your {label} limit · resets 7:20am (Europe/Berlin)",
                "/usage-credits to finish what you're working on.",
                kind,
                0,
            )
            with self.subTest(kind=kind):
                self.assertGreater(
                    self.daemon._claude_post_reset_at(match, before), before
                )
                for days in (0, 1, 8):
                    measured = after + timedelta(days=days).total_seconds()
                    reset_at = self.daemon._claude_post_reset_at(match, measured)
                    self.assertIsNotNone(reset_at)
                    self.assertLess(reset_at, measured)


class Fold55ScanAndEvidenceTests(SubswitchdTestCase):
    HOME = "/home/fixture/.claude-2"
    PANE = "%55"

    def _scan(self, capture, state=None, now=NOW, pane=None, inventory=None):
        state = state or self.daemon.default_state()
        pane = pane or self.PANE
        listing = (
            f"{pane}\t77\tclaude\t400\tknown-session\tlive\t/work\t@1\t"
            "forge-shell known-session\n"
        )
        commands = []

        def command(arguments, **_kwargs):
            commands.append(list(arguments))
            if arguments[0:2] == ["tmux", "list-panes"]:
                return 0, listing, ""
            if arguments[0:2] == ["tmux", "capture-pane"]:
                return 0, capture, ""
            return 0, "", ""

        info = {
            "home": self.HOME,
            "pids": ["77"],
            "claudePid": "77",
            "directChildPids": [],
        }
        candidates = []
        with patch.object(self.daemon, "run_command", side_effect=command), \
                patch.object(self.daemon, "_pane_claude_info", return_value=info), \
                patch.object(self.daemon, "claude_live_uuid", return_value=("", None)):
            hits = self.daemon.scan_claude_panes(
                state,
                now,
                self.log,
                inventory_source=(lambda: inventory or {}),
                config={"homes": [self.HOME]},
                pane_inventory=candidates,
            )
        return state, hits, candidates, commands

    def _hard_limit_observed(self, hits):
        snapshot = self.daemon.ProviderSnapshot(
            "claude", "1", (self.daemon.AccountSnapshot("1"),),
        )
        applied = self.daemon.apply_claude_wall_hits(
            snapshot, hits, {"homes": [self.HOME]}, self.daemon.default_state(),
        )
        return applied.hard_limit_observed

    def test_notice_and_update_shapes_only_raise_hard_limit_for_current_future_wall(self):
        shapes = tuple("● " + notice for notice in ARTIFACT_NOTICE_RENDERINGS) + (
            "✔ Update installed",
            "✔ Update installed · Restart to apply",
            "✔ Update installed · Restart to update",
            "✓ Update installed via npm · Restart to apply",
        )
        future_now = RESET - 60
        assistant_turn = (
            "❯ explain the result\n"
            "● The result is complete and includes supporting detail.\n"
            "  This continuation proves a completed conversation turn.\n"
            "❯\n"
        )
        for index, shape in enumerate(shapes):
            for state_name in ("future", "expired", "history"):
                with self.subTest(shape=shape, state=state_name):
                    now = future_now if state_name != "expired" else NOW
                    capture = WALL + shape + "\n❯\n"
                    if state_name == "history":
                        capture = WALL + shape + "\n" + assistant_turn
                    _, hits, candidates, _ = self._scan(
                        capture,
                        now=now,
                        pane="%%matrix-%d-%s" % (index, state_name),
                    )
                    self.assertEqual(
                        state_name == "future", self._hard_limit_observed(hits)
                    )
                    if state_name == "expired":
                        self.assertEqual(1, len(candidates))
                        self.assertTrue(candidates[0]["postResetNudge"])
                    elif state_name == "history":
                        self.assertEqual(1, len(candidates))
                        self.assertFalse(candidates[0].get("postResetNudge", False))

    def test_focus_event_captures_keep_later_substantive_output_as_history(self):
        # Row 46 of the focus-events capture is
        #   * Flibbertigibbeting… (32s · ↓ 1.5k tokens)
        # the ASCII-fallback spinner frame, sitting inside the block the focus
        # hint owns but directly above the input box: Claude is working, so the
        # pane is busy.  The focus hint peels cosmetic chrome only; a spinner
        # frame inside it is still live.  Asserted as the exact index plus the
        # exact row text rather than a boolean.
        fixtures = {
            "fold55-sample-studio-716-focus-events.txt": ("history:tool-output", 46),
            "fold55-sample-studio-716-after-focus-events.txt": (
                "history:assistant-reply", None,
            ),
        }
        for index, (name, (reason, spinner_index)) in enumerate(
            fixtures.items()
        ):
            with self.subTest(fixture=name):
                capture = (FIXTURES / name).read_text(encoding="utf-8")
                state, hits, candidates, _ = self._scan(
                    capture, pane="%%716-%d" % index,
                )
                walked = self.daemon._claude_tui_status_walk(capture.splitlines())
                self.assertEqual(spinner_index, walked.spinner_index)
                if spinner_index is not None:
                    self.assertEqual(
                        "* Flibbertigibbeting… (32s · ↓ 1.5k tokens)",
                        capture.splitlines()[spinner_index],
                    )
                self.assertFalse(walked.wall_is_current)
                self.assertEqual(reason, walked.wall_recognition_reason)
                self.assertEqual([], hits)
                self.assertEqual(1, len(candidates))
                self.assertFalse(candidates[0].get("postResetNudge", False))
                self.assertEqual(
                    0, state["operationalCounters"]["wall_panes_unrecognized"]
                )

    def test_expired_wall_is_nudge_candidate_not_wall_hit(self):
        capture = (FIXTURES / "fold55-sample-project-675.txt").read_text(
            encoding="utf-8"
        )
        state, hits, candidates, _ = self._scan(capture)

        self.assertEqual([], hits)
        self.assertEqual(1, len(candidates))
        self.assertTrue(candidates[0]["postResetNudge"])
        self.assertEqual(RESET, candidates[0]["resetsAt"])
        self.assertEqual(0, state["operationalCounters"]["claude_wall_hits"])

    def test_visible_unrecognized_wall_warns_and_preserves_bounded_capture(self):
        capture = (
            "  ⎿ You've hit your session limit · resets 7:20am "
            "(Europe/Berlin)\n❯\n"
        )
        state, hits, _, _ = self._scan(capture)

        self.assertEqual([], hits)
        counters = state["operationalCounters"]
        self.assertEqual(1, counters["wall_panes_visible"])
        self.assertEqual(0, counters["wall_panes_recognized"])
        self.assertEqual(1, counters["wall_panes_unrecognized"])
        misses = sorted((self.config_root / "wall-misses").glob("*.txt"))
        self.assertEqual(1, len(misses))
        self.assertEqual(capture, misses[0].read_text(encoding="utf-8"))
        self.assertIn("WARN", self.log.path.read_text(encoding="utf-8"))
        self.assertIn(self.PANE, self.log.path.read_text(encoding="utf-8"))

        for index in range(55):
            self.daemon._write_wall_miss_capture(
                state, f"%bounded-{index}", f"capture-{index}\n",
                NOW + index + 1, self.log,
            )
        self.assertLessEqual(
            len(list((self.config_root / "wall-misses").glob("*.txt"))), 50
        )

    def test_history_demoted_by_unknown_status_shape_is_a_grammar_miss(self):
        # Review P0-1 p7 gap: product-looking but unclosed suffixes are not a
        # positive history reason and must produce one bounded evidence file.
        for index, unknown in enumerate((
            '● Monitor "gate" completed with a brand-new status',
            "✔ Update installed · Restart whenever convenient",
            "✻ Future product status with an unknown shape",
            '● Monitor "gate" novel state',
            "✔ Future product status",
            "● Future product status unknown",
            "● Foo bar",
            *AUTOMATIC_REPLY_UNKNOWN_RENDERINGS,
        )):
            with self.subTest(unknown=unknown):
                capture = WALL + unknown + "\n❯\n"
                state, hits, _, _ = self._scan(
                    capture, pane=f"%gap-{index}", now=NOW + index
                )
                self.assertEqual([], hits)
                counters = state["operationalCounters"]
                self.assertEqual(1, counters["wall_panes_visible"])
                self.assertEqual(0, counters["wall_panes_recognized"])
                self.assertEqual(1, counters["wall_panes_unrecognized"])
                misses = sorted(
                    (self.config_root / "wall-misses").glob(f"*gap-{index}.txt")
                )
                self.assertEqual(1, len(misses))
                warnings = [
                    line for line in self.log.path.read_text().splitlines()
                    if "WARN" in line and f"%gap-{index}" in line
                ]
                self.assertEqual(1, len(warnings))

    def test_assistant_history_is_recognized_and_never_captured_as_a_miss(self):
        capture = (
            WALL
            + "❯ explain the result\n"
            + "● This is a genuine assistant reply with supporting prose.\n"
            + "  The completed turn proves this bullet is conversation output.\n"
            + "❯\n"
        )
        state, hits, _, _ = self._scan(capture)

        self.assertEqual([], hits)
        counters = state["operationalCounters"]
        self.assertEqual(1, counters["wall_panes_visible"])
        self.assertEqual(1, counters["wall_panes_recognized"])
        self.assertEqual(0, counters["wall_panes_unrecognized"])
        self.assertEqual(
            "history:assistant-reply",
            state["claudePanes"][self.PANE]["wallRecognitionReason"],
        )
        self.assertEqual(
            [], list((self.config_root / "wall-misses").glob("*.txt"))
        )

    def test_expired_clock_only_usage_and_fable_walls_are_nudge_candidates(self):
        after = datetime(2026, 9, 4, 5, 21, tzinfo=timezone.utc).timestamp()
        for label in ("usage", "Fable 5"):
            for days in (0, 1, 8):
                now = after + timedelta(days=days).total_seconds()
                with self.subTest(label=label, days=days):
                    capture = (
                        f"You've hit your {label} limit · resets 7:20am "
                        "(Europe/Berlin)\n"
                        "/usage-credits to finish what you're working on.\n❯\n"
                    )
                    state, hits, candidates, _ = self._scan(capture, now=now)
                    self.assertEqual([], hits)
                    self.assertEqual(1, len(candidates))
                    self.assertTrue(candidates[0]["postResetNudge"])
                    self.assertLess(candidates[0]["resetsAt"], now)
                    self.assertEqual(
                        0,
                        state["operationalCounters"][
                            "claude_wall_stale_banners"
                        ],
                    )
                    self.assertEqual(
                        ["parsed-banner"],
                        [
                            item["reason"] for item in
                            state["wallHitTombstones"].values()
                        ],
                    )


class Fold55PostResetNudgeTests(SubswitchdTestCase):
    HOME = "/home/fixture/.claude-2"
    PANE = "%55"
    TEXT = (
        "Continue exactly where you left off. The usage limit has reset; "
        "do not repeat completed work."
    )
    SESSION_ID = "11111111-1111-4111-8111-111111111111"

    def setUp(self):
        super().setUp()
        self.capture = (FIXTURES / "fold55-sample-project-675.txt").read_text(
            encoding="utf-8"
        )
        wall = self.daemon._claude_wall_match(self.capture)
        self.fingerprint = self.daemon.claude_limit_fingerprint(
            self.capture, 400, NOW
        )
        self.candidate = {
            "pane": self.PANE,
            "pid": "77",
            "session": "known-session",
            "sessionId": self.SESSION_ID,
            "home": self.HOME,
            "claudePid": "77",
            "agentPid": "77",
            "agentStartedAt": 123,
            "pids": ["77"],
            "screenCapture": self.capture,
            "captureDigest": hashlib.sha256(self.capture.encode()).hexdigest(),
            "fingerprint": self.fingerprint,
            "wallStatus": wall.banner,
            "wallKind": wall.kind,
            "resetsAt": RESET,
            "postResetNudge": True,
        }
        self.inventory = {
            "77": {
                "argv": ["claude", "--resume", self.SESSION_ID],
                "executable": "claude",
                "environment": ["CLAUDE_CONFIG_DIR=" + self.HOME],
                "parent": "1",
                "start_time": 123,
            }
        }
        self.candidate["resumeInventory"] = self.inventory

    def _run(self, state, mode="shadow", candidate=None, capture=None,
             inventory=None, resume_panes=(), enforce=True,
             capture_failure=False, corrupt_final_state=False,
             config=None, now=NOW):
        candidate = dict(candidate or self.candidate)
        fresh_capture = self.capture if capture is None else capture
        fresh_inventory = self.inventory if inventory is None else inventory
        commands = []
        capture_count = 0
        display_count = 0
        typed_draft = False

        def command(arguments, **_kwargs):
            nonlocal capture_count, display_count, typed_draft
            commands.append(list(arguments))
            if arguments[0:2] == ["tmux", "capture-pane"]:
                if capture_failure:
                    return 1, "", "fixture capture failure"
                capture_count += 1
                if typed_draft:
                    return 0, fresh_capture.replace(
                        "❯\u00a0", "❯ " + self.TEXT, 1
                    ), ""
                return 0, fresh_capture, ""
            if arguments[0:2] == ["tmux", "display-message"]:
                display_count += 1
                if corrupt_final_state and display_count == 2:
                    self.daemon.STATE_PATH.write_text(
                        "{not-json", encoding="utf-8"
                    )
                return 0, (
                    f"{candidate['pane']}\t77\tclaude\t400\t"
                    "forge-shell known-session\n"
                ), ""
            if arguments[0:2] == ["tmux", "send-keys"]:
                persisted = self.daemon.load_json(self.daemon.STATE_PATH, {})
                self.assertEqual(
                    self.fingerprint,
                    persisted["claudePanes"][candidate["pane"]]["nudgeFingerprint"],
                )
                if "-l" in arguments:
                    typed_draft = True
                return 0, "", ""
            raise AssertionError("unexpected command: %r" % arguments)

        runtime_config = dict(config or {
            "watcher": {"nudgeMode": mode, "nudgeText": self.TEXT}
        })
        runtime_config.setdefault("enforce", enforce)
        self.daemon.CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        self.daemon.atomic_write(
            self.daemon.CONFIG_PATH, json.dumps(runtime_config, indent=2) + "\n"
        )
        self.daemon.STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        self.daemon.atomic_write(
            self.daemon.STATE_PATH, json.dumps(state, indent=2) + "\n"
        )
        source = (
            fresh_inventory if callable(fresh_inventory)
            else lambda: fresh_inventory
        )
        with patch.object(self.daemon, "run_command", side_effect=command):
            acted = self.daemon.nudge_expired_claude_panes(
                [candidate],
                runtime_config,
                state,
                now,
                enforce,
                self.log,
                inventory_source=source,
                resume_panes=resume_panes,
            )
        return acted, commands

    def _write_runtime_config(self, mode="enforce", enforce=True):
        self.daemon.CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        self.daemon.atomic_write(
            self.daemon.CONFIG_PATH,
            json.dumps({
                "enforce": enforce,
                "watcher": {"nudgeMode": mode, "nudgeText": self.TEXT},
            }) + "\n",
        )

    @staticmethod
    def _send_commands(commands):
        return [item for item in commands if item[0:2] == ["tmux", "send-keys"]]

    def test_seeded_shadow_sequence_counts_once_and_never_sends(self):
        state = self.daemon.default_state()
        before = dict(self.candidate, resetsAt=NOW + 1)
        before_acted, before_commands = self._run(state, candidate=before)
        self.assertEqual([], before_acted)
        self.assertEqual([], self._send_commands(before_commands))

        acted, commands = self._run(state)
        self.assertEqual([self.PANE], acted)
        self.assertEqual([], self._send_commands(commands))
        self.assertEqual(1, state["operationalCounters"]["nudge_shadow_would_act"])

        repeated, commands = self._run(state)
        self.assertEqual([], repeated)
        self.assertEqual([], self._send_commands(commands))
        self.assertEqual(1, state["operationalCounters"]["nudge_shadow_would_act"])

        resumed, commands = self._run(state, candidate=dict(
            self.candidate,
            postResetNudge=False,
            screenCapture="assistant resumed\n❯\n",
        ))
        self.assertEqual([], resumed)
        self.assertEqual([], self._send_commands(commands))

    def test_enforce_sends_one_literal_pair_after_durable_reservation(self):
        state = self.daemon.default_state()
        acted, commands = self._run(state, mode="enforce")

        self.assertEqual([self.PANE], acted)
        sends = self._send_commands(commands)
        self.assertEqual(2, len(sends))
        self.assertIn("-l", sends[0])
        self.assertIn(self.TEXT, sends[0])
        self.assertEqual("Enter", sends[1][-1])
        self.assertEqual(1, state["operationalCounters"]["nudges_sent"])
        persisted = self.daemon.load_json(self.daemon.STATE_PATH, {})
        self.assertEqual(
            self.fingerprint,
            persisted["claudePanes"][self.PANE]["nudgeFingerprint"],
        )
        self.assertEqual([], self._run(state, mode="enforce")[0])

    def test_enforce_refuses_when_the_durable_gate_changes_after_claim(self):
        """The caller's stale enforce argument cannot outlive the disk gate."""

        state = self.daemon.default_state()
        self._write_runtime_config()
        captures = 0
        commands = []

        def command(arguments, **_kwargs):
            nonlocal captures
            commands.append(list(arguments))
            if arguments[0:2] == ["tmux", "display-message"]:
                return 0, (
                    f"{self.PANE}\t77\tclaude\t400\t"
                    "forge-shell known-session\n"
                ), ""
            if arguments[0:2] == ["tmux", "capture-pane"]:
                captures += 1
                if captures == 1:
                    self._write_runtime_config(mode="shadow")
                return 0, self.capture, ""
            if arguments[0:2] == ["tmux", "send-keys"]:
                raise AssertionError("sent after durable nudge gate changed")
            raise AssertionError("unexpected command: %r" % arguments)

        self.daemon.STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        self.daemon.atomic_write(self.daemon.STATE_PATH, json.dumps(state) + "\n")
        with patch.object(self.daemon, "run_command", side_effect=command):
            acted = self.daemon.nudge_expired_claude_panes(
                [self.candidate],
                {"enforce": True,
                 "watcher": {"nudgeMode": "enforce", "nudgeText": self.TEXT}},
                state, NOW, True, self.log,
                inventory_source=lambda: self.inventory,
            )

        self.assertEqual([], acted)
        self.assertEqual([], self._send_commands(commands))
        self.assertEqual(1, state["operationalCounters"]["nudge_aborted_stale"])

    def test_UUID_CHANGE_aborts_when_final_session_identity_changes(self):
        changed = "22222222-2222-4222-8222-222222222222"
        infos = [
            {
                "home": self.HOME,
                "sessionId": self.SESSION_ID,
                "claudePid": "77",
                "directChildPids": [],
            },
            {
                "home": self.HOME,
                "sessionId": changed,
                "claudePid": "77",
                "directChildPids": [],
            },
        ]
        inventories = [
            self.inventory,
            {
                "77": {
                    **self.inventory["77"],
                    "argv": ["claude", "--resume", changed],
                },
            },
        ]
        state = self.daemon.default_state()
        acted, commands = self._run(
            state, mode="enforce",
            inventory=lambda: (
                inventories.pop(0) if len(inventories) > 1 else inventories[0]
            ),
        )
        self.assertEqual([], acted)
        self.assertEqual([], self._send_commands(commands))
        self.assertEqual("released", state["claudePanes"][self.PANE]["nudgeStatus"])

    def test_START_UNPROVED_aborts_when_process_birth_is_unavailable(self):
        candidate = dict(self.candidate, agentStartedAt=None)
        inventory = {
            "77": {**self.inventory["77"], "start_time": None},
        }
        state = self.daemon.default_state()
        acted, commands = self._run(
            state, mode="enforce", candidate=candidate, inventory=inventory,
        )
        self.assertEqual([], acted)
        self.assertEqual([], self._send_commands(commands))
        self.assertNotIn("nudgeStatus", state["claudePanes"][self.PANE])

    def test_DURABLE_REREAD_FALLBACK_aborts_and_counts_unreadable_state(self):
        state = self.daemon.default_state()
        with patch.object(
            self.daemon, "_load_json_object_strict", return_value=None,
        ):
            acted, commands = self._run(state, mode="enforce")
        self.assertEqual([], acted)
        self.assertEqual([], self._send_commands(commands))
        self.assertEqual("released", state["claudePanes"][self.PANE]["nudgeStatus"])
        self.assertEqual(
            1, state["operationalCounters"]["nudge_aborted_state_unreadable"]
        )

    def test_notice_prefix_lookalikes_are_history_and_never_reach_tmux(self):
        for transcript in (
            "● Goal check-in: background work no longer running "
            "assistant reply: deployment is complete.",
            '● Monitor "gate" ended assistant reply: deployment is complete.',
            "✔ Update installed package foo",
        ):
            with self.subTest(transcript=transcript):
                capture = WALL + transcript + "\n❯\n"
                candidate = dict(
                    self.candidate,
                    screenCapture=capture,
                    captureDigest=hashlib.sha256(capture.encode()).hexdigest(),
                )
                state = self.daemon.default_state()
                acted, commands = self._run(
                    state, mode="enforce", candidate=candidate,
                )
                self.assertEqual([], acted)
                self.assertEqual([], self._send_commands(commands))
                self.assertEqual({}, state["claudeNudgeReservations"])
                self.assertEqual(0, state["operationalCounters"]["nudges_sent"])

    def test_enforce_recaptures_immediately_before_typing(self):
        """A draft after claim must release it so a later safe retry can act."""

        state = self.daemon.default_state()
        self._write_runtime_config()
        draft_capture = self.capture.replace("❯\u00a0", "❯ user starts typing", 1)
        captures = [self.capture, draft_capture]
        commands = []
        typed_draft = False

        def command(arguments, **_kwargs):
            nonlocal typed_draft
            commands.append(list(arguments))
            if arguments[0:2] == ["tmux", "display-message"]:
                return 0, (
                    f"{self.PANE}\t77\tclaude\t400\t"
                    "forge-shell known-session\n"
                ), ""
            if arguments[0:2] == ["tmux", "capture-pane"]:
                if typed_draft:
                    return 0, self.capture.replace(
                        "❯\u00a0", "❯ " + self.TEXT, 1
                    ), ""
                return 0, captures.pop(0), ""
            if arguments[0:2] == ["tmux", "send-keys"]:
                if "-l" in arguments:
                    typed_draft = True
                return 0, "", ""
            raise AssertionError("unexpected command: %r" % arguments)

        self.daemon.STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        self.daemon.atomic_write(self.daemon.STATE_PATH, json.dumps(state) + "\n")
        with patch.object(self.daemon, "run_command", side_effect=command):
            acted = self.daemon.nudge_expired_claude_panes(
                [self.candidate],
                {"watcher": {"nudgeMode": "enforce", "nudgeText": self.TEXT}},
                state, NOW, True, self.log,
                inventory_source=lambda: self.inventory,
            )

        self.assertEqual([], acted)
        self.assertEqual([], self._send_commands(commands))
        self.assertEqual([], captures)
        self.assertEqual(1, state["operationalCounters"]["nudge_aborted_stale"])
        pane_state = state["claudePanes"][self.PANE]
        self.assertNotIn("nudgeFingerprint", pane_state)
        self.assertEqual("released", pane_state["nudgeStatus"])
        self.assertEqual({}, state["claudeNudgeReservations"])

        commands.clear()
        typed_draft = False
        captures.extend([self.capture] * 3)
        with patch.object(self.daemon, "run_command", side_effect=command):
            repeated = self.daemon.nudge_expired_claude_panes(
                [self.candidate],
                {"watcher": {"nudgeMode": "enforce", "nudgeText": self.TEXT}},
                state, NOW + 1, True, self.log,
                inventory_source=lambda: self.inventory,
            )
        self.assertEqual([self.PANE], repeated)
        self.assertEqual(2, len(self._send_commands(commands)))

    def test_final_authorization_refreshes_inventory_and_durable_wall(self):
        """A child and account latch appearing at final capture must block."""

        state = self.daemon.default_state()
        self._write_runtime_config()
        commands = []
        phase = {"captures": 0, "final": False}
        checks = {"inventory": 0, "latch": 0}
        child_inventory = {
            **self.inventory,
            "88": {"parent": "77", "argv": ["bash"], "executable": "bash"},
        }
        original_latch = self.daemon._claude_home_wall_latch

        def command(arguments, **_kwargs):
            commands.append(list(arguments))
            if arguments[0:2] == ["tmux", "display-message"]:
                return 0, (
                    f"{self.PANE}\t77\tclaude\t400\t"
                    "forge-shell known-session\n"
                ), ""
            if arguments[0:2] == ["tmux", "capture-pane"]:
                phase["captures"] += 1
                if phase["captures"] == 2:
                    persisted = self.daemon.merge_state(
                        self.daemon.load_json(self.daemon.STATE_PATH, {})
                    )
                    persisted["providers"]["claude"]["walled"][self.HOME] = {
                        "accountId": "2",
                        "observedAt": NOW,
                        "resetAt": NOW + 60,
                        "fingerprint": "live-final-wall",
                    }
                    persisted["claudeNudgeReservations"]["competing"] = {
                        "home": self.HOME,
                        "identity": "known-session",
                        "fingerprint": "other-wall",
                        "pane": "%other",
                        "mode": "enforce",
                        "reservedAt": NOW,
                        "status": "reserved",
                    }
                    self.daemon.atomic_write(
                        self.daemon.STATE_PATH, json.dumps(persisted) + "\n"
                    )
                    phase["final"] = True
                return 0, self.capture, ""
            if arguments[0:2] == ["tmux", "send-keys"]:
                return 0, "", ""
            raise AssertionError("unexpected command: %r" % arguments)

        def inventory_source():
            if phase["final"]:
                checks["inventory"] += 1
                return child_inventory
            return self.inventory

        def wall_latch(*args, **kwargs):
            if phase["final"]:
                checks["latch"] += 1
            return original_latch(*args, **kwargs)

        self.daemon.STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        self.daemon.atomic_write(self.daemon.STATE_PATH, json.dumps(state) + "\n")
        with patch.object(self.daemon, "run_command", side_effect=command), \
                patch.object(
                    self.daemon, "_claude_home_wall_latch", side_effect=wall_latch
                ):
            acted = self.daemon.nudge_expired_claude_panes(
                [self.candidate],
                {"watcher": {"nudgeMode": "enforce", "nudgeText": self.TEXT}},
                state, NOW, True, self.log,
                inventory_source=inventory_source,
            )

        self.assertEqual([], acted)
        self.assertEqual([], self._send_commands(commands))
        self.assertEqual(1, checks["inventory"])
        # The second fresh inventory alone is sufficient to refuse the action;
        # the durable wall path has its own strict-reread regression below.
        self.assertEqual(0, checks["latch"])
        self.assertEqual(1, state["operationalCounters"]["nudge_aborted_stale"])

    def test_final_authorization_window_aborts_before_slow_send(self):
        state = self.daemon.default_state()
        with patch.object(
            self.daemon.time, "monotonic", side_effect=(10.0, 11.0)
        ) as monotonic:
            acted, commands = self._run(state, mode="enforce")

        self.assertEqual([], acted)
        self.assertEqual([], self._send_commands(commands))
        self.assertEqual(2, monotonic.call_count)
        self.assertEqual(1, state["operationalCounters"]["nudge_aborted_stale"])

    def test_final_authorization_window_is_the_half_second_constant(self):
        self.assertEqual(0.5, self.daemon.NUDGE_FINAL_WINDOW_SECONDS)
        for elapsed, expected_sends in ((0.4, 2), (0.6, 0)):
            with self.subTest(elapsed=elapsed):
                state = self.daemon.default_state()
                clock = {"value": 10.0}

                def monotonic(elapsed=elapsed, clock=clock):
                    current = clock["value"]
                    clock["value"] = 10.0 + elapsed
                    return current

                with patch.object(
                    self.daemon.time, "monotonic", side_effect=monotonic,
                ):
                    acted, commands = self._run(state, mode="enforce")

                sends = self._send_commands(commands)
                self.assertEqual(expected_sends, len(sends))
                if expected_sends:
                    self.assertEqual([self.PANE], acted)
                    self.assertEqual(self.TEXT, sends[0][-1])
                    self.assertEqual(
                        0,
                        state["operationalCounters"].get(
                            "nudge_aborted_stale", 0,
                        ),
                    )
                else:
                    self.assertEqual([], acted)
                    self.assertEqual(
                        1,
                        state["operationalCounters"]["nudge_aborted_stale"],
                    )

    def test_durable_reread_precedes_the_final_capture_and_monotonic_guard(self):
        source = inspect.getsource(
            self.daemon._final_authorize_and_send_claude_nudge
        )
        reread = source.index("_load_json_object_strict(STATE_PATH)")
        capture = source.index("_run_authorized_claude_action(")
        owner = inspect.getsource(self.daemon._run_authorized_claude_action)
        guard = owner.index("elapsed = time.monotonic() - authorization.captured_at")
        send = owner.index("return run_command(arguments", guard)

        self.assertLess(reread, capture)
        self.assertLess(guard, send)

    def test_multiline_nudge_text_is_rejected_at_load_and_default_is_sent(self):
        state = self.daemon.default_state()
        self.daemon.CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        self.daemon.CONFIG_PATH.write_text(
            json.dumps({
                "watcher": {
                    "nudgeMode": "enforce", "nudgeText": "FIRST\nSECOND"
                }
            }) + "\n",
            encoding="utf-8",
        )
        config = self.daemon.ensure_config(state=state, log=self.log)

        acted, commands = self._run(state, mode="enforce", config=config)

        self.assertEqual([self.PANE], acted)
        sends = self._send_commands(commands)
        self.assertEqual(2, len(sends))
        self.assertEqual(self.TEXT, sends[0][-1])
        self.assertEqual("Enter", sends[1][-1])
        self.assertEqual(1, state["operationalCounters"]["nudge_text_rejected"])
        warnings = [
            line for line in self.log.path.read_text(encoding="utf-8").splitlines()
            if "WARN" in line and "nudgeText" in line
        ]
        self.assertEqual(1, len(warnings))

    def test_escape_nudge_text_is_rejected_at_load(self):
        state = self.daemon.default_state()
        self.daemon.CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        self.daemon.CONFIG_PATH.write_text(
            json.dumps({
                "watcher": {
                    "nudgeMode": "enforce", "nudgeText": "continue\u001b[31m"
                }
            }) + "\n",
            encoding="utf-8",
        )

        config = self.daemon.ensure_config(state=state, log=self.log)

        self.assertEqual(self.TEXT, config["watcher"]["nudgeText"])
        self.assertEqual(1, state["operationalCounters"]["nudge_text_rejected"])

    def test_send_path_rejects_mutated_reserved_control_text(self):
        state = self.daemon.default_state()
        self.daemon.STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        self.daemon.atomic_write(self.daemon.STATE_PATH, json.dumps(state) + "\n")
        lock = self.daemon.acquire_control_lock()
        try:
            intents = self.daemon._reserve_expired_claude_nudges(
                [self.candidate],
                {"watcher": {"nudgeMode": "enforce", "nudgeText": self.TEXT}},
                state, NOW, True, self.log, lock,
            )
        finally:
            self.daemon.release_control_lock(lock)
        intents[0]["text"] = "continue\u001b[31m"
        commands = []

        def command(arguments, **_kwargs):
            commands.append(list(arguments))
            if arguments[0:2] == ["tmux", "display-message"]:
                return 0, (
                    f"{self.PANE}\t77\tclaude\t400\t"
                    "forge-shell known-session\n"
                ), ""
            if arguments[0:2] == ["tmux", "capture-pane"]:
                return 0, self.capture, ""
            if arguments[0:2] == ["tmux", "send-keys"]:
                return 0, "", ""
            raise AssertionError("unexpected command: %r" % arguments)

        with patch.object(self.daemon, "run_command", side_effect=command):
            acted = self.daemon.execute_reserved_claude_nudges(
                intents, state, NOW, self.log,
                inventory_source=lambda: self.inventory,
            )

        self.assertEqual([], acted)
        self.assertEqual([], self._send_commands(commands))
        self.assertEqual(1, state["operationalCounters"]["nudge_aborted_stale"])
        self.assertEqual(1, state["operationalCounters"]["nudge_text_rejected"])

    def test_enforce_tmux_commands_run_after_durable_reserve_and_unlock(self):
        state = self.daemon.default_state()
        self._write_runtime_config()
        commands = []
        typed_draft = False

        def command(arguments, **_kwargs):
            nonlocal typed_draft
            commands.append(list(arguments))
            probe = self.daemon.acquire_control_lock(timeout_seconds=0)
            self.assertIsNotNone(
                probe, "tmux command ran while control.lock was held: %r" % arguments,
            )
            self.daemon.release_control_lock(probe)
            persisted = self.daemon.merge_state(
                self.daemon.load_json(self.daemon.STATE_PATH, {})
            )
            if arguments[0:2] == ["tmux", "send-keys"]:
                self.assertTrue(
                    persisted["claudeNudgeReservations"],
                    "tmux action ran before the durable reservation",
                )
            if arguments[0:2] == ["tmux", "display-message"]:
                return 0, (
                    f"{self.PANE}\t77\tclaude\t400\t"
                    "forge-shell known-session\n"
                ), ""
            if arguments[0:2] == ["tmux", "capture-pane"]:
                return 0, (
                    self.capture.replace("❯\u00a0", "❯ " + self.TEXT, 1)
                    if typed_draft else self.capture
                ), ""
            if arguments[0:2] == ["tmux", "send-keys"]:
                if "-l" in arguments:
                    typed_draft = True
                return 0, "", ""
            raise AssertionError("unexpected command: %r" % arguments)

        self.daemon.STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        self.daemon.atomic_write(self.daemon.STATE_PATH, json.dumps(state) + "\n")
        with patch.object(self.daemon, "run_command", side_effect=command):
            acted = self.daemon.nudge_expired_claude_panes(
                [self.candidate],
                {"watcher": {"nudgeMode": "enforce", "nudgeText": self.TEXT}},
                state, NOW, True, self.log,
                inventory_source=lambda: self.inventory,
            )

        self.assertEqual([self.PANE], acted)
        self.assertEqual(2, len(self._send_commands(commands)))

    def test_durable_identity_dedupes_a_recreated_pane(self):
        state = self.daemon.default_state()
        state["claudeNudgeReservations"]["durable"] = {
            "home": self.HOME,
            "identity": "same-session",
            "fingerprint": self.fingerprint,
            "pane": "%663",
            "reservedAt": NOW - 1,
            "status": "sent",
        }
        recreated = dict(self.candidate, pane="%675", sessionId="same-session")

        acted, commands = self._run(state, candidate=recreated)

        self.assertEqual([], acted)
        self.assertEqual([], self._send_commands(commands))
        self.assertEqual(0, state["operationalCounters"]["nudge_shadow_would_act"])

    def test_losing_intent_cannot_release_another_attempts_claim(self):
        state = self.daemon.default_state()
        key = self.daemon._nudge_reservation_key(
            self.SESSION_ID, self.fingerprint
        )
        state["claudeNudgeReservations"][key] = {
            "attemptId": "winner", "home": self.HOME,
            "identity": self.SESSION_ID, "fingerprint": self.fingerprint,
            "pane": self.PANE, "status": "reserved", "reservedAt": NOW,
        }
        state["claudePanes"][self.PANE] = {
            "nudgeAttemptId": "winner", "nudgeIdentity": self.SESSION_ID,
            "nudgeFingerprint": self.fingerprint,
        }
        self.daemon.atomic_write(
            self.daemon.STATE_PATH, json.dumps(state, indent=2) + "\n"
        )
        losing = {
            "attemptId": "loser", "reservationKey": key,
            "identity": self.SESSION_ID, "fingerprint": self.fingerprint,
            "pane": self.PANE,
        }

        self.daemon._persist_nudge_outcome(
            state, losing, "released", NOW + 1, "nudge_aborted_stale"
        )

        winner = state["claudeNudgeReservations"][key]
        self.assertEqual("winner", winner["attemptId"])
        self.assertEqual("reserved", winner["status"])
        self.assertEqual(
            "winner", state["claudePanes"][self.PANE]["nudgeAttemptId"]
        )
        persisted = self.daemon.load_json(self.daemon.STATE_PATH, {})
        self.assertEqual(
            "winner",
            persisted["claudeNudgeReservations"][key]["attemptId"],
        )

    def test_nudge_ledger_identity_ignores_scrollback_position(self):
        first = self.daemon.claude_limit_fingerprint(self.capture, 100, NOW)
        second = self.daemon.claude_limit_fingerprint(self.capture, 101, NOW)
        self.assertNotEqual(first, second)
        self.assertEqual(
            self.daemon._nudge_reservation_key("same-session", first),
            self.daemon._nudge_reservation_key("same-session", second),
        )

        state = self.daemon.default_state()
        state["claudeNudgeReservations"]["legacy-positioned-key"] = {
            "home": self.HOME,
            "identity": "same-session",
            "fingerprint": first,
            "pane": self.PANE,
            "reservedAt": NOW - 1,
            "status": "sent",
        }
        moved = dict(
            self.candidate, sessionId="same-session", fingerprint=second
        )
        acted, commands = self._run(state, candidate=moved, mode="enforce")
        self.assertEqual([], acted)
        self.assertEqual([], self._send_commands(commands))

    def test_transient_capture_abort_releases_for_next_tick_retry(self):
        state = self.daemon.default_state()
        acted, commands = self._run(
            state, mode="enforce", capture_failure=True, now=NOW
        )
        self.assertEqual([], acted)
        self.assertEqual([], self._send_commands(commands))
        self.assertEqual({}, state["claudeNudgeReservations"])

        acted, commands = self._run(
            state, mode="enforce", capture_failure=False, now=NOW + 1
        )
        self.assertEqual([self.PANE], acted)
        self.assertEqual(2, len(self._send_commands(commands)))

        acted, commands = self._run(
            state, mode="enforce", capture_failure=False, now=NOW + 2
        )
        self.assertEqual([], acted)
        self.assertEqual([], self._send_commands(commands))

    def test_repeated_transient_abort_never_consumes_the_identity(self):
        state = self.daemon.default_state()
        for offset in (0, 1):
            acted, commands = self._run(
                state,
                mode="enforce",
                capture_failure=True,
                now=NOW + offset,
            )
            self.assertEqual([], acted)
            self.assertEqual([], self._send_commands(commands))
        self.assertEqual({}, state["claudeNudgeReservations"])

        acted, commands = self._run(
            state, mode="enforce", capture_failure=False, now=NOW + 2
        )
        self.assertEqual([self.PANE], acted)
        self.assertEqual(2, len(self._send_commands(commands)))

    def test_durable_identity_ledger_prunes_by_age_and_caps_each_home(self):
        state = self.daemon.default_state()
        ledger = state["claudeNudgeReservations"]
        ledger["ancient"] = {
            "home": self.HOME, "identity": "ancient",
            "fingerprint": "ancient",
            "reservedAt": NOW - (14 * 24 * 60 * 60) - 1,
            "status": "sent",
        }
        for index in range(70):
            ledger["recent-%02d" % index] = {
                "home": self.HOME,
                "identity": "session-%02d" % index,
                "fingerprint": "fp-%02d" % index,
                "reservedAt": NOW - index,
                "status": "sent",
            }
        ledger["other-home"] = {
            "home": "/home/fixture/.claude-3", "identity": "other",
            "fingerprint": "other", "reservedAt": NOW - 100,
            "status": "sent",
        }

        self.daemon.nudge_expired_claude_panes(
            [], {}, state, NOW, True, self.log,
            inventory_source=lambda: self.inventory,
        )

        self.assertNotIn("ancient", ledger)
        self.assertLessEqual(
            sum(1 for entry in ledger.values() if entry["home"] == self.HOME),
            64,
        )
        self.assertIn("other-home", ledger)

    def test_draft_busy_live_wall_and_resume_precedence_never_send(self):
        cases = {
            "draft": dict(
                candidate=dict(
                    self.candidate,
                    screenCapture=self.capture.replace(
                        "❯\u00a0", "❯ continue relentlessly", 1
                    ),
                ),
                capture=self.capture.replace(
                    "❯\u00a0", "❯ continue relentlessly", 1
                ),
                counter="nudge_skipped_draft",
            ),
            "busy": dict(
                capture=self.capture.replace(
                    "❯\u00a0", "✻ Running scheduled task (Sep 4 7:30am)", 1
                ),
                # The candidate was bare under lock; becoming busy in the
                # post-lock reread consumes the intent as stale.
                counter="nudge_aborted_stale",
            ),
            "still-walled": dict(walled=True),
            "resume-wins": dict(resume_panes=(self.PANE,)),
        }
        for name, case in cases.items():
            with self.subTest(case=name):
                state = self.daemon.default_state()
                if case.get("walled"):
                    state["providers"]["claude"]["walled"][self.HOME] = {
                        "resetAt": NOW + 60,
                        "observedAt": NOW - 60,
                    }
                acted, commands = self._run(
                    state,
                    mode="enforce",
                    candidate=case.get("candidate"),
                    capture=case.get("capture"),
                    resume_panes=case.get("resume_panes", ()),
                )
                self.assertEqual([], acted)
                self.assertEqual([], self._send_commands(commands))
                if case.get("counter"):
                    self.assertEqual(
                        1, state["operationalCounters"][case["counter"]]
                    )

    def test_changed_capture_process_or_live_child_fails_closed(self):
        changed_inventory = {
            "77": {**self.inventory["77"], "start_time": 999},
        }
        cases = (
            {"capture": self.capture.replace("sample-code", "changed")},
            {"inventory": changed_inventory},
            {"capture_failure": True},
        )
        for case in cases:
            with self.subTest(case=case):
                state = self.daemon.default_state()
                acted, commands = self._run(state, mode="enforce", **case)
                self.assertEqual([], acted)
                self.assertEqual([], self._send_commands(commands))

        child_inventory = {
            **self.inventory,
            "88": {"parent": "77", "argv": ["bash"], "executable": "bash"},
        }
        state = self.daemon.default_state()
        acted, commands = self._run(
            state, mode="enforce", inventory=child_inventory,
        )
        self.assertEqual([], acted)
        self.assertEqual([], self._send_commands(commands))

    def test_default_text_and_mode_are_shadow(self):
        state = self.daemon.default_state()
        self.daemon.STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        self.daemon.atomic_write(self.daemon.STATE_PATH, json.dumps(state) + "\n")
        calls = []

        def command(arguments, **_kwargs):
            calls.append(list(arguments))
            if arguments[0:2] == ["tmux", "capture-pane"]:
                return 0, self.capture, ""
            if arguments[0:2] == ["tmux", "display-message"]:
                return 0, (
                    f"{self.PANE}\t77\tclaude\t400\t"
                    "forge-shell known-session\n"
                ), ""
            raise AssertionError(arguments)

        with patch.object(self.daemon, "run_command", side_effect=command):
            self.daemon.nudge_expired_claude_panes(
                [self.candidate], {}, state, NOW, True, self.log,
                inventory_source=lambda: self.inventory,
            )
        self.assertEqual([], self._send_commands(calls))
        self.assertEqual(1, state["operationalCounters"]["nudge_shadow_would_act"])
        self.assertEqual(self.TEXT, self.daemon.DEFAULT_CLAUDE_NUDGE_TEXT)

    def test_candidate_changes_only_nudge_state_and_its_counter(self):
        state = self.daemon.default_state()
        state["incidents"]["kept"] = {"status": "open"}
        state["pendingSwitch"]["claude"] = {"target": "2"}
        state["wallStaleSightings"]["kept"] = {"count": 7}
        before = {
            "providers": json.loads(json.dumps(state["providers"])),
            "incidents": json.loads(json.dumps(state["incidents"])),
            "pendingSwitch": json.loads(json.dumps(state["pendingSwitch"])),
            "wallStaleSightings": json.loads(json.dumps(state["wallStaleSightings"])),
            "claude_wall_hits": state["operationalCounters"]["claude_wall_hits"],
            "claude_wall_stale_banners": state["operationalCounters"][
                "claude_wall_stale_banners"
            ],
        }

        self.assertEqual([self.PANE], self._run(state)[0])

        for key in ("providers", "incidents", "pendingSwitch", "wallStaleSightings"):
            self.assertEqual(before[key], state[key])
        self.assertEqual(
            before["claude_wall_hits"],
            state["operationalCounters"]["claude_wall_hits"],
        )
        self.assertEqual(
            before["claude_wall_stale_banners"],
            state["operationalCounters"]["claude_wall_stale_banners"],
        )


class Fold55IncidentDetailTests(SubswitchdTestCase):
    def test_unknown_session_never_becomes_a_runnable_forge_resume_command(self):
        state = self.daemon.default_state()
        home = "/home/fixture/.claude-2"
        state["providers"]["claude"]["walled"][home] = {
            "accountId": "2",
            "observedAt": NOW - 60,
            "resetAt": NOW + 60,
            "fingerprint": "wall",
            "wallKind": "session",
            "wallStatus": "You've hit your session limit · resets 7:24am (Europe/Berlin)",
        }
        hits = self.daemon.claude_wall_incident_hits(state, [], NOW)
        self.daemon.evaluate_wall_incidents(
            state, hits, [], NOW, self.log, False, raw_sessions=[]
        )

        iid = self.daemon.incident_id("claude", home, "walled-account")
        incident = state["incidents"][iid]
        self.assertNotIn("forge-resume unknown", incident["detail"])
        self.assertNotIn("forge-resume unknown", incident["operatorCommand"])
        self.assertEqual("", incident["operatorCommand"])

    def test_pane_id_fallback_never_becomes_a_runnable_forge_resume_command(self):
        state = self.daemon.default_state()
        home = "/home/fixture/.claude-2"
        state["providers"]["claude"]["walled"][home] = {
            "accountId": "2",
            "observedAt": NOW - 60,
            "resetAt": NOW + 60,
            "fingerprint": "wall",
            "wallKind": "session",
            "wallStatus": "You've hit your session limit · resets 7:24am (Europe/Berlin)",
            "session": "%668",
            "pane": "%668",
        }
        state["claudePanes"]["%668"] = {
            "shadowManualRemedy": "forge-resume %668",
        }

        hits = self.daemon.claude_wall_incident_hits(state, [], NOW)
        self.daemon.evaluate_wall_incidents(
            state, hits, [], NOW, self.log, False, raw_sessions=[]
        )

        iid = self.daemon.incident_id("claude", home, "walled-account")
        incident = state["incidents"][iid]
        self.assertNotIn("forge-resume %668", incident["detail"])
        self.assertEqual("", incident["operatorCommand"])

    def test_persisted_wall_keeps_known_session_in_incident_remedy(self):
        state = self.daemon.default_state()
        home = "/home/fixture/.claude-2"
        state["providers"]["claude"]["walled"][home] = {
            "accountId": "2",
            "observedAt": NOW - 60,
            "resetAt": NOW + 60,
            "fingerprint": "wall",
            "wallKind": "session",
            "wallStatus": "You've hit your session limit · resets 7:24am (Europe/Berlin)",
            "session": "known-session",
            "pane": "%55",
        }
        hits = self.daemon.claude_wall_incident_hits(state, [], NOW)
        self.daemon.evaluate_wall_incidents(
            state, hits, [], NOW, self.log, False,
            raw_sessions=["known-session"],
        )

        iid = self.daemon.incident_id("claude", home, "walled-account")
        detail = state["incidents"][iid]["detail"]
        self.assertIn("sessions on this home: known-session", detail)
        self.assertIn("resume elsewhere: forge-resume known-session", detail)

    def test_legacy_latch_recovers_session_from_its_shadow_manual_remedy(self):
        state = self.daemon.default_state()
        home = "/home/fixture/.claude-2"
        state["providers"]["claude"]["walled"][home] = {
            "accountId": "2",
            "observedAt": NOW - 60,
            "resetAt": NOW + 60,
            "fingerprint": "wall",
            "wallKind": "session",
            "wallStatus": "You've hit your session limit · resets 7:24am (Europe/Berlin)",
            "pane": "%55",
        }
        state["claudePanes"]["%55"] = {
            "shadowManualRemedy": "forge-resume known-session",
        }

        hits = self.daemon.claude_wall_incident_hits(state, [], NOW)
        self.daemon.evaluate_wall_incidents(
            state, hits, [], NOW, self.log, False,
            raw_sessions=["known-session"],
        )

        iid = self.daemon.incident_id("claude", home, "walled-account")
        detail = state["incidents"][iid]["detail"]
        self.assertIn("sessions on this home: known-session", detail)
        self.assertIn("resume elsewhere: forge-resume known-session", detail)


if __name__ == "__main__":
    import unittest

    unittest.main()
