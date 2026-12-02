#!/usr/bin/env python3
"""Fold 42: Claude Code's live wall layout is current account evidence."""

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from tests.test_subswitchd_unit import FakeSchedulerClock, SubswitchdTestCase


FIXTURE_ROOT = Path(__file__).resolve().parent / "fixtures" / "live-walls"
FIXTURES = (
    "wall-sample-media-1-0.txt",
    "wall-shell-152002-0-0.txt",
)


class ClaudeLiveWallLayoutTests(SubswitchdTestCase):
    NOW = datetime(2026, 9, 3, 19, 10, tzinfo=timezone.utc).timestamp()
    RESET = datetime(2026, 9, 3, 19, 20, tzinfo=timezone.utc).timestamp()
    HOME = "/home/fixture/.claude-5"
    PEER = "/home/fixture/.claude-4"
    PANE = "%wall"

    @staticmethod
    def _fixture(name):
        return (FIXTURE_ROOT / name).read_text(encoding="utf-8")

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

    def test_each_live_capture_is_one_current_session_wall(self):
        for name in FIXTURES:
            with self.subTest(fixture=name):
                state, hits = self._scan(self._fixture(name))
                self.assertEqual(1, len(hits))
                self.assertEqual("session", hits[0]["wallKind"])
                self.assertEqual(self.RESET, hits[0]["resetsAt"])

                snapshot = self.daemon.apply_claude_wall_hits(
                    self._snapshot(),
                    hits,
                    {"homes": [self.HOME, self.PEER]},
                    state,
                    self.NOW,
                )
                self.assertTrue(snapshot.accounts[0].limit_observed)
                self.assertIn(
                    self.HOME, state["providers"]["claude"]["walled"],
                )
                self.assertEqual(
                    1, state["operationalCounters"]["claude_wall_hits"],
                )
                result = self.daemon.evaluate(
                    snapshot,
                    self.daemon.policy_state(state["providers"]["claude"]),
                    self.daemon.PolicyConfig(harvest_enabled=False),
                    self.NOW,
                )
                self.daemon.update_claude_wall_gauge(
                    state, result.next_state, self.NOW,
                )
                self.assertEqual(
                    1,
                    state["operationalCounters"][
                        "claude_walled_accounts_now"
                    ],
                )

                for _ in range(2):
                    self.daemon.evaluate_wall_incidents(
                        state, hits, [], self.NOW, self.log, False,
                        hostname="internal-workflow",
                    )
                incidents = [
                    incident
                    for incident in state["incidents"].values()
                    if incident.get("kind") == "walled-account"
                ]
                self.assertEqual(1, len(incidents))
                self.assertEqual("open", incidents[0]["status"])

    def test_drafted_prompt_is_idle_but_a_later_completed_turn_is_history(self):
        billing = self._fixture("wall-sample-project-0-0.txt")
        drafted = billing.split("❯ Write tests for the sample CSV parser.\n", 1)[0]
        self.assertIsNotNone(self.daemon._claude_wall_match(drafted))
        self.assertIsNone(self.daemon._claude_wall_match(billing))

        historical = (
            "❯ continue\n"
            "  ⎿  You've hit your session limit · resets 9:20pm "
            "(Europe/Berlin)\n"
            "     /usage-credits to finish what you’re working on.\n\n"
            "✻ Worked for 0s · done 9:06 PM\n\n"
            "❯ explain this\n"
            "● This later assistant output proves the turn completed.\n\n"
            "✻ Worked for 1s · done 9:07 PM\n"
            "──────────────────────────────────────── pane ─\n"
            "❯\n"
            "────────────────────────────────────────────────\n"
            "  Fable 5.1 | ctx: 1.0k/1000.0k (1%) | master\n"
            "  ⏵⏵ bypass permissions on · ← for agents\n"
        )
        _, hits = self._scan(historical)
        self.assertEqual([], hits)

    def test_tree_prefix_forms_remain_canonical(self):
        for prefix in ("└ ", "╰ ", "⎿ ", "│ ", "├ "):
            with self.subTest(prefix=prefix):
                capture = (
                    "%sYou've hit your session limit · resets 9:20pm "
                    "(Europe/Berlin)\n"
                    "%s/usage-credits to finish what you're working on.\n"
                    "❯\n"
                ) % (prefix, prefix)
                match = self.daemon._claude_wall_match(capture)
                self.assertIsNotNone(match)
                self.assertEqual(
                    "you've hit your session limit · resets 9:20pm "
                    "(europe/berlin)",
                    self.daemon.canonical_banner_text(match.banner),
                )

    def test_live_layout_is_shared_by_stuck_and_resume_guards(self):
        capture = self._fixture("wall-sample-media-1-0.txt")
        state, hits = self._scan(capture)
        self.assertTrue(self.daemon._claude_resume_readiness(
            capture, "", False, None, "", {},
        ).idle)
        inventory = [{**hits[0], "provider": "claude"}]
        self.assertEqual([], self.daemon.evaluate_stuck_panes(
            {}, state, inventory, self.NOW, self.log, False,
        ))
        stuck = self.daemon.evaluate_stuck_panes(
            {}, state, inventory, self.NOW + 600.0, self.log, False,
        )
        self.assertEqual(1, len(stuck))
        self.assertEqual(self.PANE, stuck[0]["pane"])

    def test_identical_live_banner_across_five_ticks_counts_as_one_hit(self):
        state = self.daemon.default_state()
        capture = self._fixture("wall-sample-media-1-0.txt")
        fingerprints = set()
        for offset in range(5):
            state, hits = self._scan(capture, state, self.NOW + offset)
            self.assertEqual(1, len(hits))
            fingerprints.add(hits[0]["fingerprint"])
        self.assertEqual(1, len(fingerprints))
        self.assertEqual(
            1, state["operationalCounters"]["claude_wall_hits"],
        )

    def test_whole_tick_rotates_a_walled_active_home_to_healthy_peer(self):
        state = self.daemon.default_state()
        self.daemon.STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        self.daemon.STATE_PATH.write_text(json.dumps(state), encoding="utf-8")
        capture = self._fixture("wall-sample-media-1-0.txt")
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

        switches = [
            decision
            for decision in summary["decisions"]
            if decision.get("provider") == "claude"
            and decision.get("kind") == "switch"
        ]
        self.assertEqual([("1", "2")], [
            (decision["from_account_id"], decision["to_account_id"])
            for decision in switches
        ])
        self.assertEqual(
            "hard limit: observed usage-limit error", switches[0]["reason"],
        )
        self.assertEqual(
            [["cswap", "switch", "2", "--json", "--no-probe"]],
            switch_commands,
        )
        self.assertIn("switch provider=claude target=2", self.log.path.read_text())


class ClaudeObservedAtTombstoneRegressionTests(SubswitchdTestCase):
    HOME = "/claude/one"
    PANE = "%wall"
    OBSERVED_AT = 1_000.0
    TOMBSTONED_AT = 4_600.0
    CAPTURE = (
        "You've hit your session limit · resets 2:30 PM (Mars/Olympus)\n"
        "/usage-credits to finish what you're working on.\n"
        "❯\n"
    )

    def _tombstone(self):
        state = self.daemon.default_state()
        latch = {
            "accountId": "1",
            "observedAt": self.OBSERVED_AT,
            "reason": "provider-wall",
            "wallKind": "session",
            "wallStatus": (
                "You've hit your session limit · resets 2:30 PM "
                "(Mars/Olympus)"
            ),
        }
        state["providers"]["claude"]["walled"][self.HOME] = dict(latch)
        state["claudePanes"][self.PANE] = {
            "boundHome": self.HOME,
            "lastCaptureDigest": hashlib.sha256(
                self.CAPTURE.encode("utf-8")
            ).hexdigest(),
            "lastCaptureAt": self.TOMBSTONED_AT - 1.0,
        }
        self.daemon._silently_clear_claude_wall(
            state, self.HOME, latch, self.TOMBSTONED_AT, assumed=True,
        )
        return state

    def _scan(self, state, now, capture=None, history=100):
        listing = (
            "%s\t77\tclaude\t%d\tforge\twindow\t/work\t@1\t"
            "forge-shell forge\n"
        ) % (self.PANE, history)

        def command(arguments, **_kwargs):
            if arguments[1] == "list-panes":
                return 0, listing, ""
            if arguments[1] == "capture-pane":
                return 0, self.CAPTURE if capture is None else capture, ""
            return 0, "", ""

        info = {"home": self.HOME, "pids": ["77"], "claudePid": "77"}
        with patch.object(
            self.daemon, "run_command", side_effect=command,
        ), patch.object(
            self.daemon, "_pane_claude_info", return_value=info,
        ), patch.object(
            self.daemon, "claude_live_uuid", return_value=("", None),
        ):
            return self.daemon.scan_claude_panes(
                state, now, self.log, config={"homes": [self.HOME]},
            )

    def test_observed_at_only_tombstone_guards_later_real_scans(self):
        for replay_at in (
            self.TOMBSTONED_AT + 1.0,
            self.TOMBSTONED_AT + 60 * 60.0,
        ):
            with self.subTest(replay_at=replay_at):
                state = self._tombstone()
                tombstone = next(iter(state["wallHitTombstones"].values()))
                self.assertEqual(None, tombstone["consumed"][0]["fingerprint"])
                self.assertEqual([], self._scan(state, replay_at))

    def test_new_output_then_same_banner_after_tombstone_is_a_new_hit(self):
        state = self._tombstone()
        changed = (
            self.CAPTURE.rstrip()
            + "\n✻ Worked for 1s · done 2:31 PM\n"
            + "❯ continue\n"
            + "● New assistant output after the tombstone.\n"
            + self.CAPTURE
        )
        hits = self._scan(
            state, self.TOMBSTONED_AT + 1.0, changed, history=106,
        )
        self.assertEqual(1, len(hits))
        self.assertTrue(hits[0]["newOutputAfterTombstone"])


if __name__ == "__main__":
    import unittest

    unittest.main()
