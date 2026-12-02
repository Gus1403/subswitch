#!/usr/bin/env python3
"""Fold 45: Claude wall chrome is positional and resume-safe."""

from pathlib import Path
from unittest.mock import patch

from tests.test_subswitchd_unit import SubswitchdTestCase


FIXTURE_ROOT = Path(__file__).resolve().parent / "fixtures" / "live-walls"


class ClaudeWallResumeAndChromeTests(SubswitchdTestCase):
    # The live fixtures state a 9:20pm (Europe/Berlin) session reset. Fold 46
    # bounds a session banner to five hours after the hit, so this clock sits
    # inside that window; the stale case has its own fold-46 coverage.
    NOW = 1_777_919_400.0
    HOME = "/home/fixture/.claude-5"
    PEER = "/home/fixture/.claude-4"
    PANE = "%wall"
    UUID = "123e4567-e89b-12d3-a456-426614174000"

    def setUp(self):
        super().setUp()
        self.HOME = str(Path(self.tempdir.name) / ".claude-source")
        self.PEER = str(Path(self.tempdir.name) / ".claude-peer")
        for home in (self.HOME, self.PEER):
            history = Path(home) / "projects" / "-work" / (self.UUID + ".jsonl")
            history.parent.mkdir(parents=True)
            history.write_text('{"type":"summary"}\n', encoding="utf-8")
        (Path(self.PEER) / ".claude.json").write_text(
            '{"hasCompletedOnboarding":true}', encoding="utf-8"
        )

    @staticmethod
    def _fixture(name):
        return (FIXTURE_ROOT / name).read_text(encoding="utf-8")

    def _scan(self, capture):
        state = self.daemon.default_state()
        listing = (
            "%s\t77\tclaude\t400\tforge\tlive\t/work\t@1\t"
            "forge-shell forge\n"
        ) % self.PANE

        def command(arguments, **_kwargs):
            if arguments[1] == "list-panes":
                return 0, listing, ""
            if arguments[1] == "capture-pane":
                return 0, capture, ""
            return 0, "", ""

        info = {
            "home": self.HOME,
            "pids": ["77"],
            "claudePid": "77",
            "directChildPids": [],
        }
        with patch.object(
            self.daemon, "run_command", side_effect=command,
        ), patch.object(
            self.daemon, "_pane_claude_info", return_value=info,
        ), patch.object(
            self.daemon, "claude_live_uuid", return_value=("", None),
        ):
            hits = self.daemon.scan_claude_panes(
                state,
                self.NOW,
                self.log,
                config={"homes": [self.HOME, self.PEER]},
            )
        return state, hits

    def _resume_result(self):
        return self.daemon.PolicyResult(
            (),
            self.daemon.PolicyState(),
            (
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

    def _assert_shadow_resume(self, capture):
        state, hits = self._scan(capture)
        self.assertEqual(1, len(hits))
        hit = hits[0]
        hit.update({
            "sessionId": self.UUID,
            "sessionIdSource": "jsonl-linux",
            "session": "forge",
            "window": "live",
            "windowId": "@1",
            "paneStartCommand": "forge-shell forge",
            "agentStartedAt": 900.0,
        })
        inventory = {
            "77": {
                "parent": "1", "argv": ["claude", "--resume", self.UUID],
                "executable": "claude", "start_time": 900.0,
                "environment": ["CLAUDE_CONFIG_DIR=" + self.HOME],
                "open_paths": ["/tmp/%s.jsonl" % self.UUID],
            },
        }
        config = {
            "homes": [self.HOME, self.PEER],
            "watcher": {"autoResume": True, "resumeMode": "shadow"},
        }

        with patch.object(
            self.daemon, "claude_resume_uuid",
            return_value=("jsonl-linux", self.UUID),
        ), patch.object(
            self.daemon, "run_command", return_value=(0, capture, ""),
        ):
            moved = self.daemon.resume_claude_panes(
                hits,
                self._resume_result(),
                config,
                state,
                self.NOW,
                False,
                self.log,
                landed_account="2",
                inventory_source=lambda: inventory,
            )

        self.assertEqual(1, len(moved))
        self.assertIn("shadow session=forge", moved[0])
        self.assertIn("SHADOW resume: would new-window", self.log.path.read_text())
        self.assertEqual(
            1, state["operationalCounters"]["resume_shadow_would_act"],
        )
        self.assertEqual(
            0, state["operationalCounters"]["panes_deferred_busy"],
        )

    def test_real_current_walls_reach_shadow_resume_ready(self):
        for name in (
            "wall-sample-media-1-0.txt",
            "wall-shell-152002-0-0.txt",
        ):
            with self.subTest(fixture=name):
                self._assert_shadow_resume(self._fixture(name))

    def test_spinner_after_current_wall_is_busy(self):
        capture = self._fixture("wall-sample-media-1-0.txt")
        state, hits = self._scan(capture)
        self.assertEqual(1, len(hits))
        spinner_capture = capture.replace(
            "\n✻ Worked for 0s",
            "\n· Frolicking… (2s · ↓ 241 tokens)\n\n✻ Worked for 0s",
        )
        self.assertNotEqual(capture, spinner_capture)
        hit = dict(hits[0], screenCapture=spinner_capture)

        self.assertFalse(self.daemon._claude_resume_readiness(
            spinner_capture, "", False, None, "", {},
        ).idle)

    def test_thinking_spinner_after_current_wall_is_busy(self):
        capture = self._fixture("wall-sample-media-1-0.txt")
        state, hits = self._scan(capture)
        spinner_capture = capture.replace(
            "\n✻ Worked for 0s",
            "\n✶ Deeply thinking\n\n✻ Worked for 0s",
        )
        hit = dict(hits[0], screenCapture=spinner_capture)
        self.assertFalse(self.daemon._claude_resume_readiness(
            spinner_capture, "", False, None, "", {},
        ).idle)

    def test_legacy_bare_prompt_is_idle(self):
        self.assertTrue(self.daemon._claude_resume_readiness(
            "old output\n❯\n", "", False, None, "", {},
        ).idle)

    def test_current_wall_with_draft_prompt_is_not_actionable(self):
        capture = self._fixture("wall-sample-media-1-0.txt")
        before, prompt, after = capture.rpartition("❯\u00a0")
        self.assertTrue(prompt)
        capture = before + "❯ continue after switch" + after
        state, hits = self._scan(capture)
        self.assertEqual(1, len(hits))
        self.assertFalse(self.daemon._claude_resume_readiness(
            capture, "", False, None, "", {},
        ).idle)

    @staticmethod
    def _insert_before_last_summary(capture, line):
        head, marker, tail = capture.rpartition("\n✻ ")
        if not marker:
            raise AssertionError("fixture has no final turn summary")
        return "%s\n%s%s%s" % (head, line, marker, tail)

    def test_assistant_bullet_quoting_footer_is_not_current_wall(self):
        capture = self._insert_before_last_summary(
            self._fixture("wall-shell-152002-0-0.txt"),
            "● The review found Fable 5.1 | ctx: 428.8k/1000.0k "
            "(43%) | master /rc",
        )
        _, hits = self._scan(capture)
        self.assertEqual([], hits)

    def test_tool_output_containing_footer_is_not_current_wall(self):
        capture = self._insert_before_last_summary(
            self._fixture("wall-shell-152002-0-0.txt"),
            "  ⎿  Tool output: Fable 5.1 | ctx: 428.8k/1000.0k "
            "(43%) | master /rc",
        )
        _, hits = self._scan(capture)
        self.assertEqual([], hits)

    def test_real_walls_stay_current_and_billing_history_stays_rejected(self):
        for name in (
            "wall-sample-media-1-0.txt",
            "wall-shell-152002-0-0.txt",
        ):
            with self.subTest(fixture=name):
                _, hits = self._scan(self._fixture(name))
                self.assertEqual(1, len(hits))

        _, hits = self._scan(self._fixture("wall-sample-project-0-0.txt"))
        self.assertEqual([], hits)


if __name__ == "__main__":
    import unittest

    unittest.main()
