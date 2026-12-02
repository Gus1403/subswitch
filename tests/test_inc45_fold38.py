#!/usr/bin/env python3
"""Fold 38: durable Claude wall-hit tombstones and complete fleet evidence."""

import json
from pathlib import Path
from unittest.mock import patch

from tests.test_subswitchd_unit import FakeSchedulerClock, SubswitchdTestCase


FIXTURE = (
    Path(__file__).resolve().parent
    / "fixtures"
    / "claude-idle-five-hour-usage.json"
)


class ClaudeWallHitDurabilityTests(SubswitchdTestCase):
    NOW = 1_000.0
    TOMBSTONED_AT = 4_600.0
    HOME = "/claude/one"
    PANE = "%wall"
    HISTORY = 100

    def _capture(self, reset_clock="2:30 PM"):
        return (
            "You've hit your session limit · resets %s (Mars/Olympus)\n"
            "/usage-credits to finish what you're working on.\n"
            "❯\n"
        ) % reset_clock

    def _scan(self, state, now, mode="active", reset_clock="2:30 PM"):
        capture = self._capture(reset_clock)
        listing = (
            "%s\t77\tclaude\t%d\tforge\twindow\t/work\t@1\t"
            "forge-shell forge\n"
        ) % (self.PANE, self.HISTORY)

        def command(arguments, **_kwargs):
            if arguments[1] == "list-panes":
                if mode == "no-server":
                    return 1, "", "no server running on /tmp/tmux"
                return 0, listing if mode == "active" else "", ""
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

    def _tombstone(self, state=None):
        state = state or self.daemon.default_state()
        capture = self._capture()
        fingerprint = self.daemon.claude_limit_fingerprint(
            capture, self.HISTORY, self.NOW,
        )
        banner = "You've hit your session limit · resets 2:30 PM (Mars/Olympus)"
        latch = {
            "accountId": "1",
            "observedAt": self.NOW,
            "resetAt": self.TOMBSTONED_AT,
            "resetSource": "api",
            "reason": "provider-wall",
            "fingerprint": fingerprint,
            "wallKind": "session",
            "wallStatus": banner,
        }
        state["providers"]["claude"]["walled"][self.HOME] = dict(latch)
        state["providers"]["claude"]["exhausted"]["1"] = {
            "observedAt": self.NOW, "reason": "provider-wall",
        }
        state["claudePanes"][self.PANE] = {
            "boundHome": self.HOME,
            "wallHome": self.HOME,
            "wallAccountId": "1",
            "wallFingerprint": fingerprint,
            "wallKind": "session",
            "wallStatus": banner,
            "wallHitAt": self.NOW,
            "wallExpiresAt": self.TOMBSTONED_AT,
        }
        self.daemon._silently_clear_claude_wall(
            state, self.HOME, latch, self.TOMBSTONED_AT,
            reset_expired=True,
        )
        return state

    def _assert_durable_schema(self, state):
        self.assertEqual(1, len(state["wallHitTombstones"]))
        tombstone = next(iter(state["wallHitTombstones"].values()))
        self.assertEqual(
            {
                "tombstonedAt": self.TOMBSTONED_AT,
                "reason": "api-deadline",
                "consumed": [{
                    "fingerprint": self.daemon.claude_limit_fingerprint(
                        self._capture(), self.HISTORY, self.NOW,
                    ),
                    "observedAt": self.NOW,
                }],
            },
            tombstone,
        )
        pane = state["claudePanes"].get(self.PANE, {})
        self.assertNotIn("wallHitTombstone", pane)
        self.assertNotIn("expiredWallFingerprint", pane)

    def test_empty_pane_scan_cannot_resurrect_identical_banner(self):
        state = self._tombstone()
        self._assert_durable_schema(state)

        self.assertEqual([], self._scan(state, self.TOMBSTONED_AT + 1, "empty"))
        self.assertEqual({}, state["claudePanes"])
        self.assertEqual([], self._scan(state, self.TOMBSTONED_AT + 2))
        self.assertEqual({}, state["providers"]["claude"]["walled"])

    def test_no_tmux_server_cannot_resurrect_identical_banner(self):
        state = self._tombstone()

        self.assertEqual([], self._scan(state, self.TOMBSTONED_AT + 1, "no-server"))
        self.assertEqual({}, state["claudePanes"])
        self.assertEqual([], self._scan(state, self.TOMBSTONED_AT + 2))

    def test_restart_cannot_resurrect_identical_banner(self):
        state = self._tombstone()

        restored = self.daemon.merge_state(json.loads(json.dumps(state)))

        self._assert_durable_schema(restored)
        self.assertEqual([], self._scan(restored, self.TOMBSTONED_AT + 1))

    def test_control_write_tombstone_survives_collection_merge(self):
        collecting = self.daemon.default_state()
        control_write = self._tombstone()

        self.daemon.merge_control_owned_state(collecting, control_write)

        self._assert_durable_schema(collecting)
        self.assertEqual([], self._scan(collecting, self.TOMBSTONED_AT + 1))

    def test_changed_banner_after_tombstone_is_a_new_hit(self):
        state = self._tombstone()
        self._scan(state, self.TOMBSTONED_AT + 1, "empty")

        hits = self._scan(
            state, self.TOMBSTONED_AT + 2, reset_clock="3:30 PM",
        )

        self.assertEqual(1, len(hits))

    def test_tombstone_is_pruned_only_at_fourteen_days(self):
        state = self._tombstone()
        lifetime = 14 * 24 * 60 * 60

        self._scan(state, self.TOMBSTONED_AT + lifetime - 1, "empty")
        self.assertEqual(1, len(state["wallHitTombstones"]))

        self._scan(state, self.TOMBSTONED_AT + lifetime, "empty")
        self.assertEqual({}, state["wallHitTombstones"])

    def test_legacy_synthetic_pane_tombstone_migrates_on_load(self):
        fingerprint = self.daemon.claude_limit_fingerprint(
            self._capture(), self.HISTORY, self.NOW,
        )
        legacy = self.daemon.default_state()
        legacy["claudePanes"]["wall-tombstone:legacy"] = {
            "boundHome": self.HOME,
            "wallHitTombstone": {
                "fingerprint": fingerprint,
                "wallStatus": (
                    "You've hit your session limit · resets 2:30 PM "
                    "(Mars/Olympus)"
                ),
                "observedAt": self.NOW,
                "expiredAt": self.TOMBSTONED_AT,
            },
            "expiredWallFingerprint": fingerprint,
        }

        restored = self.daemon.merge_state(json.loads(json.dumps(legacy)))

        self.assertNotIn("wall-tombstone:legacy", restored["claudePanes"])
        self.assertEqual(1, len(restored["wallHitTombstones"]))
        self.assertEqual([], self._scan(restored, self.TOMBSTONED_AT + 1))


class ClaudeFleetCompletenessTests(SubswitchdTestCase):
    NOW = 1_788_438_000.0

    class Response:
        def __init__(self, payload):
            self.payload = json.dumps(payload).encode("utf-8")

        def read(self):
            return self.payload

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    def _state_with_open_fleet_incident(self):
        state = self.daemon.default_state()
        iid = self.daemon.incident_id("claude", "fleet", "fleet-unusable")
        state["claudeFleetUnusable"] = {"since": self.NOW - 600.0}
        state["incidents"][iid] = {
            "id": iid,
            "provider": "claude",
            "subject": "fleet",
            "kind": "fleet-unusable",
            "class": "unknown",
            "status": "open",
            "generation": 1,
            "openSent": True,
            "openedAt": self.NOW - 300.0,
            "updatedAt": self.NOW - 300.0,
        }
        return state, iid

    def test_one_unknown_account_keeps_fleet_unusable_incident_open(self):
        state, iid = self._state_with_open_fleet_incident()
        snapshot = self.daemon.ProviderSnapshot(
            "claude", "1", (self.daemon.AccountSnapshot(
                "1",
                (
                    self.daemon.Window(
                        "fiveHour", 0.0, self.daemon.WindowKind.FIVE_HOUR, None,
                    ),
                    self.daemon.Window(
                        "sevenDay", 0.0, self.daemon.WindowKind.WEEKLY, None,
                    ),
                ),
                self.NOW,
                reset_evidence_complete=False,
            ),),
        )

        with patch.object(self.daemon, "resolve_incident") as resolved:
            self.daemon.scan_unusable_claude_fleet(
                {"invisibleThresholdSeconds": 300}, state, snapshot,
                self.NOW, self.log, notifications_enabled=False,
            )

        resolved.assert_not_called()
        self.assertEqual("open", state["incidents"][iid]["status"])
        self.assertEqual(self.NOW - 600.0, state["claudeFleetUnusable"]["since"])

    def test_live_gus_complete_idle_payload_counts_as_usable(self):
        payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
        state, _iid = self._state_with_open_fleet_incident()
        with patch.object(
            self.daemon.urllib.request,
            "urlopen",
            return_value=self.Response(payload),
        ):
            windows = self.daemon._claude_direct_windows(
                "token", state, "4", self.NOW, {}, self.log,
                clock=FakeSchedulerClock(self.NOW, self.NOW),
            )
        snapshot = self.daemon.ProviderSnapshot(
            "claude", "4", (self.daemon.AccountSnapshot(
                "4", windows, self.NOW,
                reset_evidence_complete=self.daemon.usage_reset_evidence_complete(
                    windows
                ),
            ),),
        )

        with patch.object(self.daemon, "resolve_incident") as resolved:
            self.daemon.scan_unusable_claude_fleet(
                {"invisibleThresholdSeconds": 300}, state, snapshot,
                self.NOW, self.log, notifications_enabled=False,
            )

        self.assertTrue(snapshot.accounts[0].reset_evidence_complete)
        self.assertEqual({}, state["claudeFleetUnusable"])
        resolved.assert_called_once()


if __name__ == "__main__":
    import unittest

    unittest.main()
