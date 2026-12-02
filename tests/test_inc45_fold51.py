#!/usr/bin/env python3
"""Fold 51: an expiring access token is a refresh the daemon owes, not an outage.

Live on internal-workflow, 2026-09-03 23:11Z-23:20Z: the ACTIVE Claude home's access
token expired at 23:10Z with no session holding it open. The direct fallback
found no usable token, the home went INVISIBLE, `account-unusable` was
delivered at 23:16Z and the daemon rotated the pointer away -- four minutes
before a session refreshed the same home on its own. The six-hourly keepalive
timer is far coarser than a token's life, so the daemon now reserves ONE
single-home keepalive refresh through the fold-44 reservation machinery before
any unusable classification can start a clock on that home.
"""

import json
import time
from pathlib import Path
from unittest.mock import patch

from tests.test_inc45_fold48 import busy_capture
from tests.test_subswitchd_unit import REPO_ROOT, SubswitchdTestCase


class ClaudeExpiryRefreshTests(SubswitchdTestCase):
    NOW = 1_788_450_000.0
    THRESHOLD = 300.0

    def setUp(self):
        super().setUp()
        self.home = (Path(self.tempdir.name) / ".claude-2").resolve()
        self.home.mkdir()
        self.claude_config = {
            "enabled": True,
            "homes": [str(self.home)],
            "invisibleThresholdSeconds": self.THRESHOLD,
        }
        self.daemon.atomic_write(self.daemon.CONFIG_PATH, json.dumps({
            "notify": True,
            "claude": self.claude_config,
            "codex": {"enabled": False},
        }) + "\n")

    def _credentials(self, expires_in, refresh_token="refresh-token"):
        payload = {"claudeAiOauth": {
            "accessToken": "access-token",
            "expiresAt": int((self.NOW + expires_in) * 1000),
        }}
        if refresh_token is not None:
            payload["claudeAiOauth"]["refreshToken"] = refresh_token
        path = self.home / ".credentials.json"
        path.write_text(json.dumps(payload) + "\n", encoding="utf-8")
        path.chmod(0o600)
        return path

    def _unusable_snapshot(self):
        """The exact shape the live incident had: no windows, no observation."""

        return self.daemon.ProviderSnapshot("claude", "1", (
            self.daemon.AccountSnapshot("1", tuple(), None, error="no usable token"),
        ))

    def _request(self, state, now=None):
        return self.daemon.request_claude_expiry_refreshes(
            self.claude_config, state, self.NOW if now is None else now,
            self.log,
        )

    def _persist(self, state, at=None):
        """Write the state the way the locked tick does before it unlocks.

        The post-lock runner claims its reservation from DISK, so a reservation
        that never reached the state file is a reservation that never runs.
        """

        state["updatedAt"] = self.NOW if at is None else at
        self.daemon.atomic_write(
            self.daemon.STATE_PATH, json.dumps(state, indent=2) + "\n"
        )

    def _record(self, state):
        return (state.get("claudeKeepaliveRefreshes") or {}).get(str(self.home))

    def _iid(self):
        return self.daemon.incident_id("claude", "1", "account-unusable")

    # ------------------------------------------------------------ reservation

    def test_an_expired_token_with_a_refresh_token_reserves_one_refresh(self):
        self._credentials(-60.0)
        state = self.daemon.default_state()

        pending = self._request(state)

        self.assertEqual({"1"}, pending)
        self.assertEqual("reserved", self._record(state)["status"])
        self.assertEqual("token-expiry", self._record(state)["reason"])
        # Contract change (fold 52): reservations and executions are counted
        # separately, and this counter names the reservation.
        self.assertEqual(
            1,
            state["operationalCounters"]["claude_expiry_refreshes_reserved"],
        )

    def test_a_token_inside_preventive_margin_is_scheduled_early(self):
        self._credentials(self.daemon.CLAUDE_REFRESH_AHEAD_SECONDS - 1.0)
        state = self.daemon.default_state()

        self.assertEqual({"1"}, self._request(state))

    def test_a_healthy_token_reserves_nothing(self):
        self._credentials(self.daemon.CLAUDE_REFRESH_AHEAD_SECONDS + 60.0)
        state = self.daemon.default_state()

        self.assertEqual(set(), self._request(state))
        self.assertIsNone(self._record(state))
        # Contract change (fold 52): the reservation counter's new name.
        self.assertEqual(
            0,
            state["operationalCounters"]["claude_expiry_refreshes_reserved"],
        )

    def test_a_home_with_no_refresh_token_falls_through_to_the_normal_path(self):
        self._credentials(-60.0, refresh_token=None)
        state = self.daemon.default_state()

        self.assertEqual(set(), self._request(state))
        self.assertIsNone(self._record(state))

    def test_a_walled_home_can_refresh_its_expiring_access_token(self):
        self._credentials(-60.0)
        state = self.daemon.default_state()
        state["providers"]["claude"]["walled"][str(self.home)] = {
            "accountId": "1",
            "observedAt": self.NOW - 600.0,
            "resetAt": self.NOW + 3600.0,
            "reason": "provider-wall",
            "fingerprint": "wall",
            "wallKind": "session",
            "wallStatus": "You've hit your session limit · resets 9:30pm (UTC)",
        }

        # Quota refusal does not prove the OAuth refresh endpoint is blocked.
        self.assertEqual({"1"}, self._request(state))
        self.assertEqual("reserved", self._record(state)["status"])
        self.assertEqual(
            1,
            state["operationalCounters"]["claude_expiry_refreshes_reserved"],
        )

    def test_one_request_per_expiry_window_even_across_restarts(self):
        self._credentials(-60.0)
        state = self.daemon.default_state()
        self.assertEqual({"1"}, self._request(state))
        self._persist(state)

        def refreshed(*_args, **_kwargs):
            self._credentials(28800.0)
            return 0, "", ""

        with patch.object(self.daemon, "run_command", side_effect=refreshed):
            self.daemon.execute_pending_claude_keepalive_refreshes(
                state, self.log, self.NOW,
            )
        self.assertEqual("succeeded", self._record(state)["status"])

        # Same deadline, later tick: one expiry window earns one request.
        self.assertEqual(set(), self._request(state, self.NOW + 120.0))
        # Contract change (fold 52): the reservation counter's new name.
        self.assertEqual(
            1,
            state["operationalCounters"]["claude_expiry_refreshes_reserved"],
        )

        # And across a restart, because the record is durable state.
        state["updatedAt"] = self.NOW + 120.0
        self.daemon.atomic_write(
            self.daemon.STATE_PATH, json.dumps(state, indent=2) + "\n"
        )
        restarted = self.daemon.merge_state(
            self.daemon.load_json(self.daemon.STATE_PATH, {})
        )
        self.assertEqual(set(), self._request(restarted, self.NOW + 240.0))
        # Contract change (fold 52): the reservation counter's new name.
        self.assertEqual(
            1,
            restarted["operationalCounters"][
                "claude_expiry_refreshes_reserved"
            ],
        )

    # -------------------------------------------------------------- execution

    def test_the_reservation_is_executed_only_after_the_lock_is_released(self):
        self._credentials(-60.0)
        state = self.daemon.default_state()
        self._request(state)
        self._persist(state)
        calls = []

        def runner(arguments, **_kwargs):
            calls.append(list(arguments))
            probe = self.daemon.acquire_control_lock(timeout_seconds=0)
            self.assertIsNotNone(probe, "keepalive ran while the tick held the lock")
            self.daemon.release_control_lock(probe)
            self._credentials(3600.0)
            return 0, "", ""

        with patch.object(self.daemon, "run_command", side_effect=runner):
            self.daemon.execute_pending_claude_keepalive_refreshes(
                state, self.log, self.NOW,
            )

        self.assertEqual(
            [[str(REPO_ROOT / "bin" / "claude-keepalive"), str(self.home)]],
            calls,
        )
        persisted = self.daemon.merge_state(
            self.daemon.load_json(self.daemon.STATE_PATH, {})
        )
        self.assertEqual(
            "succeeded",
            persisted["claudeKeepaliveRefreshes"][str(self.home)]["status"],
        )

    def test_a_successful_refresh_leaves_the_home_healthy(self):
        self._credentials(-60.0)
        state = self.daemon.default_state()
        self._request(state)
        self._persist(state)
        def refreshed(*_args, **_kwargs):
            self._credentials(3600.0)
            return 0, "", ""

        with patch.object(self.daemon, "run_command", side_effect=refreshed):
            self.daemon.execute_pending_claude_keepalive_refreshes(
                state, self.log, self.NOW,
            )

        snapshot = self.daemon.ProviderSnapshot(
            "claude", "1", (self.daemon.AccountSnapshot("1"),)
        )
        healthy = self.daemon.apply_claude_keepalive_refresh_failures(
            snapshot, self.claude_config, state,
        )

        self.assertIsNone(healthy.accounts[0].probe_error)
        self.assertEqual({}, state["incidents"])

    def test_a_failed_refresh_becomes_auth_dead_evidence_on_the_next_tick(self):
        self._credentials(-60.0)
        state = self.daemon.default_state()
        self._request(state)
        self._persist(state)
        with patch.object(
            self.daemon, "run_command", return_value=(43, json.dumps({"status": "needs-login", "httpStatus": 401}), ""),
        ):
            self.daemon.execute_pending_claude_keepalive_refreshes(
                state, self.log,
            )
        self.assertEqual("needs-login", self._record(state)["status"])

        snapshot = self.daemon.apply_claude_keepalive_refresh_failures(
            self.daemon.ProviderSnapshot(
                "claude", "1", (self.daemon.AccountSnapshot("1"),)
            ),
            self.claude_config, state,
        )

        self.assertEqual("auth-401", snapshot.accounts[0].probe_error)
        self.assertEqual("evaluated", self._record(state)["status"])
        result = self.daemon.evaluate(
            snapshot, self.daemon.PolicyState(), self.daemon.PolicyConfig(),
            self.NOW + 60.0,
        )
        self.assertIn(
            "1", result.next_state.auth_dead_accounts.get("claude", {})
        )
        # The window is spent, so nothing reserves a second refresh and the
        # ordinary unusable path owns the home again.
        self.assertEqual(set(), self._request(state, self.NOW + 60.0))

    # --------------------------------------------------------- classification

    def _scan(self, state, now, pending):
        self.daemon.scan_invisible_claude_accounts(
            self.claude_config, state, self._unusable_snapshot(), now,
            self.log, True, refresh_pending_slots=pending,
        )

    def test_no_invisible_warning_or_incident_while_the_refresh_is_pending(self):
        self._credentials(-60.0)
        state = self.daemon.default_state()
        pending = self._request(state)

        # Contract change (fold 52): pendingness is time-bounded, so the gate
        # is asserted INSIDE the bound; fold 52 owns what happens past it.
        with patch.object(
            self.daemon, "notify",
            side_effect=AssertionError("pending refresh attempted delivery"),
        ):
            self._scan(state, self.NOW, pending)
            self._scan(
                state,
                self.NOW + self.daemon.CLAUDE_REFRESH_PENDING_MAX_SECONDS,
                pending,
            )

        self.assertEqual({}, state["claudeInvisible"])
        self.assertNotIn(self._iid(), state["incidents"])

    def test_the_clock_starts_once_the_refresh_has_failed(self):
        self._credentials(-60.0)
        state = self.daemon.default_state()
        self._request(state)
        self._persist(state)
        with patch.object(
            self.daemon, "run_command", return_value=(43, json.dumps({"status": "needs-login", "httpStatus": 401}), ""),
        ):
            self.daemon.execute_pending_claude_keepalive_refreshes(
                state, self.log,
            )

        pending = self._request(state, self.NOW + 60.0)
        self.assertEqual(set(), pending)
        self._scan(state, self.NOW + 60.0, pending)
        self.assertIn("1", state["claudeInvisible"])

        with self.capture_alert_deliveries() as (messages, _commands):
            self._scan(state, self.NOW + 60.0 + self.THRESHOLD + 60.0, pending)

        self.assertEqual("open", state["incidents"][self._iid()]["status"])
        self.assertTrue(messages)


class ClaudeRefreshWindowIdentityTests(SubswitchdTestCase):
    """A wall reset and a token expiry are different windows for one home."""

    HOME = "/claude/refresh-window"
    NOW = 1_788_450_000.0

    def _identity(self, state):
        return self.daemon._claude_refresh_identity(
            state["claudeKeepaliveRefreshes"].get(self.HOME)
        )

    def test_a_legacy_record_with_no_reason_is_a_wall_reset(self):
        self.assertEqual(
            ("wall-reset", 100.0, None),
            self.daemon._claude_refresh_identity({"wallObservedAt": 100.0}),
        )

    def test_the_same_window_is_never_claimed_twice(self):
        state = self.daemon.default_state()
        record = {
            "requestedAt": self.NOW, "reason": "token-expiry",
            "expiryWindowAt": self.NOW - 60.0, "status": "reserved",
        }

        self.assertTrue(
            self.daemon._claim_claude_refresh_window(state, self.HOME, record)
        )
        self.assertFalse(
            self.daemon._claim_claude_refresh_window(state, self.HOME, dict(record))
        )

    def test_an_expiry_window_never_answers_for_a_wall_reset(self):
        # Both windows exist for the same home, and neither is silently
        # satisfied by the other's record: the identity carries the reason.
        state = self.daemon.default_state()
        self.daemon._request_claude_keepalive_refresh(
            state, self.HOME, {"observedAt": self.NOW - 600.0}, self.NOW,
        )
        wall = self._identity(state)

        self.assertTrue(self.daemon._request_claude_expiry_refresh(
            state, self.HOME, self.NOW - 60.0, self.NOW,
        ))
        expiry = self._identity(state)

        self.assertEqual(("wall-reset", self.NOW - 600.0, None), wall)
        self.assertEqual(("token-expiry", None, self.NOW - 60.0), expiry)
        self.assertNotEqual(wall, expiry)

    def test_a_reserved_expiry_window_does_not_block_a_wall_reset(self):
        state = self.daemon.default_state()
        self.daemon._request_claude_expiry_refresh(
            state, self.HOME, self.NOW - 60.0, self.NOW,
        )

        self.daemon._request_claude_keepalive_refresh(
            state, self.HOME, {"observedAt": self.NOW - 600.0}, self.NOW,
        )

        self.assertEqual(
            ("wall-reset", self.NOW - 600.0, None), self._identity(state),
        )

    def test_a_reserved_wall_reset_does_not_block_an_expiry_window(self):
        # The server's in-flight guard refused the expiry reservation whenever
        # any earlier record was still reserved, so a home that had walled
        # once could never take the repair this fold exists for.
        state = self.daemon.default_state()
        self.daemon._request_claude_keepalive_refresh(
            state, self.HOME, {"observedAt": self.NOW - 600.0}, self.NOW,
        )

        self.assertTrue(self.daemon._request_claude_expiry_refresh(
            state, self.HOME, self.NOW - 60.0, self.NOW,
        ))
        self.assertEqual(
            ("token-expiry", None, self.NOW - 60.0), self._identity(state),
        )

    def test_a_replaced_window_is_never_stamped_by_the_older_child(self):
        # The completion write compares the WHOLE window: a reservation that
        # replaced this one while the child ran must not be answered for it.
        # Fold 53 narrowed WHEN that replacement can happen -- a `reserved`
        # write never evicts a LIVE `requested` record -- so the slot moves on
        # only once the orphan pass has given up on this one, which is also
        # the window in which the older child can still return.
        state = self.daemon.default_state()
        self.daemon._request_claude_expiry_refresh(
            state, self.HOME, self.NOW - 60.0, self.NOW,
        )
        state["claudeKeepaliveRefreshes"][self.HOME]["status"] = "requested"
        requested = dict(state["claudeKeepaliveRefreshes"][self.HOME])
        state["claudeKeepaliveRefreshes"][self.HOME]["status"] = "orphaned"
        state["updatedAt"] = self.NOW
        self.daemon.atomic_write(
            self.daemon.STATE_PATH, json.dumps(state, indent=2) + "\n"
        )
        self.daemon._request_claude_keepalive_refresh(
            state, self.HOME, {"observedAt": self.NOW - 600.0}, self.NOW,
        )

        self.assertNotEqual(
            self.daemon._claude_refresh_identity(requested),
            self._identity(state),
        )


class ClaudeExpiryRefreshUnreadableCredentialTests(SubswitchdTestCase):
    """A home with no readable credential is skipped, never a crash.

    Linux has no Keychain, so the darwin `claude_expiry_refresh_unsupported`
    counter has no meaning here: an unreadable `.credentials.json` is a home
    that is not logged in at all, which the auth-dead and unusable paths
    already own.
    """

    NOW = 1_788_450_000.0

    def setUp(self):
        super().setUp()
        self.home = (Path(self.tempdir.name) / ".claude-7").resolve()
        self.home.mkdir()
        self.claude_config = {"enabled": True, "homes": [str(self.home)]}

    def _request(self, state):
        return self.daemon.request_claude_expiry_refreshes(
            self.claude_config, state, self.NOW, self.log,
        )

    def test_a_missing_credential_file_reserves_nothing(self):
        state = self.daemon.default_state()

        self.assertEqual(set(), self._request(state))
        self.assertEqual({}, state["claudeKeepaliveRefreshes"])
        # Contract change (fold 52): the reservation counter's new name.
        self.assertEqual(
            0,
            state["operationalCounters"]["claude_expiry_refreshes_reserved"],
        )

    def test_a_world_readable_credential_reserves_nothing(self):
        # `load_private_json` refuses anything but an owned 0600 regular file,
        # and that refusal must skip the home rather than raise through the
        # tick that is holding the control lock.
        path = self.home / ".credentials.json"
        path.write_text(json.dumps({"claudeAiOauth": {
            "accessToken": "access-token",
            "refreshToken": "refresh-token",
            "expiresAt": int((self.NOW - 60.0) * 1000),
        }}) + "\n", encoding="utf-8")
        path.chmod(0o644)
        state = self.daemon.default_state()

        self.assertEqual(set(), self._request(state))
        self.assertEqual({}, state["claudeKeepaliveRefreshes"])

    def test_unparseable_credentials_reserve_nothing(self):
        path = self.home / ".credentials.json"
        path.write_text("{not json", encoding="utf-8")
        path.chmod(0o600)
        state = self.daemon.default_state()

        self.assertEqual(set(), self._request(state))
        self.assertEqual({}, state["claudeKeepaliveRefreshes"])


class ClaudeSpinnerBodyIsUnreadTests(SubswitchdTestCase):
    """A parenthetical of anything is a body; the label carries the claim."""

    LIVE = (
        "✻ Thinking… (compacting)",
        "· Compacting conversation… (ctrl+o to expand)",
        "✻ Herding… (…)",
        "· Herding… (1m 12s · ↓ 3.1k tokens)",
        "✽ Puzzling… (esc to interrupt)",
        "✶ Thinking about it",
        "✻ Thinking…",
    )
    # Documented residual: column-0 prose with a parenthetical reads busy. That
    # direction is deliberate -- a working pane must never look resumable.
    PROSE_READ_AS_BUSY = (
        "· Note… (see docs)",
        "✻ Summary… (final answer below)",
    )
    NOT_FRAMES = (
        "· summarized",
        "✻ Worked for 0s · done 9:06 PM",
        "  · Cogitating… (12s · ↓ 321 tokens)",
        "· " + "reasoning about the wall for a while " * 2 + "…",
    )

    def test_every_live_frame_shape_is_busy_for_both_owners(self):
        for line in self.LIVE + self.PROSE_READ_AS_BUSY:
            with self.subTest(line=line):
                self.assertIsNotNone(
                    self.daemon.CLAUDE_TUI_SPINNER_RE.fullmatch(line)
                )
                self.assertIsNotNone(self.daemon.PANE_BUSY_RE.search(line))

    def test_prose_without_a_bounded_label_is_never_a_frame(self):
        for line in self.NOT_FRAMES:
            with self.subTest(line=line):
                self.assertIsNone(
                    self.daemon.CLAUDE_TUI_SPINNER_RE.fullmatch(line)
                )

    def test_a_compacting_pane_is_busy_and_its_wall_is_history(self):
        # The live gap: this exact frame read as an IDLE pane, which put a
        # working session one step from being resumed onto another account.
        for line in self.LIVE:
            with self.subTest(line=line):
                capture = busy_capture(line)

                self.assertIsNone(
                    self.daemon._claude_tui_tail(capture.splitlines())
                )
                self.assertIsNone(self.daemon._claude_wall_match(capture))

    def test_prose_below_a_wall_is_the_documented_residual(self):
        # Fail-safe by choice: a column-0 prose line WITH a parenthetical,
        # printed after the banner, makes the pane read busy and its wall
        # history for that tick. Never resuming a working pane is worth more
        # than catching a wall under a line shaped like a frame.
        for line in self.PROSE_READ_AS_BUSY:
            with self.subTest(line=line):
                capture = busy_capture(line)

                self.assertIsNone(
                    self.daemon._claude_tui_tail(capture.splitlines())
                )
                self.assertIsNone(self.daemon._claude_wall_match(capture))

    def test_the_label_bound_is_exactly_forty_characters(self):
        head = "x" * (self.daemon.CLAUDE_SPINNER_LABEL_MAX - 1)

        self.assertIsNotNone(
            self.daemon.CLAUDE_TUI_SPINNER_RE.fullmatch("· %s…" % head)
        )
        self.assertIsNone(
            self.daemon.CLAUDE_TUI_SPINNER_RE.fullmatch("· %sx…" % head)
        )


class ClaudeStaleSightingMergeCapTests(SubswitchdTestCase):
    """The union grows the map, so the per-home bound is enforced after it."""

    HOME = "/claude/sightings"

    def _sightings(self, count, offset=0, seen_at=100.0):
        return {
            "hash-%03d" % (index + offset): {
                "home": self.HOME,
                "firstSeenAt": seen_at + index,
                "lastSeenAt": seen_at + index,
                "count": 1,
            }
            for index in range(count)
        }

    def test_the_union_is_capped_per_home(self):
        cap = self.daemon.WALL_STALE_SIGHTINGS_PER_HOME
        memory = self.daemon.default_state()
        disk = self.daemon.default_state()
        memory["wallStaleSightings"] = self._sightings(cap)
        disk["wallStaleSightings"] = self._sightings(cap, offset=cap, seen_at=500.0)

        self.daemon._merge_control_wall_stale_sightings(memory, disk)

        self.assertEqual(cap, len(memory["wallStaleSightings"]))
        # The oldest sightings are the ones evicted.
        self.assertNotIn("hash-000", memory["wallStaleSightings"])
        self.assertIn("hash-%03d" % (2 * cap - 1), memory["wallStaleSightings"])

    def test_a_disjoint_second_home_keeps_its_own_budget(self):
        cap = self.daemon.WALL_STALE_SIGHTINGS_PER_HOME
        memory = self.daemon.default_state()
        disk = self.daemon.default_state()
        memory["wallStaleSightings"] = self._sightings(cap)
        other = self._sightings(3, offset=900, seen_at=900.0)
        for entry in other.values():
            entry["home"] = "/claude/other"
        disk["wallStaleSightings"] = other

        self.daemon._merge_control_wall_stale_sightings(memory, disk)

        self.assertEqual(cap + 3, len(memory["wallStaleSightings"]))


class LegacyStaleTombstoneMigrationTests(SubswitchdTestCase):
    """An ownerless legacy stale marker is dropped, never filed under home ''."""

    def test_a_stale_marker_with_a_known_home_becomes_a_sighting(self):
        state = self.daemon.default_state()
        state["wallHitTombstones"] = {
            "hash-a": {"tombstonedAt": 100.0, "reason": "stale-banner"}
        }
        state["wallHitTombstoneHomes"] = {"hash-a": "/claude/one"}

        self.daemon._migrate_fold38_wall_hit_tombstone_table(state)

        self.assertEqual({}, state["wallHitTombstones"])
        self.assertEqual(
            "/claude/one", state["wallStaleSightings"]["hash-a"]["home"]
        )

    def test_a_stale_marker_with_no_home_entry_is_dropped(self):
        # The key is a one-way hash, so an ownerless marker filed under home ""
        # would share one bucket whose per-home cap then evicts real records.
        state = self.daemon.default_state()
        state["wallHitTombstones"] = {
            "hash-b": {"tombstonedAt": 100.0, "reason": "stale-banner"}
        }

        self.daemon._migrate_fold38_wall_hit_tombstone_table(state)

        self.assertEqual({}, state["wallHitTombstones"])
        self.assertEqual({}, state["wallStaleSightings"])


class ClaudeWallOverlayRebuildTests(SubswitchdTestCase):
    """A dropped wall gives the collector's own diagnosis back."""

    def _snapshot(self, probe_error):
        return self.daemon.ProviderSnapshot(
            "claude", "1",
            (self.daemon.AccountSnapshot(
                "1", tuple(), None, probe_error=probe_error,
            ),),
        )

    def test_the_pre_wall_probe_error_is_restored_when_the_wall_is_dropped(self):
        state = self.daemon.default_state()
        walled = self.daemon.apply_claude_wall_hits(
            self._snapshot("no usable token"),
            [{
                "home": "1", "accountId": "1", "wallStatus": "limit",
                "scannedAt": 100.0, "wallKind": "session",
            }],
            {"homes": []},
        )
        # The overlay took the diagnosis because a wall owns it while it stands.
        self.assertIsNone(walled.accounts[0].probe_error)

        rebuilt = self.daemon.rebuild_claude_wall_overlay(
            walled, state, self._snapshot("no usable token"),
        )

        self.assertFalse(rebuilt.accounts[0].limit_observed)
        self.assertEqual("no usable token", rebuilt.accounts[0].probe_error)

    def test_a_newer_overlay_error_is_never_overwritten(self):
        state = self.daemon.default_state()

        rebuilt = self.daemon.rebuild_claude_wall_overlay(
            self._snapshot("credentials-empty"), state,
            self._snapshot("no usable token"),
        )

        self.assertEqual("credentials-empty", rebuilt.accounts[0].probe_error)

    def test_no_pre_wall_snapshot_leaves_the_snapshot_unchanged(self):
        state = self.daemon.default_state()

        rebuilt = self.daemon.rebuild_claude_wall_overlay(
            self._snapshot(None), state,
        )

        self.assertIsNone(rebuilt.accounts[0].probe_error)


class ClaudeWallIncidentHitClockTests(SubswitchdTestCase):
    """The incident input prunes on the tick's clock, not the wall clock."""

    HOME = "/claude/one"
    BANNER = "You've hit your session limit · resets 8:30pm (UTC)"

    def _state(self, tombstoned_at):
        state = self.daemon.default_state()
        self.daemon._record_claude_wall_hit_tombstone(
            state, self.HOME,
            {
                "fingerprint": "cleared-fp", "wallStatus": self.BANNER,
                "observedAt": tombstoned_at - 10.0,
            },
            tombstoned_at, "operator-clear",
        )
        return state

    def _undated_hit(self):
        """A hit with no clock of its own: the caller's `now` dates it."""

        return {
            "home": self.HOME, "accountId": "1", "fingerprint": "fresh-fp",
            "wallStatus": self.BANNER, "wallKind": "session",
        }

    def test_a_tick_ahead_of_the_wall_clock_keeps_its_newer_hit(self):
        # The tick reasons about an instant in the future of `time.time()`:
        # pruning on the wall clock dates this hit BEFORE the clearance and
        # drops evidence the tick collected after it.
        now = time.time() + 10_000.0
        state = self._state(now - 100.0)

        hits = self.daemon.claude_wall_incident_hits(
            state, [self._undated_hit()], now,
        )

        self.assertEqual(1, len(hits))

    def test_a_tick_behind_the_wall_clock_still_prunes_its_older_hit(self):
        now = time.time() - 10_000.0
        state = self._state(now + 100.0)

        hits = self.daemon.claude_wall_incident_hits(
            state, [self._undated_hit()], now,
        )

        self.assertEqual([], hits)


if __name__ == "__main__":
    import unittest

    unittest.main()
