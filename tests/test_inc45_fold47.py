#!/usr/bin/env python3
"""Fold 47: busy Claude panes cannot expose historical walls as current."""

import json
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from tests.test_subswitchd_unit import FakeSchedulerClock, SubswitchdTestCase


FIXTURE_ROOT = Path(__file__).resolve().parent / "fixtures" / "live-walls"


class ClaudeBusyWallAndFooterTests(SubswitchdTestCase):
    NOW = datetime(2026, 9, 3, 19, 10, tzinfo=timezone.utc).timestamp()
    RESET = datetime(2026, 9, 3, 19, 20, tzinfo=timezone.utc).timestamp()
    HOME = "/home/fixture/.claude-5"
    PEER = "/home/fixture/.claude-4"
    PANE = "%wall"

    @staticmethod
    def _fixture(name):
        return (FIXTURE_ROOT / name).read_text(encoding="utf-8")

    @classmethod
    def _busy_capture(cls, spinner):
        capture = cls._fixture("wall-sample-media-1-0.txt")
        busy = capture.replace("❯\u00a0", spinner, 1)
        if busy == capture:
            raise AssertionError("fixture has no idle prompt")
        return busy

    def _listing(self):
        return (
            "%s\t77\tclaude\t400\tforge\tlive\t/work\t@1\t"
            "forge-shell forge\n"
        ) % self.PANE

    def _info(self):
        return {
            "home": self.HOME,
            "pids": ["77"],
            "claudePid": "77",
            "directChildPids": [],
        }

    def _scan(self, capture):
        state = self.daemon.default_state()

        def command(arguments, **_kwargs):
            if arguments[0:2] == ["tmux", "list-panes"]:
                return 0, self._listing(), ""
            if arguments[0:2] == ["tmux", "capture-pane"]:
                return 0, capture, ""
            return 0, "", ""

        with patch.object(
            self.daemon, "run_command", side_effect=command,
        ), patch.object(
            self.daemon, "_pane_claude_info", return_value=self._info(),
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
        switch_commands = []

        def command(arguments, **_kwargs):
            if arguments[0:2] == ["tmux", "list-panes"]:
                return 0, self._listing(), ""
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
                "watcher": {"autoResume": True, "resumeMode": "shadow"},
            },
            "codex": {"enabled": False},
        }
        with patch.object(
            self.daemon, "run_command", side_effect=command,
        ), patch.object(
            self.daemon, "_pane_claude_info", return_value=self._info(),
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
        ), patch.object(
            self.daemon, "resume_claude_panes",
        ) as resume:
            summary = self.daemon.tick(
                config,
                state,
                False,
                self.log,
                clock=FakeSchedulerClock(self.NOW),
                inventory_source=lambda: {},
            )
        return state, summary, switch_commands, resume

    def test_busy_spinners_hide_historical_wall_from_scanner_and_tick(self):
        for spinner in (
            "· Frolicking… (2s · ↓ 241 tokens)",
            "✶ Deliberating… (8s thinking deeply)",
        ):
            with self.subTest(spinner=spinner):
                capture = self._busy_capture(spinner)
                _, hits = self._scan(capture)
                self.assertEqual([], hits)

                state, summary, switch_commands, resume = self._tick(capture)
                self.assertEqual([], switch_commands)
                self.assertEqual([], [
                    decision for decision in summary["decisions"]
                    if decision.get("kind") == "switch"
                ])
                self.assertEqual({}, state["incidents"])
                self.assertEqual(
                    0,
                    state["operationalCounters"][
                        "claude_walled_accounts_now"
                    ],
                )
                resume.assert_not_called()

    def test_real_current_wall_fixtures_remain_one_hit(self):
        for name in (
            "wall-sample-media-1-0.txt",
            "wall-shell-152002-0-0.txt",
        ):
            with self.subTest(fixture=name):
                _, hits = self._scan(self._fixture(name))
                self.assertEqual(1, len(hits))

    def test_footer_regex_rejects_indented_product_markers(self):
        for line in (
            "  ● quote | ctx: x | y",
            "  ⎿ output | ctx: x | y",
            "  ❯ draft | ctx: x | y",
            "  › draft | ctx: x | y",
        ):
            with self.subTest(line=line):
                self.assertIsNone(
                    self.daemon.CLAUDE_TUI_FOOTER_RE.fullmatch(line),
                )

    def test_footer_regex_still_accepts_the_live_footer_lines(self):
        for name in (
            "wall-sample-media-1-0.txt",
            "wall-shell-152002-0-0.txt",
            "wall-sample-project-0-0.txt",
        ):
            lines = self._fixture(name).splitlines()
            for line in lines[-2:]:
                with self.subTest(fixture=name, line=line):
                    self.assertIsNotNone(
                        self.daemon.CLAUDE_TUI_FOOTER_RE.fullmatch(line),
                    )

    def test_indented_product_markers_cannot_hide_wall_history(self):
        capture = self._fixture("wall-sample-media-1-0.txt")
        footer = next(
            line for line in capture.splitlines()
            if " | ctx: " in line
        )
        for marker in (
            "  ● quote | ctx: x | y",
            "  ⎿ output | ctx: x | y",
            "  ❯ draft | ctx: x | y",
            "  › draft | ctx: x | y",
        ):
            with self.subTest(marker=marker):
                historical = capture.replace(footer, marker, 1)
                _, hits = self._scan(historical)
                self.assertEqual([], hits)


if __name__ == "__main__":
    import unittest

    unittest.main()
