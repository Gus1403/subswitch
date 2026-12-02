#!/usr/bin/env python3
"""Fold 49: a mid-tick clearance wins, and pane chrome reads every frame."""

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from unittest.mock import patch

from tests.test_inc45_fold48 import IDLE_FIXTURE, busy_capture, spinner_frames
from tests.test_resume_safety import ResumeSafetyTestCase
from tests.test_subswitchd_unit import REPO_ROOT, SubswitchdTestCase


FIXTURES = REPO_ROOT / "tests" / "fixtures" / "live-walls"
# Bodies Claude renders that the fold-48 pattern could not read: the minute
# form, the upload arrow, a parenthetical with no token report at all, and a
# tool-use tail.  Each is a live frame of a working pane.
LIVE_FRAME_BODIES = (
    "· Herding… (1m 12s · ↓ 3.1k tokens)",
    "✻ Herding… (1m 12s · ↑ 3.1k tokens)",
    "✻ Thinking… (0s)",
    "· Working… (12s · ↓ 321 tokens · 3 tool uses)",
    "✽ Puzzling… (1m 12s · ↓ 3.1k tokens · esc to interrupt)",
    "· Cogitating… (12s · ↓ 321 tokens)",
)
TURN_SUMMARIES = (
    "✻ Worked for 0s · done 9:06 PM",
    "✻ Cogitated for 1s · done 9:06 PM · 14 monitors still running",
    "✻ Baked for 1m 25s · done 9:08 PM · 1 monitor still running",
)


def idle_capture():
    """The same live capture with no spinner frame in it: an idle pane."""

    return IDLE_FIXTURE.read_text(encoding="utf-8")


class ClaudeLiveSpinnerBodyTests(SubswitchdTestCase):
    def test_every_live_body_is_a_frame_for_both_owners(self):
        for body in LIVE_FRAME_BODIES:
            with self.subTest(body=body):
                self.assertIsNotNone(
                    self.daemon.CLAUDE_TUI_SPINNER_RE.fullmatch(body)
                )
                self.assertIsNotNone(self.daemon.PANE_BUSY_RE.search(body))

    def test_every_live_body_makes_the_walker_busy_and_wall_free(self):
        for body in LIVE_FRAME_BODIES:
            with self.subTest(body=body):
                capture = busy_capture(body)
                walked = self.daemon._claude_tui_status_walk(
                    capture.splitlines()
                )
                self.assertIsNotNone(walked.spinner_index)
                self.assertIsNone(
                    self.daemon._claude_tui_tail(capture.splitlines())
                )
                self.assertIsNone(self.daemon._claude_wall_match(capture))

    def test_turn_summaries_stay_finished_work(self):
        for line in TURN_SUMMARIES:
            with self.subTest(line=line):
                self.assertIsNone(
                    self.daemon.CLAUDE_TUI_SPINNER_RE.fullmatch(line)
                )
                self.assertIsNone(self.daemon.PANE_BUSY_RE.search(line))

    def test_indented_frames_and_prose_are_content(self):
        for body in LIVE_FRAME_BODIES:
            with self.subTest(body=body):
                self.assertIsNone(
                    self.daemon.CLAUDE_TUI_SPINNER_RE.fullmatch("  " + body)
                )
        self.assertIsNone(
            self.daemon.CLAUDE_TUI_SPINNER_RE.fullmatch("· summarized")
        )

    def test_one_owner_still_feeds_the_walker_and_the_busy_matcher(self):
        self.assertIn(
            self.daemon.CLAUDE_SPINNER_PATTERN,
            self.daemon.CLAUDE_TUI_SPINNER_RE.pattern,
        )
        self.assertIn(
            self.daemon.CLAUDE_SPINNER_PATTERN,
            self.daemon.PANE_BUSY_RE.pattern,
        )


class ClaudeLiveSpinnerResumeTests(ResumeSafetyTestCase):
    """The regex is load-bearing: prove the frame is what blocks the resume."""

    def _ready(self, capture):
        return self.daemon._claude_resume_readiness(
            capture, "", False, None, "", {},
        ).idle

    def test_the_same_capture_without_a_frame_is_resume_ready(self):
        self.assertTrue(self._ready(idle_capture()))

    def test_no_live_frame_lets_a_working_pane_look_resume_ready(self):
        for body in LIVE_FRAME_BODIES:
            with self.subTest(body=body):
                self.assertFalse(self._ready(busy_capture(body)))

    def test_every_documented_frame_still_blocks_the_resume(self):
        for spinner in spinner_frames():
            with self.subTest(spinner=spinner):
                self.assertFalse(self._ready(busy_capture(spinner)))


class ClaudeIndentedPromptContentTests(SubswitchdTestCase):
    WALL = (
        "⎿  You've hit your session limit · resets 9:20pm (Europe/Berlin)\n"
        "   /usage-credits to finish what you’re working on.\n"
    )

    def test_any_indented_prompt_glyph_is_content(self):
        for line in (
            "   ❯ draft",
            "      ❯ draft",
            "   › draft",
            "      › draft",
        ):
            with self.subTest(line=line):
                self.assertIsNotNone(
                    self.daemon.CLAUDE_TUI_CONTENT_PREFIX_RE.match(line)
                )
                capture = self.WALL + line + "\n"
                self.assertIsNone(
                    self.daemon._claude_tui_tail(capture.splitlines())
                )
                self.assertIsNone(self.daemon._claude_wall_match(capture))

    def test_the_column_zero_prompt_is_still_the_live_prompt(self):
        self.assertIsNone(
            self.daemon.CLAUDE_TUI_CONTENT_PREFIX_RE.match("❯ draft")
        )
        self.assertIsNotNone(
            self.daemon.CLAUDE_TUI_PROMPT_RE.fullmatch("❯ draft")
        )


class ClaudeFooterModelTokenTests(SubswitchdTestCase):
    def test_a_status_glyph_token_is_never_footer_chrome(self):
        for line in (
            "  ·rc | ctx: x | y",
            "  ✻rc | ctx: x | y",
            "  ✶rc | ctx: x | y",
            "  ✢rc | ctx: x | y",
            "  ✳rc | ctx: x | y",
            "  ∗rc | ctx: x | y",
            "  ✽rc | ctx: x | y",
            "  ● quote | ctx: x | y",
            "  ⎿ output | ctx: x | y",
            "  ❯ draft | ctx: x | y",
            "  › draft | ctx: x | y",
            "  _private | ctx: x | y",
        ):
            with self.subTest(line=line):
                self.assertIsNone(
                    self.daemon.CLAUDE_TUI_FOOTER_RE.fullmatch(line)
                )

    def test_any_script_model_token_is_still_footer_chrome(self):
        for line in (
            "  Fable 5.1 | ctx: 262.6k/1000.0k (26%) | master",
            "  Ω-model 1.0 | ctx: 262.6k/1000.0k (26%) | master",
            "  模型 1.0 | ctx: 262.6k/1000.0k (26%) | master",
            "  5-sol | ctx: 262.6k/1000.0k (26%) | master",
        ):
            with self.subTest(line=line):
                self.assertIsNotNone(
                    self.daemon.CLAUDE_TUI_FOOTER_RE.fullmatch(line)
                )

    def test_every_live_capture_still_ends_in_matching_footer_chrome(self):
        captures = sorted(FIXTURES.glob("wall-*.txt"))
        self.assertTrue(captures)
        for path in captures:
            with self.subTest(name=path.name):
                for line in path.read_text(encoding="utf-8").splitlines()[-2:]:
                    self.assertIsNotNone(
                        self.daemon.CLAUDE_TUI_FOOTER_RE.fullmatch(line), line,
                    )


class ControlStaleBannerRelatchTests(SubswitchdTestCase):
    """A banner rejected as stale must still latch once it is current."""

    HIT_AT = 1_788_465_780.0
    BANNER = "You've hit your session limit · resets 9:20pm (Europe/Berlin)"

    def setUp(self):
        super().setUp()
        self.home = (Path(self.tempdir.name) / ".claude-9").resolve()
        self.home.mkdir()
        self.daemon.atomic_write(self.daemon.CONFIG_PATH, json.dumps({
            "notify": False,
            "claude": {"enabled": True, "homes": [str(self.home)]},
            "codex": {"enabled": False},
        }) + "\n")

    def _wall_hit(self, at):
        output = io.StringIO()
        with patch.object(self.daemon.time, "time", return_value=at), \
                contextlib.redirect_stdout(output):
            code = self.daemon.control_wall_hit(
                "claude", str(self.home), self.BANNER, "keepalive"
            )
        return code, json.loads(output.getvalue())

    def _state(self):
        return self.daemon.merge_state(
            self.daemon.load_json(self.daemon.STATE_PATH, {})
        )

    def test_a_stale_banner_is_rejected_and_counted_once(self):
        code, payload = self._wall_hit(self.HIT_AT)

        self.assertEqual(2, code)
        self.assertFalse(payload["recorded"])
        state = self._state()
        self.assertEqual(
            1, state["operationalCounters"]["claude_wall_stale_banners"]
        )
        self.assertEqual({}, state["providers"]["claude"]["walled"])

    def test_the_stale_marker_consumes_no_identity(self):
        self.assertEqual(2, self._wall_hit(self.HIT_AT)[0])

        # Fold 50: the rejection is a sighting in its own durable map, never a
        # tombstone -- the guard must not be able to read it at all.
        state = self._state()
        self.assertEqual({}, state["wallHitTombstones"])
        self.assertEqual(
            [1], [entry["count"] for entry in state["wallStaleSightings"].values()]
        )

    def test_the_same_banner_latches_once_it_becomes_plausible(self):
        self.assertEqual(2, self._wall_hit(self.HIT_AT)[0])

        code, payload = self._wall_hit(self.HIT_AT + 20 * 3600.0)

        self.assertEqual(0, code)
        self.assertTrue(payload["recorded"])
        state = self._state()
        latch = state["providers"]["claude"]["walled"][str(self.home)]
        self.assertEqual("session", latch["wallKind"])
        self.assertEqual(self.BANNER, latch["wallStatus"])
        self.assertEqual(
            "provider-wall",
            state["providers"]["claude"]["exhausted"]["1"]["reason"],
        )
        self.assertEqual(1, state["operationalCounters"]["claude_wall_hits"])
        self.assertEqual(
            1, state["operationalCounters"]["claude_wall_stale_banners"]
        )

    def test_the_same_stale_banner_twice_is_counted_once(self):
        self.assertEqual(2, self._wall_hit(self.HIT_AT)[0])

        code, payload = self._wall_hit(self.HIT_AT + 60.0)

        # Fold 50: counted once, rejected every time. A repeat stays nonzero
        # so the keepalive unit shows degraded instead of reporting green
        # forever while a home keeps re-reporting a line whose reset passed.
        self.assertEqual(2, code)
        self.assertFalse(payload["recorded"])
        state = self._state()
        self.assertEqual(
            1, state["operationalCounters"]["claude_wall_stale_banners"]
        )
        self.assertEqual({}, state["providers"]["claude"]["walled"])

    def test_the_scanner_path_cannot_inflate_the_stale_counter(self):
        self.assertEqual(2, self._wall_hit(self.HIT_AT)[0])

        state = self._state()
        snapshot = self.daemon.ProviderSnapshot(
            "claude", "1", (self.daemon.AccountSnapshot("1"),)
        )
        self.daemon.apply_claude_wall_hits(
            snapshot,
            [{
                "pane": "%9",
                "home": str(self.home),
                "fingerprint": "scanner-copy",
                "wallKind": "session",
                "wallStatus": self.BANNER,
                "scannedAt": self.HIT_AT + 120.0,
                "resetsAt": self.HIT_AT + 23 * 3600.0,
            }],
            {"homes": [str(self.home)]}, state, self.HIT_AT + 120.0, self.log,
        )

        self.assertEqual(
            1, state["operationalCounters"]["claude_wall_stale_banners"]
        )
        self.assertEqual({}, state["providers"]["claude"]["walled"])


class ClaudeMergerResidualTests(SubswitchdTestCase):
    NOW = 1_788_465_000.0
    HOME = "/claude/merger"
    BANNER = "You've hit your session limit · resets 9:20pm (Europe/Berlin)"

    def _latch(self, **overrides):
        latch = {
            "accountId": "1",
            "observedAt": self.NOW,
            "resetAt": self.NOW + 3600.0,
            "reason": "provider-wall",
            "fingerprint": "merger-fp",
            "wallKind": "session",
            "wallStatus": self.BANNER,
            "resetSource": "banner",
        }
        latch.update(overrides)
        return latch

    def _disk(self, latch):
        disk = self.daemon.default_state()
        disk["providers"]["claude"]["walled"][self.HOME] = dict(latch)
        disk["providers"]["claude"]["exhausted"]["1"] = {
            "observedAt": self.NOW,
            "resetAt": self.NOW + 3600.0,
            "reason": "provider-wall",
        }
        return disk

    def _memory(self, consumed, wall_status=None, tombstoned_at=None):
        memory = self.daemon.default_state()
        hit_hash = self.daemon._claude_wall_hit_hash(
            self.HOME, self.BANNER if wall_status is None else wall_status,
        )
        memory["wallHitTombstones"][hit_hash] = {
            "tombstonedAt": (
                self.NOW + 60.0 if tombstoned_at is None else tombstoned_at
            ),
            "reason": "operator-clear",
            "consumed": consumed,
        }
        memory["wallHitTombstoneHomes"][hit_hash] = self.HOME
        return memory

    def test_a_cleared_wall_never_resurrects_its_exhausted_latch(self):
        latch = self._latch()
        memory = self._memory([
            {"fingerprint": "merger-fp", "observedAt": self.NOW},
        ])

        self.daemon.merge_control_owned_state(memory, self._disk(latch))

        self.assertEqual({}, memory["providers"]["claude"]["walled"])
        self.assertEqual({}, memory["providers"]["claude"]["exhausted"])

    def test_a_clearance_consuming_another_identity_still_clears(self):
        latch = self._latch()
        memory = self._memory([
            {"fingerprint": "some-other-pane", "observedAt": self.NOW},
        ])

        self.daemon.merge_control_owned_state(memory, self._disk(latch))

        self.assertEqual({}, memory["providers"]["claude"]["walled"])
        self.assertEqual({}, memory["providers"]["claude"]["exhausted"])

    def test_a_latch_without_a_banner_clears_on_its_home(self):
        latch = self._latch()
        latch.pop("wallStatus")
        memory = self._memory([])

        self.daemon.merge_control_owned_state(memory, self._disk(latch))

        self.assertEqual({}, memory["providers"]["claude"]["walled"])
        self.assertEqual({}, memory["providers"]["claude"]["exhausted"])

    def test_a_wall_observed_after_the_clearance_survives_the_merge(self):
        latch = self._latch(observedAt=self.NOW + 60.0)
        memory = self._memory([])

        self.daemon.merge_control_owned_state(memory, self._disk(latch))

        self.assertEqual(
            latch, memory["providers"]["claude"]["walled"][self.HOME],
        )
        self.assertIn("1", memory["providers"]["claude"]["exhausted"])

    def test_a_non_wall_exhaustion_reason_is_untouched(self):
        memory = self.daemon.default_state()
        disk = self.daemon.default_state()
        disk["providers"]["claude"]["exhausted"]["2"] = {
            "observedAt": self.NOW,
            "reason": "threshold",
        }

        self.daemon.merge_control_owned_state(memory, disk)

        self.assertEqual(
            "threshold",
            memory["providers"]["claude"]["exhausted"]["2"]["reason"],
        )


class ClaudeClearedPaneHitTests(SubswitchdTestCase):
    """The review-46 race: a pane hit collected before an operator clear."""

    REASON = "pane verified healthy by operator"
    BANNER = "You've hit your session limit · resets 9:30pm (UTC)"

    def setUp(self):
        super().setUp()
        self.home = (Path(self.tempdir.name) / ".claude-8").resolve()
        self.home.mkdir()
        self.now = time.time()
        self.claude_config = {"enabled": True, "homes": [str(self.home)]}
        self.daemon.atomic_write(self.daemon.CONFIG_PATH, json.dumps({
            "notify": True,
            "claude": self.claude_config,
            "codex": {"enabled": False},
        }) + "\n")
        self.iid = self.daemon.incident_id(
            "claude", str(self.home), "walled-account"
        )
        state = self.daemon.default_state()
        state["providers"]["claude"]["walled"][str(self.home)] = {
            "accountId": "1",
            "observedAt": self.now - 600.0,
            "resetAt": self.now + 3600.0,
            "reason": "provider-wall",
            "fingerprint": "collection-race",
            "wallKind": "session",
            "wallStatus": self.BANNER,
            "resetSource": "banner",
        }
        state["providers"]["claude"]["exhausted"]["1"] = {
            "observedAt": self.now - 600.0,
            "resetAt": self.now + 3600.0,
            "reason": "provider-wall",
        }
        state["incidents"][self.iid] = {
            "id": self.iid,
            "provider": "claude",
            "subject": str(self.home),
            "kind": "walled-account",
            "class": "session",
            "status": "open",
            "generation": 1,
            "openSent": True,
            "updatedAt": self.now - 600.0,
        }
        state["updatedAt"] = self.now - 600.0
        self.daemon.atomic_write(
            self.daemon.STATE_PATH, json.dumps(state, indent=2) + "\n"
        )

    def _pane_hit(self, scanned_at, fingerprint="collection-race"):
        return {
            "pane": "%9",
            "home": str(self.home),
            "accountId": "1",
            "fingerprint": fingerprint,
            "wallKind": "session",
            "wallStatus": self.BANNER,
            "scannedAt": scanned_at,
            "resetsAt": self.now + 3600.0,
            "session": "forge",
        }

    def _operator_wall_clear(self):
        environment = os.environ.copy()
        environment["SUBSWITCH_CONFIG_HOME"] = str(self.config_root)
        return subprocess.run(
            [
                sys.executable, str(REPO_ROOT / "bin" / "subswitchctl"),
                "wall-clear", "--provider", "claude", "--home", str(self.home),
                "--reason", self.REASON,
            ],
            env=environment, capture_output=True, text=True, check=False,
            timeout=30.0,
        )

    def _locked_tail(self, memory, hits, persist_at):
        snapshot = self.daemon.ProviderSnapshot(
            "claude", "1", (self.daemon.AccountSnapshot("1"),)
        )
        handle = self.daemon.acquire_control_lock()
        try:
            persisted = self.daemon.merge_state(
                self.daemon.load_json(self.daemon.STATE_PATH, {})
            )
            self.daemon.merge_control_owned_state(memory, persisted)
            self.daemon.apply_claude_wall_hits(
                snapshot, hits, self.claude_config, memory, persist_at,
                self.log, include_persisted=True,
            )
            self.daemon.evaluate_wall_incidents(
                memory,
                self.daemon.claude_wall_incident_hits(memory, hits),
                [], persist_at, self.log, True, control_lock=handle,
            )
            memory["updatedAt"] = persist_at
            self.daemon._write_control_state(memory)
        finally:
            self.daemon.release_control_lock(handle)

    def test_a_hit_collected_before_the_clear_never_reopens_the_incident(self):
        memory = {}
        self.assertFalse(self.daemon._reload_tick_state(memory))
        hits = [self._pane_hit(self.now - 600.0)]

        completed = self._operator_wall_clear()
        self.assertEqual(0, completed.returncode, completed.stderr)

        with patch.object(
            self.daemon, "notify",
            side_effect=AssertionError("cleared wall attempted delivery"),
        ):
            self._locked_tail(memory, hits, time.time() + 1.0)

        saved = self.daemon.merge_state(
            self.daemon.load_json(self.daemon.STATE_PATH, {})
        )
        for label, state in (("memory", memory), ("disk", saved)):
            with self.subTest(state=label):
                self.assertEqual({}, state["providers"]["claude"]["walled"])
                self.assertEqual({}, state["providers"]["claude"]["exhausted"])
                incident = state["incidents"][self.iid]
                self.assertEqual("resolved", incident["status"])
                self.assertEqual(1, incident["generation"])
                self.assertEqual(
                    0, state["operationalCounters"]["claude_wall_hits"]
                )

    def test_a_hit_observed_after_the_clear_is_still_a_fresh_wall(self):
        memory = {}
        self.assertFalse(self.daemon._reload_tick_state(memory))

        completed = self._operator_wall_clear()
        self.assertEqual(0, completed.returncode, completed.stderr)

        persist_at = time.time() + 1.0
        hits = [self._pane_hit(persist_at, fingerprint="fresh-capture")]
        hits[0]["resetsAt"] = persist_at + 3600.0
        with self.capture_alert_deliveries() as (messages, _commands):
            self._locked_tail(memory, hits, persist_at)

        self.assertIn(
            str(self.home), memory["providers"]["claude"]["walled"],
        )
        self.assertEqual("open", memory["incidents"][self.iid]["status"])
        self.assertTrue(messages)


if __name__ == "__main__":
    import unittest

    unittest.main()
