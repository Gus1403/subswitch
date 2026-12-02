#!/usr/bin/env python3
"""Fold 43: one backwards status walker rejects Claude turn history."""

import json
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from tests.test_subswitchd_unit import FakeSchedulerClock, SubswitchdTestCase


FIXTURE_ROOT = Path(__file__).resolve().parent / "fixtures" / "live-walls"


class ClaudeWallStatusWalkerTests(SubswitchdTestCase):
    NOW = datetime(2026, 9, 3, 19, 10, tzinfo=timezone.utc).timestamp()
    RESET = datetime(2026, 9, 3, 19, 20, tzinfo=timezone.utc).timestamp()
    HOME = "/home/fixture/.claude-5"
    PEER = "/home/fixture/.claude-4"
    PANE = "%wall"

    @staticmethod
    def _fixture(name):
        return (FIXTURE_ROOT / name).read_text(encoding="utf-8")

    @classmethod
    def _billing_wall_prefix(cls):
        capture = cls._fixture("wall-sample-project-0-0.txt")
        return capture.split("❯ Write tests for the sample CSV parser.\n", 1)[0]

    @staticmethod
    def _history_capture(tip=""):
        return (
            "❯ continue\n"
            "  ⎿  You've hit your session limit · resets 9:20pm "
            "(Europe/Berlin)\n"
            "     /usage-credits to finish what you’re working on.\n\n"
            "❯ submitted later turn\n"
            "● assistant response\n"
            + tip
            + "✻ Worked for 1s · done 9:07 PM · 1 monitor still running\n"
            "──────────────────────────────────────── pane ─\n"
            "❯ draft\n"
            "────────────────────────────────────────────────\n"
            "  Fable 5.1 | ctx: 1.0k/1000.0k (1%) | master\n"
            "  ⏵⏵ bypass permissions on · ← for agents\n"
        )

    def _scan(self, capture, state=None, now=None):
        state = state or self.daemon.default_state()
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
                self.NOW if now is None else now,
                self.log,
                config={"homes": [self.HOME, self.PEER]},
            )
        return state, hits

    def _snapshot(self):
        accounts = tuple(
            self.daemon.AccountSnapshot(
                account_id,
                (
                    self.daemon.Window(
                        "fiveHour", used, self.daemon.WindowKind.FIVE_HOUR,
                        self.RESET,
                    ),
                    self.daemon.Window(
                        "sevenDay", used, self.daemon.WindowKind.WEEKLY,
                        self.RESET + 7 * 24 * 60 * 60,
                    ),
                    self.daemon.Window(
                        "scoped:Fable", used, self.daemon.WindowKind.WEEKLY,
                        self.RESET + 7 * 24 * 60 * 60,
                    ),
                ),
                self.NOW,
                credential_usable=True,
            )
            for account_id, used in (("1", 10.0), ("2", 5.0))
        )
        return self.daemon.ProviderSnapshot("claude", "1", accounts)

    def _tick(self, capture):
        state = self.daemon.default_state()
        self.daemon.STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        self.daemon.STATE_PATH.write_text(json.dumps(state), encoding="utf-8")
        listing = (
            "%s\t77\tclaude\t400\tforge\tlive\t/work\t@1\t"
            "forge-shell forge\n"
        ) % self.PANE
        switch_commands = []

        def command(arguments, **_kwargs):
            if arguments[0:2] == ["tmux", "list-panes"]:
                return 0, listing, ""
            if arguments[0:2] == ["tmux", "capture-pane"]:
                return 0, capture, ""
            if arguments[0:2] == ["cswap", "switch"]:
                switch_commands.append(list(arguments))
                return 0, json.dumps({"activeAccountNumber": 2}), ""
            return 0, "", ""

        config = {
            "enforce": True,
            "notify": False,
            "host": {"role": "server"},
            "alerts": {"rawClaudeProcesses": False},
            "dailyProof": {"enabled": False},
            "claude": {
                "enabled": True,
                "homes": [self.HOME, self.PEER],
                "identityGuard": False,
                "directFallback": False,
                "planGuard": False,
                "invisibleAccountNotify": False,
                "unusableFleetNotify": False,
                "watcher": {"autoResume": False},
            },
            "codex": {"enabled": False},
        }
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
        ), patch.object(
            self.daemon, "collect_claude", return_value=self._snapshot(),
        ), patch.object(
            self.daemon, "_run_claude_roster",
            return_value=(0, json.dumps({"activeAccountNumber": 2}), ""),
        ), patch.object(
            self.daemon, "scan_invisible_claude_accounts",
        ), patch.object(
            self.daemon, "scan_unusable_claude_fleet",
        ):
            summary = self.daemon.tick(
                config,
                state,
                False,
                self.log,
                clock=FakeSchedulerClock(self.NOW),
                inventory_source=lambda: {},
            )
        return state, summary, switch_commands

    def test_plural_monitor_summary_is_current_wall(self):
        capture = self._billing_wall_prefix()
        self.assertIn("1 monitor still running", capture)
        capture = capture.replace(
            "1 monitor still running", "14 monitors still running",
        )
        _, hits = self._scan(capture)
        self.assertEqual(1, len(hits))

    def test_each_real_current_wall_layout_is_one_hit(self):
        captures = {
            "wall-sample-media-1-0.txt": self._fixture(
                "wall-sample-media-1-0.txt"
            ),
            "wall-shell-152002-0-0.txt": self._fixture(
                "wall-shell-152002-0-0.txt"
            ),
            "wall-sample-project-0-0.txt": self._billing_wall_prefix(),
        }
        for name, capture in captures.items():
            with self.subTest(fixture=name):
                _, hits = self._scan(capture)
                self.assertEqual(1, len(hits))

    def test_full_billing_capture_with_later_output_is_history(self):
        _, hits = self._scan(
            self._fixture("wall-sample-project-0-0.txt")
        )
        self.assertEqual([], hits)

    def test_submitted_turn_history_is_not_wall_and_tick_has_no_side_effect(self):
        capture = self._history_capture()
        _, hits = self._scan(capture)
        self.assertEqual([], hits)

        state, summary, switch_commands = self._tick(capture)
        self.assertEqual([], switch_commands)
        self.assertEqual([], [
            decision for decision in summary["decisions"]
            if decision.get("kind") == "switch"
        ])
        self.assertEqual({}, state["incidents"])
        self.assertEqual(
            0,
            state["operationalCounters"]["claude_walled_accounts_now"],
        )

    def test_tip_after_banner_is_not_a_turn(self):
        capture = (
            "  ⎿  You've hit your session limit · resets 9:20pm "
            "(Europe/Berlin)\n"
            "     /usage-credits to finish what you’re working on.\n"
            "  ⎿  Tip: ask Claude to explain a file\n"
            "✻ Worked for 1s · done 9:07 PM · 2 agents coordinating\n"
            "──────────────────────────────────────── pane ─\n"
            "❯\n"
            "────────────────────────────────────────────────\n"
            "  Fable 5.1 | ctx: 1.0k/1000.0k (1%) | master\n"
            "  ⏵⏵ bypass permissions on · ← for agents\n"
        )
        state, hits = self._scan(capture)
        self.assertEqual(1, len(hits))
        self.assertTrue(self.daemon._claude_resume_readiness(
            capture, "", False, None, "", {},
        ).idle)

    def test_tip_after_later_submitted_turn_does_not_hide_history(self):
        capture = self._history_capture("  ⎿ Tip: try another prompt\n")
        _, hits = self._scan(capture)
        self.assertEqual([], hits)

    def test_tool_output_after_later_submitted_turn_is_history(self):
        capture = self._history_capture().replace(
            "● assistant response", "  Ran 1 shell command",
        )
        _, hits = self._scan(capture)
        self.assertEqual([], hits)

    def test_corner_tree_prefix_forms_are_current(self):
        for prefix in ("└ ", "╰ "):
            with self.subTest(prefix=prefix):
                capture = (
                    "%sYou've hit your session limit · resets 9:20pm "
                    "(Europe/Berlin)\n"
                    "%s/usage-credits to finish what you're working on.\n"
                    "❯\n"
                ) % (prefix, prefix)
                _, hits = self._scan(capture)
                self.assertEqual(1, len(hits))

    def test_identical_banner_for_five_ticks_counts_once(self):
        state = self.daemon.default_state()
        capture = self._fixture("wall-shell-152002-0-0.txt")
        fingerprints = set()
        for offset in range(5):
            state, hits = self._scan(capture, state, self.NOW + offset)
            self.assertEqual(1, len(hits))
            fingerprints.add(hits[0]["fingerprint"])
        self.assertEqual(1, len(fingerprints))
        self.assertEqual(
            1, state["operationalCounters"]["claude_wall_hits"],
        )


if __name__ == "__main__":
    import unittest

    unittest.main()
