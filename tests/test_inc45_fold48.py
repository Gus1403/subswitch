#!/usr/bin/env python3
"""Fold 48: clearances survive collection and pane chrome stays exact."""

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from unittest.mock import patch

from tests.test_resume_safety import ResumeSafetyTestCase
from tests.test_subswitchd_unit import REPO_ROOT, SubswitchdTestCase


FIXTURES = REPO_ROOT / "tests" / "fixtures" / "live-walls"
IDLE_FIXTURE = FIXTURES / "wall-sample-media-1-0.txt"
IDLE_PROMPT = "\u276f\u00a0"
SPINNER_GLYPHS = "·✢✳∗✻✽✶*"


def spinner_frames():
    """Every documented frame glyph, with and without the interrupt hint."""

    for glyph in SPINNER_GLYPHS:
        for hint in ("", " · esc to interrupt"):
            yield "%s Cogitating… (12s · ↓ 321 tokens%s)" % (glyph, hint)
            yield "%s Cogitating… (12s · still thinking%s)" % (glyph, hint)


def busy_capture(spinner):
    """Insert one spinner frame above the live capture's idle prompt.

    The prompt stays exactly where Claude draws it, so only the frame can
    make this pane busy: an unrecognised glyph leaves a walled, auth-dead
    pane looking idle to the resume gate.
    """

    lines = IDLE_FIXTURE.read_text(encoding="utf-8").splitlines()
    prompts = [
        index for index, line in enumerate(lines)
        if line.startswith(IDLE_PROMPT)
    ]
    if not prompts:
        raise AssertionError("fixture has no idle prompt at column zero")
    lines.insert(prompts[-1], spinner)
    return "\n".join(lines) + "\n"


class ClaudeSpinnerFrameTests(SubswitchdTestCase):
    def test_every_frame_with_and_without_the_hint_is_a_spinner(self):
        for spinner in spinner_frames():
            with self.subTest(spinner=spinner):
                self.assertIsNotNone(
                    self.daemon.CLAUDE_TUI_SPINNER_RE.fullmatch(spinner)
                )
                self.assertIsNotNone(self.daemon.PANE_BUSY_RE.search(spinner))
                capture = busy_capture(spinner)
                walked = self.daemon._claude_tui_status_walk(
                    capture.splitlines()
                )
                self.assertIsNotNone(walked.spinner_index)
                self.assertIsNone(self.daemon._claude_tui_tail(
                    capture.splitlines()
                ))
                self.assertIsNone(self.daemon._claude_wall_match(capture))

    def test_indented_dot_prose_continuation_is_not_a_spinner(self):
        for line in (
            "  · Cogitating… (12s · ↓ 321 tokens)",
            "  · summarized",
            "  ✻ Cogitating… (12s · still thinking)",
        ):
            with self.subTest(line=line):
                self.assertIsNone(
                    self.daemon.CLAUDE_TUI_SPINNER_RE.fullmatch(line)
                )

    def test_turn_summaries_are_finished_work_not_frames(self):
        for line in (
            "✻ Worked for 0s · done 9:06 PM",
            "✻ Cogitated for 1s · done 9:06 PM · 14 monitors still running",
        ):
            with self.subTest(line=line):
                self.assertIsNone(
                    self.daemon.CLAUDE_TUI_SPINNER_RE.fullmatch(line)
                )
                self.assertIsNone(self.daemon.PANE_BUSY_RE.search(line))

    def test_plus_is_not_an_ascii_spinner_fallback(self):
        line = "+ Cogitating… (12s · ↓ 321 tokens)"
        self.assertIsNone(self.daemon.CLAUDE_TUI_SPINNER_RE.fullmatch(line))
        self.assertIsNone(self.daemon.PANE_BUSY_RE.search(line))

    def test_one_owner_feeds_the_walker_and_the_busy_matcher(self):
        self.assertIn(
            self.daemon.CLAUDE_SPINNER_PATTERN,
            self.daemon.CLAUDE_TUI_SPINNER_RE.pattern,
        )
        self.assertIn(
            self.daemon.CLAUDE_SPINNER_PATTERN,
            self.daemon.PANE_BUSY_RE.pattern,
        )


class ClaudeSpinnerResumeSafetyTests(ResumeSafetyTestCase):
    def test_no_frame_lets_an_auth_dead_pane_look_idle_or_would_act(self):
        first, second = self.root / "one", self.root / "two"
        first.mkdir(exist_ok=True)
        second.mkdir(exist_ok=True)
        for spinner in spinner_frames():
            with self.subTest(spinner=spinner):
                capture = busy_capture(spinner)
                self.assertFalse(self.daemon._claude_resume_readiness(
                    capture, "", False, None, "", {},
                ).idle)

                state = self.daemon.default_state()
                calls = []
                with patch.object(
                    self.daemon, "run_command",
                    side_effect=lambda argv, **_k: calls.append(argv) or (0, "", ""),
                ), patch.object(
                    self.daemon, "claude_resume_uuid",
                    return_value=("argv", self.UUID),
                ):
                    self.daemon.resume_claude_panes(
                        [self.claude_hit(
                            first, authDead=True, screenCapture=capture,
                        )],
                        self.result(),
                        self.claude_config(first, second, resumeMode="shadow"),
                        state, 1000.0, True, self.log, landed_account="2",
                        inventory_source=lambda: {"77": {"parent": "1"}},
                    )

                counters = state["operationalCounters"]
                self.assertEqual(0, counters["resume_shadow_would_act"])
                self.assertEqual(
                    1, counters["resume_shadow_blocked_by_guard"]
                )
                self.assertFalse(any(
                    len(item) > 1 and item[1] in (
                        "new-window", "new-session", "kill-window",
                        "kill-session", "send-keys", "respawn-pane",
                    ) for item in calls
                ))


class ClaudeFooterDenyListTests(SubswitchdTestCase):
    WALL = (
        "⎿  You've hit your session limit · resets 9:20pm (Europe/Berlin)\n"
        "   /usage-credits to finish what you’re working on.\n"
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

    def test_a_non_ascii_model_token_is_still_footer_chrome(self):
        self.assertIsNotNone(self.daemon.CLAUDE_TUI_FOOTER_RE.fullmatch(
            "  Ω-model 1.0 | ctx: 262.6k/1000.0k (26%) | master"
        ))

    def test_product_markers_stay_content_under_the_deny_list(self):
        for line in (
            "  ● quote | ctx: x | y",
            "  ⎿ output | ctx: x | y",
            "  ❯ draft | ctx: x | y",
            "  › draft | ctx: x | y",
        ):
            with self.subTest(line=line):
                self.assertIsNone(
                    self.daemon.CLAUDE_TUI_FOOTER_RE.fullmatch(line)
                )

    def test_a_non_ascii_model_footer_keeps_a_real_wall_visible(self):
        capture = IDLE_FIXTURE.read_text(encoding="utf-8").replace(
            "  Fable 5.1 |", "  Ω-model 1.0 |",
        )
        self.assertIn("  Ω-model 1.0 |", capture)
        self.assertIsNotNone(
            self.daemon._claude_tui_tail(capture.splitlines())
        )
        self.assertIsNotNone(self.daemon._claude_wall_match(capture))

    def test_an_indented_draft_glyph_cannot_expose_a_historical_wall(self):
        for echo in ("  ❯ draft | ctx: x | y", "  › draft | ctx: x | y"):
            with self.subTest(echo=echo):
                capture = self.WALL + echo + "\n"
                self.assertIsNone(
                    self.daemon._claude_tui_tail(capture.splitlines())
                )
                self.assertIsNone(self.daemon._claude_wall_match(capture))


class ClaudeKindlessPlausibilityTests(SubswitchdTestCase):
    NOW = 1_788_465_000.0
    HOME = "/claude/kindless"
    BANNER = "You've hit your session limit · resets 9:20pm (Europe/Berlin)"

    def _apply(self, hit):
        state = self.daemon.default_state()
        snapshot = self.daemon.ProviderSnapshot(
            "claude", "1", (self.daemon.AccountSnapshot("1"),)
        )
        self.daemon.apply_claude_wall_hits(
            snapshot, [hit], {"homes": [self.HOME]}, state, self.NOW, self.log,
        )
        return state

    def test_session_hit_without_scanned_at_is_still_bounded(self):
        state = self._apply({
            "pane": "%9", "home": self.HOME, "fingerprint": "no-scanned-at",
            "wallKind": "session", "wallStatus": self.BANNER,
            "observedAt": self.NOW, "resetsAt": self.NOW + 23 * 3600.0,
        })

        self.assertEqual({}, state["providers"]["claude"]["walled"])
        self.assertEqual(
            1, state["operationalCounters"]["claude_wall_stale_banners"]
        )
        self.assertFalse(any(
            event.get("type") == "implausible-reset"
            for event in state["operationalEvents"]
        ))
        # Fold 50: the stale sighting is its own record, and the pane identity
        # this capture carries is consumed so the frozen transcript cannot
        # relatch once its clock rolls into the product window.
        self.assertEqual(
            ["implausible-reset"],
            [entry["reason"] for entry in state["wallHitTombstones"].values()],
        )
        self.assertEqual(
            [1], [entry["count"] for entry in state["wallStaleSightings"].values()]
        )

    def test_kind_less_hit_is_bounded_by_the_writer_usage_default(self):
        state = self._apply({
            "pane": "%9", "home": self.HOME, "fingerprint": "no-kind",
            "wallStatus": self.BANNER, "scannedAt": self.NOW,
            "resetsAt": self.NOW + 8 * 86400.0,
        })

        self.assertEqual({}, state["providers"]["claude"]["walled"])
        self.assertEqual(
            1, state["operationalCounters"]["claude_wall_stale_banners"]
        )

    def test_kind_less_hit_inside_the_usage_window_still_latches(self):
        state = self._apply({
            "pane": "%9", "home": self.HOME, "fingerprint": "no-kind-ok",
            "wallStatus": self.BANNER, "scannedAt": self.NOW,
            "resetsAt": self.NOW + 6 * 86400.0,
        })

        latch = state["providers"]["claude"]["walled"][self.HOME]
        self.assertEqual("usage", latch["wallKind"])
        self.assertEqual(
            0, state["operationalCounters"]["claude_wall_stale_banners"]
        )


class ControlStaleBannerTombstoneTests(SubswitchdTestCase):
    HIT_AT = 1_788_465_780.0
    BANNER = "You've hit your session limit · resets 9:20pm (Europe/Berlin)"

    def setUp(self):
        super().setUp()
        self.home = (Path(self.tempdir.name) / ".claude-6").resolve()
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

    def test_a_repeated_stale_banner_is_counted_and_rejected_once(self):
        first_code, _first = self._wall_hit(self.HIT_AT)
        self.assertNotEqual(0, first_code)
        state = self.daemon.merge_state(
            self.daemon.load_json(self.daemon.STATE_PATH, {})
        )
        # Fold 50: the control path's stale rejection writes NO tombstone at
        # all -- its fingerprint is the banner text, so a consumed identity
        # there would bar a pane-less home's only observer for fourteen days.
        self.assertEqual({}, state["wallHitTombstones"])
        self.assertEqual(
            [1], [entry["count"] for entry in state["wallStaleSightings"].values()]
        )

        second_code, second = self._wall_hit(self.HIT_AT + 60.0)

        # Counted once, but never green: a home still re-reporting a dead line
        # keeps the keepalive unit degraded instead of reporting success.
        self.assertEqual(2, second_code)
        self.assertFalse(second["recorded"])
        state = self.daemon.merge_state(
            self.daemon.load_json(self.daemon.STATE_PATH, {})
        )
        self.assertEqual({}, state["providers"]["claude"]["walled"])
        self.assertEqual(
            1, state["operationalCounters"]["claude_wall_stale_banners"]
        )


class ClaudeOperatorClearDuringCollectionTests(SubswitchdTestCase):
    REASON = "pane verified healthy by operator"

    def setUp(self):
        super().setUp()
        self.home = (Path(self.tempdir.name) / ".claude-7").resolve()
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
            "wallStatus": "You've hit your session limit · resets 9:30pm (UTC)",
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

    def test_clear_landing_during_collection_survives_the_final_persist(self):
        reloaded = {}
        self.assertFalse(self.daemon._reload_tick_state(reloaded))
        self.assertIn(str(self.home), reloaded["providers"]["claude"]["walled"])

        completed = self._operator_wall_clear()
        self.assertEqual(0, completed.returncode, completed.stderr)
        self.assertTrue(json.loads(completed.stdout)["cleared"])

        persist_at = time.time() + 1.0
        snapshot = self.daemon.ProviderSnapshot(
            "claude", "1", (self.daemon.AccountSnapshot("1"),)
        )
        with patch.object(
            self.daemon, "notify",
            side_effect=AssertionError("cleared wall attempted delivery"),
        ):
            handle = self.daemon.acquire_control_lock()
            try:
                persisted = self.daemon.merge_state(
                    self.daemon.load_json(self.daemon.STATE_PATH, {})
                )
                self.daemon.merge_control_owned_state(reloaded, persisted)
                self.daemon.apply_claude_wall_hits(
                    snapshot, [], self.claude_config, reloaded, persist_at,
                    self.log, include_persisted=True,
                )
                self.daemon.evaluate_wall_incidents(
                    reloaded,
                    self.daemon.claude_wall_incident_hits(reloaded, []),
                    [], persist_at, self.log, True,
                )
                reloaded["updatedAt"] = persist_at
                self.daemon._write_control_state(reloaded)
            finally:
                self.daemon.release_control_lock(handle)

        saved = self.daemon.merge_state(
            self.daemon.load_json(self.daemon.STATE_PATH, {})
        )
        for label, state in (("memory", reloaded), ("disk", saved)):
            with self.subTest(state=label):
                self.assertEqual({}, state["providers"]["claude"]["walled"])
                self.assertNotIn("1", state["providers"]["claude"]["exhausted"])
                incident = state["incidents"][self.iid]
                self.assertEqual("resolved", incident["status"])
                self.assertEqual(1, incident["generation"])
                self.assertIn(self.REASON, incident["resolvedDetail"])
                self.assertEqual(
                    1,
                    state["operationalCounters"]["claude_wall_operator_clears"],
                )
                self.assertEqual(
                    0, state["operationalCounters"]["claude_wall_hits"]
                )
                self.assertEqual(
                    ["operator-clear"],
                    [
                        entry["reason"]
                        for entry in state["wallHitTombstones"].values()
                    ],
                )

    def test_a_wall_observed_after_the_clear_is_a_fresh_latch(self):
        completed = self._operator_wall_clear()
        self.assertEqual(0, completed.returncode, completed.stderr)

        disk = self.daemon.merge_state(
            self.daemon.load_json(self.daemon.STATE_PATH, {})
        )
        memory = self.daemon.merge_state(
            self.daemon.load_json(self.daemon.STATE_PATH, {})
        )
        fresh = {
            "accountId": "1",
            "observedAt": time.time() + 600.0,
            "resetAt": time.time() + 3600.0,
            "reason": "provider-wall",
            "fingerprint": "fresh-wall",
            "wallKind": "session",
            "wallStatus": "You've hit your session limit · resets 9:30pm (UTC)",
            "resetSource": "banner",
        }
        memory["providers"]["claude"]["walled"][str(self.home)] = fresh

        self.daemon.merge_control_owned_state(memory, disk)

        self.assertEqual(
            fresh, memory["providers"]["claude"]["walled"][str(self.home)],
        )


if __name__ == "__main__":
    import unittest

    unittest.main()
