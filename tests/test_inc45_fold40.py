#!/usr/bin/env python3
"""Fold 40: scanner-time tombstone guards and visible-identity retention."""

from unittest.mock import patch

from tests.test_subswitchd_unit import SubswitchdTestCase


class ClaudeWallHitTombstoneSafetyTests(SubswitchdTestCase):
    HOME = "/claude/one"
    PANE = "%wall"
    OBSERVED_AT = 1_000.0
    TOMBSTONED_AT = 4_600.0
    BANNER = "You've hit your session limit · resets 2:30 PM (Mars/Olympus)"
    CAPTURE = (
        BANNER
        + "\n/usage-credits to finish what you're working on.\n❯\n"
    )

    def _snapshot(self):
        reset = self.TOMBSTONED_AT + 86_400.0
        accounts = tuple(
            self.daemon.AccountSnapshot(
                account_id,
                (
                    self.daemon.Window(
                        "fiveHour", used, self.daemon.WindowKind.FIVE_HOUR, reset,
                    ),
                    self.daemon.Window(
                        "sevenDay", used, self.daemon.WindowKind.WEEKLY, reset,
                    ),
                ),
                self.TOMBSTONED_AT + 1.0,
                credential_usable=True,
            )
            for account_id, used in (("1", 10.0), ("2", 5.0))
        )
        return self.daemon.ProviderSnapshot("claude", "1", accounts)

    def _scan_returning_pane(self, state):
        listing = (
            "%s\t77\tclaude\t100\tforge\twindow\t/work\t@1\t"
            "forge-shell forge\n"
        ) % self.PANE

        def command(arguments, **_kwargs):
            if arguments[1] == "list-panes":
                return 0, listing, ""
            if arguments[1] == "capture-pane":
                return 0, self.CAPTURE, ""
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
                state,
                self.TOMBSTONED_AT,
                self.log,
                config={"homes": [self.HOME]},
            )

    def _record(self, state, index, tombstoned_at=None):
        banner = "You've hit your session limit · resets %d:30 PM (UTC)" % index
        fingerprint = "fingerprint-%d" % index
        observed_at = float(index)
        self.daemon._record_claude_wall_hit_tombstone(
            state,
            self.HOME,
            {
                "wallStatus": banner,
                "fingerprint": fingerprint,
                "observedAt": observed_at,
            },
            10_000.0 + index if tombstoned_at is None else tombstoned_at,
            "api-deadline",
        )
        key = self.daemon._claude_wall_hit_hash(
            self.HOME, banner, fingerprint, observed_at,
        )
        return key, banner, fingerprint

    def test_real_scanner_guards_returning_legacy_observation_only_banner(self):
        state = self.daemon.default_state()
        latch = {
            "accountId": "1",
            "observedAt": self.OBSERVED_AT,
            "reason": "provider-wall",
            "wallKind": "session",
            "wallStatus": self.BANNER,
        }
        state["providers"]["claude"]["walled"][self.HOME] = dict(latch)
        self.daemon._silently_clear_claude_wall(
            state,
            self.HOME,
            latch,
            self.TOMBSTONED_AT,
            assumed=True,
        )
        self.assertEqual({}, state["claudePanes"])

        hits = self._scan_returning_pane(state)
        overlaid = self.daemon.apply_claude_wall_hits(
            self._snapshot(),
            hits,
            {"homes": [self.HOME, "/claude/two"]},
            state,
            self.TOMBSTONED_AT,
        )
        result = self.daemon.evaluate(
            overlaid,
            self.daemon.policy_state(state["providers"]["claude"]),
            self.daemon.PolicyConfig(harvest_enabled=False),
            self.TOMBSTONED_AT,
        )

        self.assertEqual([], hits)
        self.assertFalse(overlaid.accounts[0].limit_observed)
        self.assertEqual({}, state["providers"]["claude"]["walled"])
        self.assertEqual([], [
            decision
            for decision in result.decisions
            if isinstance(decision, self.daemon.SwitchDecision)
        ])

    def test_cap_preserves_visible_fingerprint_and_drops_oldest_nonvisible(self):
        state = self.daemon.default_state()
        visible_key, visible_banner, visible_fingerprint = self._record(state, 0)
        state["claudePanes"][self.PANE] = {
            "boundHome": self.HOME,
            "wallFingerprint": visible_fingerprint,
            "wallStatus": visible_banner,
        }
        oldest_nonvisible_key = None
        for index in range(1, 65):
            key, _banner, _fingerprint = self._record(state, index)
            if index == 1:
                oldest_nonvisible_key = key

        self.assertEqual(64, len(state["wallHitTombstones"]))
        self.assertIn(visible_key, state["wallHitTombstones"])
        self.assertNotIn(oldest_nonvisible_key, state["wallHitTombstones"])
        self.assertEqual(
            1, state["operationalCounters"]["wall_hit_tombstones_dropped"],
        )

    def test_all_visible_banners_exceed_cap_without_dropping_proof(self):
        state = self.daemon.default_state()
        keys = []
        for index in range(65):
            banner = "You've hit your session limit · resets %d:30 PM (UTC)" % index
            state["claudePanes"]["%%visible-%d" % index] = {
                "boundHome": self.HOME,
                "wallStatus": banner,
            }
            key, banner, _fingerprint = self._record(state, index)
            keys.append(key)

        self.assertEqual(65, len(state["wallHitTombstones"]))
        self.assertTrue(all(key in state["wallHitTombstones"] for key in keys))
        self.assertEqual(
            0, state["operationalCounters"]["wall_hit_tombstones_dropped"],
        )
        self.assertEqual(
            1, state["operationalCounters"]["wall_hit_tombstones_over_cap"],
        )


if __name__ == "__main__":
    import unittest

    unittest.main()
