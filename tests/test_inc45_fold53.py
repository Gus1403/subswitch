#!/usr/bin/env python3
"""Fold 53: an absolute pending bound, and the claim invariant behind it.

P2-1 -- pendingness was spelled `now - requestedAt <= BOUND`, unbounded BELOW.
A `requested` record stamped in the FUTURE (the wall clock stepped backwards
after it was persisted: a bad RTC corrected by NTP at boot, a VM snapshot
restore) read as a young record until the clock caught up, so the invisible
gate stayed closed AND the orphan pass skipped it -- silently, with no counter
and no WARN. The age is now ABSOLUTE, in the one owner both sides already read
(`_claude_refresh_is_pending`): either side of the bound the refresh has
answered by absence.

The claim invariant the same review named: one slot per home means a `reserved`
wall-reset write could land on a home whose token-expiry record is already
`requested` -- the lock released, the child running. That write strands the run
(the completion flip matches on the whole window identity and would no longer
own the record) and starts a second child for a home already being refreshed.
Refusing it loses nothing: the running child drives the identical
`bin/claude-keepalive <home>`, and the orphan pass frees the slot within the
pending bound if it never answers.

P2-2 of that review -- the darwin Keychain guard -- has no subject here: this
lineage never reads a Keychain, and `tests/test_linux_rejection.sh` already
rejects the Keychain CLI repo-wide, so there is nothing to port and no second
guard to add.
"""

from unittest.mock import patch

from tests.test_inc45_fold52 import ClaudeExpiryRefreshCrashTestCase
from tests.test_subswitchd_unit import SubswitchdTestCase


class ClaudeBackwardsClockRefreshTests(ClaudeExpiryRefreshCrashTestCase):
    """A stamp from the future is not a young record."""

    SKEW = 3600.0

    def _crash_then_step_the_clock_backwards(self):
        """The crash of fold 52, then a wall clock that jumps backwards.

        The record is unchanged; only the clock the daemon reads it with moved,
        which on disk looks exactly like a `requestedAt` in the future.
        """

        restarted = self._crash_after_the_flip()
        restarted["claudeKeepaliveRefreshes"][str(self.home)]["requestedAt"] = (
            self.NOW + self.SKEW
        )
        self._persist(restarted)
        return restarted

    def test_a_future_stamped_record_is_not_pending(self):
        restarted = self._crash_then_step_the_clock_backwards()

        self.assertEqual(set(), self._request(restarted, self.NOW))

    def test_the_bound_is_absolute_on_both_sides(self):
        restarted = self._crash_then_step_the_clock_backwards()
        record = restarted["claudeKeepaliveRefreshes"][str(self.home)]
        bound = self.daemon.CLAUDE_REFRESH_PENDING_MAX_SECONDS
        stamped = self.NOW + self.SKEW

        # Still pending inside the bound, whichever side of it `now` sits on.
        for moment in (stamped - bound, stamped, stamped + bound):
            self.assertTrue(
                self.daemon._claude_refresh_is_pending(record, moment), moment,
            )
        for moment in (stamped - bound - 1.0, stamped + bound + 1.0):
            self.assertFalse(
                self.daemon._claude_refresh_is_pending(record, moment), moment,
            )

    def test_the_gate_reads_the_same_absolute_bound(self):
        restarted = self._crash_then_step_the_clock_backwards()
        bound = self.daemon.CLAUDE_REFRESH_PENDING_MAX_SECONDS
        stamped = self.NOW + self.SKEW

        self.assertEqual({"1"}, self._request(restarted, stamped - bound))
        self.assertEqual(
            set(), self._request(restarted, stamped - bound - 1.0)
        )

    def test_the_runner_orphans_a_future_stamped_record_once(self):
        restarted = self._crash_then_step_the_clock_backwards()

        with patch.object(self.daemon, "run_command") as runner:
            for offset in (0.0, 60.0, 120.0):
                self.daemon.execute_pending_claude_keepalive_refreshes(
                    restarted, self.log, self.NOW + offset,
                )

        runner.assert_not_called()
        persisted = self._persisted()
        record = persisted["claudeKeepaliveRefreshes"][str(self.home)]
        self.assertEqual("orphaned", record["status"])
        self.assertEqual("token-expiry", record["reason"])
        self.assertNotIn("exitCode", record)
        self.assertEqual(
            1,
            persisted["operationalCounters"]["claude_expiry_refresh_orphaned"],
        )

    def test_the_gate_lifts_and_the_account_is_unusable_again(self):
        # The runner sees the record before the gate does, on the same tick:
        # it converts it to `orphaned`, so the gate lifts for good instead of
        # closing again each time the clock walks back through the stamp.
        restarted = self._crash_then_step_the_clock_backwards()
        with patch.object(self.daemon, "run_command") as runner:
            self.daemon.execute_pending_claude_keepalive_refreshes(
                restarted, self.log, self.NOW,
            )
        runner.assert_not_called()

        with self.capture_alert_deliveries():
            for offset in (0.0, self.THRESHOLD + 60.0, 7200.0):
                at = self.NOW + offset
                self._scan(restarted, at, self._request(restarted, at))

        self.assertEqual([self._iid()], sorted(restarted["incidents"]))
        self.assertEqual("open", restarted["incidents"][self._iid()]["status"])

    def test_a_present_stamp_still_holds_the_gate(self):
        # The fold-52 contract is untouched for a clock that never moved.
        restarted = self._crash_after_the_flip()

        self.assertEqual({"1"}, self._request(restarted, self.NOW))
        self._scan(restarted, self.NOW, self._request(restarted, self.NOW))

        self.assertEqual({}, restarted["claudeInvisible"])


class ClaudeRefreshClaimInvariantTests(SubswitchdTestCase):
    """A `requested` record is never replaced by a `reserved` one."""

    HOME = "/claude/refresh-claim"
    NOW = 1_788_450_000.0

    def setUp(self):
        super().setUp()
        self.state = self.daemon.default_state()

    def _slot(self, **record):
        self.state.setdefault("claudeKeepaliveRefreshes", {})[self.HOME] = record
        return record

    def _current(self):
        return self.state["claudeKeepaliveRefreshes"][self.HOME]

    def test_a_wall_reset_never_evicts_a_running_expiry_refresh(self):
        self._slot(
            requestedAt=self.NOW,
            reason="token-expiry",
            expiryWindowAt=self.NOW - 60.0,
            status="requested",
        )

        self.daemon._request_claude_keepalive_refresh(
            self.state, self.HOME, {"observedAt": self.NOW - 600.0},
            self.NOW + 1.0, self.log,
        )

        record = self._current()
        self.assertEqual("token-expiry", record["reason"])
        self.assertEqual("requested", record["status"])
        self.assertEqual(self.NOW, record["requestedAt"])

    def test_a_reserved_write_over_a_requested_record_is_refused(self):
        self._slot(
            requestedAt=self.NOW,
            reason="token-expiry",
            expiryWindowAt=self.NOW - 60.0,
            status="requested",
        )

        claimed = self.daemon._claim_claude_refresh_window(
            self.state, self.HOME, {
                "requestedAt": self.NOW + 1.0,
                "reason": "wall-reset",
                "wallObservedAt": self.NOW - 600.0,
                "status": "reserved",
            },
        )

        self.assertFalse(claimed)
        self.assertEqual("requested", self._current()["status"])

    def test_an_expiry_reservation_never_evicts_a_running_wall_refresh(self):
        # Symmetric, and the reason the guard is on the STATUS pair rather
        # than on one reason: either window's child is a running child.
        self._slot(
            requestedAt=self.NOW,
            reason="wall-reset",
            wallObservedAt=self.NOW - 600.0,
            status="requested",
        )

        self.assertFalse(self.daemon._request_claude_expiry_refresh(
            self.state, self.HOME, self.NOW - 60.0, self.NOW + 1.0,
        ))
        self.assertEqual("wall-reset", self._current()["reason"])

    def test_a_reserved_write_still_replaces_a_reserved_record(self):
        # The fold-51/52 contract: a wall reset and an expiry drive the
        # identical child, so a later DISTINCT window may still take a slot
        # nobody is running yet.
        self._slot(
            requestedAt=self.NOW,
            reason="wall-reset",
            wallObservedAt=self.NOW - 600.0,
            status="reserved",
        )

        claimed = self.daemon._claim_claude_refresh_window(
            self.state, self.HOME, {
                "requestedAt": self.NOW + 1.0,
                "reason": "token-expiry",
                "expiryWindowAt": self.NOW - 30.0,
                "status": "reserved",
            },
        )

        self.assertTrue(claimed)
        self.assertEqual("token-expiry", self._current()["reason"])

    def test_a_reserved_write_still_replaces_an_answered_record(self):
        for answered in ("succeeded", "failed", "evaluated", "orphaned"):
            with self.subTest(status=answered):
                self._slot(
                    requestedAt=self.NOW,
                    reason="token-expiry",
                    expiryWindowAt=self.NOW - 60.0,
                    status=answered,
                )

                claimed = self.daemon._claim_claude_refresh_window(
                    self.state, self.HOME, {
                        "requestedAt": self.NOW + 1.0,
                        "reason": "wall-reset",
                        "wallObservedAt": self.NOW - 600.0,
                        "status": "reserved",
                    },
                )

                self.assertTrue(claimed, answered)
                self.assertEqual("wall-reset", self._current()["reason"])
