#!/usr/bin/env python3
"""Fold 35: a Claude product-wall latch owns its reset and recovery proof."""

import hashlib
from unittest.mock import patch

from tests.test_subswitchd_unit import SubswitchdTestCase


class ClaudeWallLatchOwnershipTests(SubswitchdTestCase):
    NOW = 1_000.0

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
                        2_600.0,
                    ),
                    self.daemon.Window(
                        "scoped:Fable", 10.0, self.daemon.WindowKind.WEEKLY,
                        3_600.0,
                    ),
                ),
                self.NOW if observed_at is None else observed_at,
            ),),
        )

    def _hit(self, reset_at=None, kind="session"):
        capture = "You've hit your %s limit" % kind
        return {
            "pane": "%wall", "home": "/claude/one", "fingerprint": "wall-1",
            "screenCapture": capture,
            "captureDigest": hashlib.sha256(capture.encode()).hexdigest(),
            "resetsAt": reset_at, "wallKind": kind, "scannedAt": self.NOW,
        }

    def test_unknown_banner_reset_stays_null_until_a_newer_matching_window(self):
        config = {"homes": ["/claude/one"]}
        for kind, expected in (("session", 4_600.0), ("usage", 2_600.0),
                               ("fable", 3_600.0)):
            with self.subTest(kind=kind):
                state = self.daemon.default_state()
                initial = self.daemon.apply_claude_wall_hits(
                    self._snapshot(), [self._hit(kind=kind)], config, state,
                )
                first = self.daemon.evaluate(
                    initial, self.daemon.policy_state(state["providers"]["claude"]),
                    self.daemon.PolicyConfig(harvest_enabled=False), self.NOW,
                )
                self.assertIsNone(first.next_state.exhausted["1"].get("resetAt"))
                self.assertIsNone(
                    state["providers"]["claude"]["walled"]["/claude/one"]["resetAt"]
                )

                newer = self.daemon.apply_claude_wall_hits(
                    self._snapshot(self.NOW + 1.0), [self._hit(kind=kind)], config, state,
                )
                second = self.daemon.evaluate(
                    newer, first.next_state,
                    self.daemon.PolicyConfig(harvest_enabled=False), self.NOW + 1.0,
                )
                self.assertEqual(expected, second.next_state.exhausted["1"]["resetAt"])
                self.assertEqual(
                    expected,
                    state["providers"]["claude"]["walled"]["/claude/one"]["resetAt"],
                )

    def test_provider_level_claude_wall_never_borrows_a_universal_api_reset(self):
        result = self.daemon.evaluate(
            self.daemon.dataclasses.replace(
                self._snapshot(), hard_limit_observed=True,
            ),
            self.daemon.PolicyState(),
            self.daemon.PolicyConfig(harvest_enabled=False),
            self.NOW,
        )
        self.assertIsNone(result.next_state.exhausted["1"].get("resetAt"))

    def test_fresh_api_and_changed_panes_do_not_clear_without_exact_progress(self):
        state = self.daemon.default_state()
        config = {"homes": ["/claude/one"]}
        snapshot = self.daemon.apply_claude_wall_hits(
            self._snapshot(), [self._hit()], config, state,
        )
        result = self.daemon.evaluate(
            snapshot, self.daemon.policy_state(state["providers"]["claude"]),
            self.daemon.PolicyConfig(harvest_enabled=False), self.NOW,
        )
        state["providers"]["claude"] = self.daemon.dataclasses.asdict(result.next_state)
        self.daemon.evaluate_wall_incidents(
            state, [self._hit()], [], self.NOW, self.log, False,
        )
        iid = self.daemon.incident_id("claude", "/claude/one", "walled-account")

        # A newer matching API deadline may fill resetAt, but cannot itself
        # resolve an account/product-wall latch.
        self.daemon.apply_claude_wall_hits(
            self._snapshot(self.NOW + 1.0), [], config, state,
        )
        self.assertIn("/claude/one", state["providers"]["claude"]["walled"])
        self.assertIn("1", state["providers"]["claude"]["exhausted"])
        self.assertEqual("open", state["incidents"][iid]["status"])

        listing = "%wall\t77\tclaude\t100\tforge\twindow\t/work\t@1\tforge-shell forge\n"
        healthy = "Claude is ready\n❯\n"

        def command(arguments, **_kwargs):
            if arguments[1] == "list-panes":
                return 0, listing, ""
            if arguments[1] == "capture-pane":
                return 0, healthy, ""
            return 0, "", ""

        info = {"home": "/claude/one", "pids": ["77"], "claudePid": "77"}
        with patch.object(self.daemon, "run_command", side_effect=command), patch.object(
            self.daemon, "_pane_claude_info", return_value=info
        ), patch.object(self.daemon, "claude_live_uuid", return_value=("", None)):
            self.assertEqual([], self.daemon.scan_claude_panes(
                state, self.NOW + 2.0, self.log, config=config,
            ))
            self.daemon.apply_claude_wall_hits(
                self._snapshot(self.NOW + 2.0), [], config, state, self.NOW + 2.0,
            )
            self.assertIn("/claude/one", state["providers"]["claude"]["walled"])
            self.assertEqual([], self.daemon.scan_claude_panes(
                state, self.NOW + 3.0, self.log, config=config,
            ))
        self.daemon.apply_claude_wall_hits(
            self._snapshot(self.NOW + 3.0), [], config, state, self.NOW + 3.0,
        )
        # Screen changes alone can be a draft or re-rendered history; neither
        # supplies the later real answer or verified usage needed for clearance.
        self.assertIn("/claude/one", state["providers"]["claude"]["walled"])
        self.assertIn("1", state["providers"]["claude"]["exhausted"])
        self.assertEqual("open", state["incidents"][iid]["status"])

    def test_two_changed_samples_from_another_pane_do_not_clear_wall_without_answer(self):
        state = self.daemon.default_state()
        config = {"homes": ["/claude/one"]}
        initial = self.daemon.apply_claude_wall_hits(
            self._snapshot(), [self._hit()], config, state,
        )
        first = self.daemon.evaluate(
            initial, self.daemon.policy_state(state["providers"]["claude"]),
            self.daemon.PolicyConfig(harvest_enabled=False), self.NOW,
        )
        state["providers"]["claude"] = self.daemon.dataclasses.asdict(first.next_state)
        baseline = hashlib.sha256(b"working\n").hexdigest()
        state["claudePanes"]["%healthy"] = {
            "boundHome": "/claude/one",
            "lastCaptureDigest": baseline,
            "lastCaptureAt": self.NOW,
        }
        listing = "%healthy\t88\tclaude\t101\tforge\twindow\t/work\t@2\tforge-shell forge\n"
        healthy = "Completed new work\n❯\n"

        def command(arguments, **_kwargs):
            if arguments[1] == "list-panes":
                return 0, listing, ""
            if arguments[1] == "capture-pane":
                return 0, healthy, ""
            return 0, "", ""

        info = {"home": "/claude/one", "pids": ["88"], "claudePid": "88"}
        with patch.object(self.daemon, "run_command", side_effect=command), patch.object(
            self.daemon, "_pane_claude_info", return_value=info,
        ), patch.object(self.daemon, "claude_live_uuid", return_value=("", None)):
            for sample_at in (self.NOW + 1.0, self.NOW + 2.0):
                self.assertEqual([], self.daemon.scan_claude_panes(
                    state, sample_at, self.log, config=config,
                ))
        self.daemon.apply_claude_wall_hits(
            self._snapshot(), [], config, state, self.NOW + 2.0,
        )
        self.assertIn("/claude/one", state["providers"]["claude"]["walled"])
        self.assertIn("1", state["providers"]["claude"]["exhausted"])
        self.daemon.update_claude_wall_gauge(
            state, self.daemon.policy_state(state["providers"]["claude"]),
            self.NOW + 2.0,
        )
        self.assertEqual(1, state["operationalCounters"]["claude_walled_accounts_now"])
        self.daemon.update_claude_wall_gauge(
            state, self.daemon.policy_state(state["providers"]["claude"]),
            self.NOW + 3.0,
        )
        self.assertEqual(1, state["operationalCounters"]["claude_walled_accounts_now"])

    def test_matching_api_reset_propagates_to_account_latch_and_expires_through_policy(self):
        state = self.daemon.default_state()
        config = {"homes": ["/claude/one"]}
        initial = self.daemon.apply_claude_wall_hits(
            self._snapshot(), [self._hit()], config, state,
        )
        first = self.daemon.evaluate(
            initial, self.daemon.policy_state(state["providers"]["claude"]),
            self.daemon.PolicyConfig(harvest_enabled=False), self.NOW,
        )
        state["providers"]["claude"] = self.daemon.dataclasses.asdict(first.next_state)
        self.daemon.apply_claude_wall_hits(
            self._snapshot(self.NOW + 1.0), [], config, state,
        )
        self.assertEqual(4_600.0, state["providers"]["claude"]["exhausted"]["1"]["resetAt"])
        before_reset = self.daemon.evaluate(
            self._snapshot(self.NOW + 1.0),
            self.daemon.policy_state(state["providers"]["claude"]),
            self.daemon.PolicyConfig(harvest_enabled=False), self.NOW + 1.0,
        )
        expired = self.daemon.evaluate(
            self._snapshot(4_600.0), before_reset.next_state,
            self.daemon.PolicyConfig(harvest_enabled=False), 4_600.0,
        )
        self.assertEqual({}, expired.next_state.exhausted)
        self.assertEqual({}, expired.next_state.walled)

    def test_later_parsed_banner_on_another_bound_pane_replaces_unknown_reset(self):
        state = self.daemon.default_state()
        config = {"homes": ["/claude/one"]}
        self.daemon.apply_claude_wall_hits(
            self._snapshot(), [self._hit()], config, state,
        )
        parsed = self._hit(reset_at=9_000.0)
        parsed.update({"pane": "%replacement", "fingerprint": "wall-2", "scannedAt": self.NOW + 1.0})
        replacement = self.daemon.apply_claude_wall_hits(
            self._snapshot(), [parsed], config, state,
        )
        self.assertEqual(
            9_000.0,
            state["providers"]["claude"]["walled"]["/claude/one"]["resetAt"],
        )
        self.assertEqual(9_000.0, replacement.accounts[0].limit_resets_at)

    def test_unknown_wall_uses_a_kind_specific_bounded_assumed_reset(self):
        config = {"homes": ["/claude/one"]}
        cases = (("session", 5 * 60 * 60), ("usage", 7 * 24 * 60 * 60),
                 ("fable", 7 * 24 * 60 * 60))
        for kind, cap in cases:
            with self.subTest(kind=kind):
                state = self.daemon.default_state()
                self.daemon.apply_claude_wall_hits(
                    self._snapshot(), [self._hit(kind=kind)], config, state,
                )
                self.daemon.apply_claude_wall_hits(
                    self._snapshot(), [], config, state,
                    now=self.NOW + cap,
                )
                self.assertNotIn("/claude/one", state["providers"]["claude"]["walled"])
                self.assertIn(
                    "assumed-reset",
                    [event["type"] for event in state["operationalEvents"]],
                )

    def test_legacy_kindless_unknown_wall_gets_the_conservative_seven_day_cap(self):
        state = self.daemon.default_state()
        state["providers"]["claude"]["walled"]["/claude/one"] = {
            "accountId": "1", "observedAt": self.NOW,
            "resetAt": None, "reason": "provider-wall",
        }
        state["providers"]["claude"]["exhausted"]["1"] = {
            "observedAt": self.NOW, "reason": "provider-wall",
        }
        self.daemon.apply_claude_wall_hits(
            self._snapshot(), [], {"homes": ["/claude/one"]}, state,
            self.NOW + 7 * 24 * 60 * 60,
        )
        self.assertEqual({}, state["providers"]["claude"]["walled"])
        self.assertEqual({}, state["providers"]["claude"]["exhausted"])
        self.assertEqual(
            ["assumed-reset"],
            [event["type"] for event in state["operationalEvents"]],
        )

    def test_assumed_reset_consumes_the_same_stale_banner_without_relatching(self):
        state = self.daemon.default_state()
        config = {"homes": ["/claude/one"]}
        initial = self.daemon.apply_claude_wall_hits(
            self._snapshot(), [self._hit()], config, state,
        )
        first = self.daemon.evaluate(
            initial, self.daemon.policy_state(state["providers"]["claude"]),
            self.daemon.PolicyConfig(harvest_enabled=False), self.NOW,
        )
        state["providers"]["claude"] = self.daemon.dataclasses.asdict(first.next_state)
        cap_at = self.NOW + 5 * 60 * 60

        capped = self.daemon.apply_claude_wall_hits(
            self._snapshot(), [self._hit()], config, state, now=cap_at,
        )
        self.assertFalse(capped.accounts[0].limit_observed)
        after_cap = self.daemon.evaluate(
            capped, self.daemon.policy_state(state["providers"]["claude"]),
            self.daemon.PolicyConfig(harvest_enabled=False), cap_at,
        )
        self.assertEqual({}, after_cap.next_state.exhausted)
        self.assertEqual({}, after_cap.next_state.walled)
        self.assertEqual(1, sum(
            event["type"] == "assumed-reset" for event in state["operationalEvents"]
        ))

        repeated = self.daemon.apply_claude_wall_hits(
            self._snapshot(), [self._hit()], config, state, now=cap_at + 1.0,
        )
        self.assertFalse(repeated.accounts[0].limit_observed)
        after_repeat = self.daemon.evaluate(
            repeated, self.daemon.policy_state(state["providers"]["claude"]),
            self.daemon.PolicyConfig(harvest_enabled=False), cap_at + 1.0,
        )
        self.assertEqual({}, after_repeat.next_state.exhausted)
        self.assertEqual({}, after_repeat.next_state.walled)
        self.assertEqual(1, sum(
            event["type"] == "assumed-reset" for event in state["operationalEvents"]
        ))

    def test_capped_scanner_hit_cannot_reopen_the_silently_resolved_incident(self):
        state = self.daemon.default_state()
        config = {"homes": ["/claude/one"]}
        listing = "%wall\t77\tclaude\t100\tforge\twindow\t/work\t@1\tforge-shell forge\n"
        wall = (
            "You've hit your session limit · resets 2:30 PM (Mars/Olympus)\n"
            "/usage-credits to finish what you're working on.\n❯\n"
        )

        def command(arguments, **_kwargs):
            if arguments[1] == "list-panes":
                return 0, listing, ""
            if arguments[1] == "capture-pane":
                return 0, wall, ""
            return 0, "", ""

        info = {"home": "/claude/one", "pids": ["77"], "claudePid": "77"}
        with patch.object(self.daemon, "run_command", side_effect=command), patch.object(
            self.daemon, "_pane_claude_info", return_value=info,
        ), patch.object(self.daemon, "claude_live_uuid", return_value=("", None)):
            hits = self.daemon.scan_claude_panes(
                state, self.NOW, self.log, config=config,
            )
            self.assertEqual(1, len(hits))
            initial = self.daemon.apply_claude_wall_hits(
                self._snapshot(), hits, config, state, self.NOW,
            )
            first = self.daemon.evaluate(
                initial, self.daemon.policy_state(state["providers"]["claude"]),
                self.daemon.PolicyConfig(harvest_enabled=False), self.NOW,
            )
            state["providers"]["claude"] = self.daemon.dataclasses.asdict(first.next_state)
            self.daemon.evaluate_wall_incidents(
                state, hits, [], self.NOW, self.log, False,
            )
            iid = self.daemon.incident_id(
                "claude", "/claude/one", "walled-account",
            )
            self.assertEqual("open", state["incidents"][iid]["status"])

            cap_at = self.NOW + 5 * 60 * 60
            capped_hits = self.daemon.scan_claude_panes(
                state, cap_at, self.log, config=config,
            )
            self.assertEqual([], capped_hits)
            capped = self.daemon.apply_claude_wall_hits(
                self._snapshot(), capped_hits, config, state, cap_at,
            )
            after_cap = self.daemon.evaluate(
                capped, self.daemon.policy_state(state["providers"]["claude"]),
                self.daemon.PolicyConfig(harvest_enabled=False), cap_at,
            )
            state["providers"]["claude"] = self.daemon.dataclasses.asdict(
                after_cap.next_state
            )
            self.daemon.evaluate_wall_incidents(
                state, capped_hits, [], cap_at, self.log, False,
            )
            self.assertEqual("resolved", state["incidents"][iid]["status"])
            self.assertEqual([], self.daemon.scan_claude_panes(
                state, cap_at + 1.0, self.log, config=config,
            ))
