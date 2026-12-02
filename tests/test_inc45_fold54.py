#!/usr/bin/env python3
"""Fold 54: the claim's pending refusal is BOUNDED, like pendingness itself.

Port of the Mac fold 54 (review-53 P2-1). Fold 53 made a `requested` record
un-evictable by a `reserved` one unconditionally, justified by "the child is
running". That is true only inside `CLAUDE_REFRESH_PENDING_MAX_SECONDS`. For
the shape fold 52 exists to handle -- a `requested` record left on disk by a
killed daemon, past the bound, with nothing running -- the refusal dropped the
incoming refresh outright: the wall reset that carried it clears its latch
either way, so its keepalive was lost with no counter and no line, and the
orphan pass could not repair it in time because it runs after
`_tick_under_control_lock` returns while the reconciler runs inside it.

The guard now asks the fold's own helper, `_claude_refresh_is_pending`, whether
the current record is still within the bound. Past it the newer window takes
the slot AND the leftover's accounting: `claude_expiry_refresh_orphaned` is
counted here exactly once, because the orphan pass will never see that record
-- `_tick_post_acquisition` persists the replacement at its closing
`atomic_write(STATE_PATH, ...)` while `tick` calls
`execute_pending_claude_keepalive_refreshes` only AFTER that, and the runner
reloads the file -- while a crash before that write leaves the leftover on disk
for the orphan pass to count instead.

Observation A -- the guard reads both pending statuses on the incoming side
(`_CLAUDE_REFRESH_IN_FLIGHT`), so a `requested` cannot strand a `requested`
either if a future caller ever writes one through the claim.

`not-available`/`unsupported` are darwin verdicts with no writer on this
lineage (fold 52's slot tests own that), so this fold ports only the bound.
"""

from pathlib import Path
from unittest.mock import patch

from tests.test_inc45_fold52 import ClaudeExpiryRefreshCrashTestCase
from tests.test_subswitchd_unit import SubswitchdTestCase

ORPHANED_BY_CLAIM = "orphaned by the newer"


class ClaimLogReader:
    """Read back only the line the claim itself writes."""

    def _claim_warnings(self):
        try:
            lines = self.log.path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return []
        return [line for line in lines if ORPHANED_BY_CLAIM in line]

    def _orphaned(self, state):
        return state["operationalCounters"]["claude_expiry_refresh_orphaned"]


class ClaudeWallResetOverCrashLeftoverTests(
    ClaudeExpiryRefreshCrashTestCase, ClaimLogReader
):
    """A wall reset landing on a crash leftover keeps its keepalive."""

    def _wall(self, state, reset_at):
        state.setdefault("providers", {}).setdefault(
            "claude", {}
        ).setdefault("walled", {})[str(self.home)] = {
            "accountId": "1",
            "observedAt": self.NOW - 600.0,
            "resetAt": reset_at,
            "wallKind": "session",
        }

    def _reset_the_wall(self, state, now):
        self.daemon._reconcile_claude_wall_latches(
            self._unusable_snapshot(), state, now, self.log,
        )

    def _run_the_runner(self, state, now):
        with patch.object(
            self.daemon, "run_command", return_value=(0, "", "")
        ) as runner:
            self.daemon.execute_pending_claude_keepalive_refreshes(
                state, self.log, now,
            )
        return runner

    def test_the_reservation_lands_on_a_leftover_past_the_bound(self):
        restarted = self._crash_after_the_flip()
        bound = self.daemon.CLAUDE_REFRESH_PENDING_MAX_SECONDS
        self._wall(restarted, self.NOW + bound)
        self.assertEqual("requested", self._record(restarted)["status"])

        self._reset_the_wall(restarted, self.NOW + bound + 1.0)

        record = self._record(restarted)
        self.assertEqual("wall-reset", record["reason"])
        self.assertEqual("reserved", record["status"])
        self.assertEqual({}, restarted["providers"]["claude"]["walled"])

    def test_the_leftover_is_counted_orphaned_exactly_once(self):
        restarted = self._crash_after_the_flip()
        bound = self.daemon.CLAUDE_REFRESH_PENDING_MAX_SECONDS
        self._wall(restarted, self.NOW + bound)

        self._reset_the_wall(restarted, self.NOW + bound + 1.0)

        self.assertEqual(1, self._orphaned(restarted))
        self.assertEqual(1, len(self._claim_warnings()))
        self.assertIn("WARN", self._claim_warnings()[0])

        # `_tick_post_acquisition` persists the replacement before `tick` calls
        # the runner, which reloads the file, so the orphan pass never sees the
        # leftover and cannot count it a second time -- here, or on the two
        # ticks after it.
        self._persist(restarted, at=self.NOW + bound + 1.0)
        for offset in (2.0, 62.0, 122.0):
            self._run_the_runner(restarted, self.NOW + bound + offset)

        self.assertEqual(1, self._orphaned(self._persisted()))
        self.assertEqual(1, len(self._claim_warnings()))

    def test_the_reset_keepalive_actually_runs(self):
        restarted = self._crash_after_the_flip()
        bound = self.daemon.CLAUDE_REFRESH_PENDING_MAX_SECONDS
        self._wall(restarted, self.NOW + bound)

        self._reset_the_wall(restarted, self.NOW + bound + 1.0)
        self._persist(restarted, at=self.NOW + bound + 1.0)
        runner = self._run_the_runner(restarted, self.NOW + bound + 2.0)

        self.assertEqual(1, runner.call_count)
        arguments = runner.call_args[0][0]
        self.assertTrue(
            str(arguments[0]).endswith("claude-keepalive"), arguments
        )
        self.assertEqual([str(self.home)], list(arguments[1:]))
        record = self._record(self._persisted())
        self.assertEqual("wall-reset", record["reason"])
        self.assertEqual("succeeded", record["status"])

    def test_a_crash_before_the_write_still_costs_exactly_one_count(self):
        # The other half of "exactly once": the replacement never reaches
        # disk, so the orphan pass finds the leftover and counts it there.
        restarted = self._crash_after_the_flip()
        bound = self.daemon.CLAUDE_REFRESH_PENDING_MAX_SECONDS
        self._wall(restarted, self.NOW + bound)

        self._reset_the_wall(restarted, self.NOW + bound + 1.0)
        self.assertEqual(1, self._orphaned(restarted))

        # No persist: the tick died before its closing write. Disk still holds
        # the `requested` leftover, and the in-memory count died with the tick.
        reloaded = self._persisted()
        self.assertEqual("requested", self._record(reloaded)["status"])
        self.assertEqual(0, self._orphaned(reloaded))

        self._run_the_runner(reloaded, self.NOW + bound + 2.0)

        persisted = self._persisted()
        self.assertEqual("orphaned", self._record(persisted)["status"])
        self.assertEqual(1, self._orphaned(persisted))

    def test_an_in_flight_refresh_is_still_refused_and_nothing_is_lost(self):
        restarted = self._crash_after_the_flip()
        self._wall(restarted, self.NOW + 1.0)

        self._reset_the_wall(restarted, self.NOW + 2.0)

        record = self._record(restarted)
        self.assertEqual(
            {
                "requestedAt": self.NOW,
                "reason": "token-expiry",
                "expiryWindowAt": self.NOW - 60.0,
                "status": "requested",
            },
            record,
        )
        self.assertEqual(0, self._orphaned(restarted))
        self.assertEqual([], self._claim_warnings())

        # Nothing is lost: the record is still pending, no second child is
        # started for the home, and the orphan pass frees the slot once the
        # bound elapses -- the fold-52 contract, unchanged.
        self._persist(restarted, at=self.NOW + 2.0)
        runner = self._run_the_runner(restarted, self.NOW + 2.0)
        runner.assert_not_called()
        self.assertEqual({"1"}, self._request(restarted, self.NOW + 2.0))

        bound = self.daemon.CLAUDE_REFRESH_PENDING_MAX_SECONDS
        self._run_the_runner(restarted, self.NOW + bound + 1.0)

        persisted = self._persisted()
        self.assertEqual("orphaned", self._record(persisted)["status"])
        self.assertEqual(1, self._orphaned(persisted))


class ClaudeRefreshClaimBoundTests(SubswitchdTestCase, ClaimLogReader):
    """The claim's pending refusal reads the same bound as the gate."""

    NOW = 1_788_450_000.0

    def setUp(self):
        super().setUp()
        self.home = (Path(self.tempdir.name) / ".claude-1").resolve()
        self.home.mkdir()
        self.state = self.daemon.default_state()
        self.bound = self.daemon.CLAUDE_REFRESH_PENDING_MAX_SECONDS

    def _leftover(self, requested_at, status="requested"):
        record = {
            "requestedAt": requested_at,
            "reason": "token-expiry",
            "expiryWindowAt": self.NOW - 60.0,
            "status": status,
        }
        self.state.setdefault(
            "claudeKeepaliveRefreshes", {}
        )[str(self.home)] = record
        return record

    def _claim(self, status, requested_at, reason="wall-reset"):
        return self.daemon._claim_claude_refresh_window(
            self.state, str(self.home), {
                "requestedAt": requested_at,
                "reason": reason,
                "wallObservedAt": self.NOW - 600.0,
                "status": status,
            },
            self.log,
        )

    def _current(self):
        return self.state["claudeKeepaliveRefreshes"][str(self.home)]

    def test_a_reserved_write_is_refused_up_to_the_bound(self):
        for offset in (0.0, 1.0, self.bound):
            self._leftover(self.NOW)

            self.assertFalse(self._claim("reserved", self.NOW + offset), offset)
            self.assertEqual("token-expiry", self._current()["reason"])
            self.assertEqual(0, self._orphaned(self.state))
            self.assertEqual([], self._claim_warnings())

    def test_a_reserved_write_takes_the_slot_past_the_bound(self):
        self._leftover(self.NOW)

        self.assertTrue(self._claim("reserved", self.NOW + self.bound + 1.0))

        record = self._current()
        self.assertEqual("wall-reset", record["reason"])
        self.assertEqual("reserved", record["status"])
        self.assertEqual(1, self._orphaned(self.state))
        self.assertEqual(1, len(self._claim_warnings()))

    def test_the_bound_is_absolute_here_too(self):
        # A `requestedAt` from a clock that stepped backwards is not young for
        # the claim either -- the one helper answers both readers.
        self._leftover(self.NOW + 3600.0)

        self.assertTrue(self._claim("reserved", self.NOW))
        self.assertEqual("wall-reset", self._current()["reason"])
        self.assertEqual(1, self._orphaned(self.state))

    def test_a_requested_write_never_strands_a_requested_record(self):
        self._leftover(self.NOW)

        self.assertFalse(self._claim("requested", self.NOW + 1.0))

        self.assertEqual("token-expiry", self._current()["reason"])
        self.assertEqual("requested", self._current()["status"])
        self.assertEqual(0, self._orphaned(self.state))

    def test_a_requested_write_past_the_bound_counts_the_leftover_once(self):
        self._leftover(self.NOW)

        self.assertTrue(self._claim("requested", self.NOW + self.bound + 1.0))

        self.assertEqual("wall-reset", self._current()["reason"])
        self.assertEqual(1, self._orphaned(self.state))

    def test_replacing_an_answered_record_counts_nothing(self):
        for answered in ("succeeded", "failed", "orphaned"):
            self._leftover(self.NOW, status=answered)

            self.assertTrue(
                self._claim("reserved", self.NOW + self.bound + 1.0), answered
            )
            self.assertEqual(0, self._orphaned(self.state))
            self.assertEqual([], self._claim_warnings())

    def test_the_claim_still_logs_nothing_without_a_log(self):
        self._leftover(self.NOW)

        claimed = self.daemon._claim_claude_refresh_window(
            self.state, str(self.home), {
                "requestedAt": self.NOW + self.bound + 1.0,
                "reason": "wall-reset",
                "wallObservedAt": self.NOW - 600.0,
                "status": "reserved",
            },
        )

        self.assertTrue(claimed)
        self.assertEqual(1, self._orphaned(self.state))
        self.assertEqual([], self._claim_warnings())
