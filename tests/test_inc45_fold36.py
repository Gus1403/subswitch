#!/usr/bin/env python3
"""Fold 36: each Claude product-wall hit is durable one-shot evidence."""

import hashlib
from unittest.mock import patch

from tests.test_subswitchd_unit import SubswitchdTestCase


class ClaudeWallHitTombstoneTests(SubswitchdTestCase):
    NOW = 1_000.0
    HOME = "/claude/one"
    PANE = "%wall"

    def _snapshot(self, observed_at=None):
        return self.daemon.ProviderSnapshot(
            "claude", "1", (self.daemon.AccountSnapshot(
                "1", (
                    self.daemon.Window(
                        "fiveHour", 10.0, self.daemon.WindowKind.FIVE_HOUR,
                        4_600.0,
                    ),
                    self.daemon.Window(
                        "sevenDay", 10.0, self.daemon.WindowKind.WEEKLY,
                        self.NOW + 7 * 24 * 60 * 60,
                    ),
                ),
                self.NOW if observed_at is None else observed_at,
            ),),
        )

    def _scanner(self, state, kind, now, reset_clock="2:30 PM"):
        banner = {
            "session": (
                "You've hit your session limit · resets %s "
                "(Mars/Olympus)"
                % reset_clock
            ),
            "usage": (
                "You've hit your usage limit · resets %s "
                "(Mars/Olympus)"
                % reset_clock
            ),
            "fable": (
                "You've hit your Fable 4 limit · resets %s "
                "(Mars/Olympus)"
                % reset_clock
            ),
        }[kind]
        capture = "%s\n/usage-credits to finish what you're working on.\n❯\n" % banner
        listing = (
            "%s\t77\tclaude\t100\tforge\twindow\t/work\t@1\t"
            "forge-shell forge\n" % self.PANE
        )

        def command(arguments, **_kwargs):
            if arguments[1] == "list-panes":
                return 0, listing, ""
            if arguments[1] == "capture-pane":
                return 0, capture, ""
            return 0, "", ""

        info = {"home": self.HOME, "pids": ["77"], "claudePid": "77"}
        with patch.object(self.daemon, "run_command", side_effect=command), patch.object(
            self.daemon, "_pane_claude_info", return_value=info,
        ), patch.object(self.daemon, "claude_live_uuid", return_value=("", None)):
            return self.daemon.scan_claude_panes(
                state, now, self.log, config={"homes": [self.HOME]},
            )

    def test_matching_api_deadline_tombstones_identical_visible_hit(self):
        state = self.daemon.default_state()
        config = {"homes": [self.HOME]}

        initial_hits = self._scanner(state, "session", self.NOW)
        initial = self.daemon.apply_claude_wall_hits(
            self._snapshot(), initial_hits, config, state, self.NOW,
        )
        first = self.daemon.evaluate(
            initial, self.daemon.policy_state(state["providers"]["claude"]),
            self.daemon.PolicyConfig(harvest_enabled=False), self.NOW,
        )
        state["providers"]["claude"] = self.daemon.dataclasses.asdict(
            first.next_state
        )
        self.daemon.evaluate_wall_incidents(
            state, initial_hits, [], self.NOW, self.log, False,
        )
        iid = self.daemon.incident_id(
            "claude", self.HOME, "walled-account",
        )

        repeated_hits = self._scanner(state, "session", self.NOW + 1.0)
        filled = self.daemon.apply_claude_wall_hits(
            self._snapshot(self.NOW + 1.0), repeated_hits, config, state,
            self.NOW + 1.0,
        )
        filled_result = self.daemon.evaluate(
            filled, self.daemon.policy_state(state["providers"]["claude"]),
            self.daemon.PolicyConfig(harvest_enabled=False), self.NOW + 1.0,
        )
        state["providers"]["claude"] = self.daemon.dataclasses.asdict(
            filled_result.next_state
        )
        self.assertEqual(
            4_600.0,
            state["providers"]["claude"]["walled"][self.HOME]["resetAt"],
        )
        self.assertEqual(
            4_600.0, state["claudePanes"][self.PANE]["wallExpiresAt"],
        )

        deadline_hits = self._scanner(state, "session", 4_600.0)
        self.assertEqual([], deadline_hits)
        expired = self.daemon.apply_claude_wall_hits(
            self._snapshot(4_600.0), deadline_hits, config, state, 4_600.0,
        )
        expired_result = self.daemon.evaluate(
            expired, self.daemon.policy_state(state["providers"]["claude"]),
            self.daemon.PolicyConfig(harvest_enabled=False), 4_600.0,
        )
        state["providers"]["claude"] = self.daemon.dataclasses.asdict(
            expired_result.next_state
        )
        self.daemon.evaluate_wall_incidents(
            state, deadline_hits, [], 4_600.0, self.log, False,
        )
        self.daemon.update_claude_wall_gauge(
            state, expired_result.next_state, 4_600.0,
        )

        self.assertEqual({}, expired_result.next_state.exhausted)
        self.assertEqual({}, expired_result.next_state.walled)
        self.assertEqual(
            0, state["operationalCounters"]["claude_walled_accounts_now"],
        )
        self.assertEqual("resolved", state["incidents"][iid]["status"])
        self.assertEqual([], self._scanner(state, "session", 4_601.0))
        repeated = self.daemon.apply_claude_wall_hits(
            self._snapshot(4_601.0), [], config, state, 4_601.0,
        )
        self.assertFalse(repeated.accounts[0].limit_observed)
        self.assertEqual({}, state["providers"]["claude"]["walled"])
        self.assertEqual(
            1,
            len(self._scanner(
                state, "session", 4_602.0, reset_clock="3:30 PM",
            )),
        )

    def test_legacy_visible_hit_is_bound_once_and_expires_from_original_hit(self):
        cases = (
            ("session", 5 * 60 * 60.0),
            ("usage", 7 * 24 * 60 * 60.0),
            ("fable", 7 * 24 * 60 * 60.0),
        )
        for kind, cap in cases:
            with self.subTest(kind=kind):
                state = self.daemon.default_state()
                state["providers"]["claude"]["walled"][self.HOME] = {
                    "accountId": "1", "observedAt": self.NOW,
                    "resetAt": None, "reason": "provider-wall",
                }
                state["providers"]["claude"]["exhausted"]["1"] = {
                    "observedAt": self.NOW, "reason": "provider-wall",
                }
                config = {"homes": [self.HOME]}

                visible = self._scanner(state, kind, self.NOW + 1.0)
                self.assertEqual(1, len(visible))
                self.assertEqual(
                    self.NOW,
                    state["providers"]["claude"]["walled"][self.HOME]["observedAt"],
                )
                self.assertEqual(
                    visible[0]["fingerprint"],
                    state["providers"]["claude"]["walled"][self.HOME]["fingerprint"],
                )
                overlaid = self.daemon.apply_claude_wall_hits(
                    self._snapshot(), visible, config, state, self.NOW + 1.0,
                )
                latched = self.daemon.evaluate(
                    overlaid,
                    self.daemon.policy_state(state["providers"]["claude"]),
                    self.daemon.PolicyConfig(harvest_enabled=False),
                    self.NOW + 1.0,
                )
                state["providers"]["claude"] = self.daemon.dataclasses.asdict(
                    latched.next_state
                )

                cap_at = self.NOW + cap
                self.assertEqual([], self._scanner(state, kind, cap_at))
                cleared = self.daemon.apply_claude_wall_hits(
                    self._snapshot(), [], config, state, cap_at,
                )
                cleared_result = self.daemon.evaluate(
                    cleared,
                    self.daemon.policy_state(state["providers"]["claude"]),
                    self.daemon.PolicyConfig(harvest_enabled=False), cap_at,
                )
                state["providers"]["claude"] = self.daemon.dataclasses.asdict(
                    cleared_result.next_state
                )
                self.assertEqual({}, cleared_result.next_state.exhausted)
                self.assertEqual({}, cleared_result.next_state.walled)
                self.assertEqual([], self._scanner(state, kind, cap_at + 1.0))
                self.daemon.apply_claude_wall_hits(
                    self._snapshot(), [], config, state, cap_at + 1.0,
                )
                self.assertEqual(1, sum(
                    event["type"] == "assumed-reset"
                    for event in state["operationalEvents"]
                ))

    def test_legacy_hit_uses_durable_tombstone_after_bound_pane_disappears(self):
        state = self.daemon.default_state()
        state["providers"]["claude"]["walled"][self.HOME] = {
            "accountId": "1", "observedAt": self.NOW,
            "resetAt": None, "reason": "provider-wall",
        }
        state["providers"]["claude"]["exhausted"]["1"] = {
            "observedAt": self.NOW, "reason": "provider-wall",
        }
        config = {"homes": [self.HOME]}

        visible = self._scanner(state, "session", self.NOW + 1.0)
        bound = self.daemon.apply_claude_wall_hits(
            self._snapshot(), visible, config, state, self.NOW + 1.0,
        )
        latched = self.daemon.evaluate(
            bound, self.daemon.policy_state(state["providers"]["claude"]),
            self.daemon.PolicyConfig(harvest_enabled=False), self.NOW + 1.0,
        )
        state["providers"]["claude"] = self.daemon.dataclasses.asdict(
            latched.next_state
        )
        fingerprint = visible[0]["fingerprint"]
        wall_status = visible[0]["wallStatus"]
        del state["claudePanes"][self.PANE]

        cap_at = self.NOW + 5 * 60 * 60.0
        cleared = self.daemon.apply_claude_wall_hits(
            self._snapshot(), [], config, state, cap_at,
        )
        self.assertFalse(cleared.accounts[0].limit_observed)
        self.assertEqual(
            {
                "tombstonedAt": cap_at,
                "reason": "kind-cap",
                "consumed": [{
                    "fingerprint": fingerprint,
                    "observedAt": self.NOW,
                }],
            },
            next(iter(state["wallHitTombstones"].values())),
        )
        expected_hash = self.daemon._claude_wall_hit_hash(
            self.HOME, wall_status, fingerprint,
        )
        self.assertIn(expected_hash, state["wallHitTombstones"])
        self.assertEqual([], self._scanner(state, "session", cap_at + 1.0))
        self.assertEqual([], self._scanner(state, "session", cap_at + 2.0))
        self.assertFalse(any(
            pane.startswith("wall-tombstone:")
            for pane in state["claudePanes"]
        ))

        replayed = self.daemon.apply_claude_wall_hits(
            self._snapshot(), visible, config, state, cap_at + 3.0,
        )
        self.assertFalse(replayed.accounts[0].limit_observed)
        self.assertEqual({}, state["providers"]["claude"]["walled"])
        self.assertEqual(1, sum(
            event["type"] == "assumed-reset"
            for event in state["operationalEvents"]
        ))


if __name__ == "__main__":
    import unittest

    unittest.main()
