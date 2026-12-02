#!/usr/bin/env python3
"""Fold 52: a reservation that never answered stops suppressing the alert.

The review-51 P0: `execute_pending_claude_keepalive_refreshes` claims a
`reserved` record, flips it to `requested`, releases `control.lock` and runs the
child. A daemon killed in that window leaves `requested` on disk forever --
nothing re-claims it, and `request_claude_expiry_refreshes` keeps reporting the
home as pending on every tick, so the invisible gate never lifts and
`account-unusable` becomes unreachable for that home. Re-reservation cannot heal
it either: the credential never moved, so the window identity is unchanged and
`_claim_claude_refresh_window` refuses forever.

One rule closes it: pendingness is TIME-BOUNDED. A record is pending only while
it is younger than the run it describes (the runner's own timeout plus one
tick); past that bound the gate lifts and the runner converts the record to
`orphaned` -- not pending, not a credential failure, still claimed.

Plus the review's bookkeeping findings that DO exist on this lineage: the
counter that counted reservations instead of runs, and the label bound that had
started reading long BODIED spinner frames as idle. (`not-available` and
`unsupported` are darwin verdicts with no writer here -- see the module
docstring of the slot tests.)
"""

import json
from pathlib import Path
from unittest.mock import patch

from tests.test_inc45_fold48 import busy_capture
from tests.test_subswitchd_unit import REPO_ROOT, SubswitchdTestCase


FIXTURES = REPO_ROOT / "tests" / "fixtures" / "live-walls"


class ClaudeExpiryRefreshCrashTestCase(SubswitchdTestCase):
    """One expiring home, and a runner that can be killed mid-refresh."""

    NOW = 1_788_450_000.0
    THRESHOLD = 300.0

    def setUp(self):
        super().setUp()
        self.home = (Path(self.tempdir.name) / ".claude-1").resolve()
        self.home.mkdir()
        credentials = self.home / ".credentials.json"
        credentials.write_text(json.dumps({"claudeAiOauth": {
            "accessToken": "access-token",
            "refreshToken": "refresh-token",
            "expiresAt": int((self.NOW - 60.0) * 1000),
        }}) + "\n", encoding="utf-8")
        credentials.chmod(0o600)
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

    # ---------------------------------------------------------------- helpers

    def _request(self, state, now=None):
        return self.daemon.request_claude_expiry_refreshes(
            self.claude_config, state, self.NOW if now is None else now,
            self.log,
        )

    def _persist(self, state, at=None):
        """Write the state the way the locked tick does before it unlocks."""

        state["updatedAt"] = self.NOW if at is None else at
        self.daemon.atomic_write(
            self.daemon.STATE_PATH, json.dumps(state, indent=2) + "\n"
        )

    def _persisted(self):
        return self.daemon.merge_state(
            self.daemon.load_json(self.daemon.STATE_PATH, {})
        )

    def _verified_keepalive(self, *_arguments, **_kwargs):
        credentials = self.home / ".credentials.json"
        credentials.write_text(json.dumps({"claudeAiOauth": {
            "accessToken": "rotated-access-token",
            "refreshToken": "refresh-token",
            "expiresAt": int((self.NOW + 3600.0) * 1000),
        }}) + "\n", encoding="utf-8")
        credentials.chmod(0o600)
        return 0, "", ""

    def _record(self, state):
        return (state.get("claudeKeepaliveRefreshes") or {}).get(str(self.home))

    def _iid(self):
        return self.daemon.incident_id("claude", "1", "account-unusable")

    def _unusable_snapshot(self):
        """The exact shape the live incident had: no windows, no observation."""

        return self.daemon.ProviderSnapshot("claude", "1", (
            self.daemon.AccountSnapshot("1", tuple(), None, error="no usable token"),
        ))

    def _crash_after_the_flip(self):
        """Reserve, release the lock, then die while the keepalive child runs.

        This is the reviewer's probe: the runner has already promoted the
        record to `requested` and persisted it, so the crash leaves a
        reservation on disk that nothing will ever re-claim.
        """

        state = self.daemon.default_state()
        self.assertEqual({"1"}, self._request(state))
        self._persist(state)

        def die(_arguments, **_kwargs):
            raise SystemExit("daemon killed while the keepalive child ran")

        with patch.object(
            self.daemon, "run_command", side_effect=die
        ), self.assertRaisesRegex(SystemExit, "killed while the keepalive"):
            self.daemon.execute_pending_claude_keepalive_refreshes(
                state, self.log, self.NOW,
            )
        return self._persisted()

    def _scan(self, state, now, pending):
        self.daemon.scan_invisible_claude_accounts(
            self.claude_config, state, self._unusable_snapshot(), now,
            self.log, True, refresh_pending_slots=pending,
        )


class ClaudeOrphanedRefreshGateTests(ClaudeExpiryRefreshCrashTestCase):
    """An unanswered reservation suppresses the alert for a BOUNDED time."""

    def test_the_crash_leaves_a_requested_record_on_disk(self):
        restarted = self._crash_after_the_flip()

        record = restarted["claudeKeepaliveRefreshes"][str(self.home)]
        self.assertEqual("requested", record["status"])
        self.assertEqual("token-expiry", record["reason"])
        self.assertEqual(self.NOW, record["requestedAt"])

    def test_pendingness_reads_the_tick_clock(self):
        restarted = self._crash_after_the_flip()
        bound = self.daemon.CLAUDE_REFRESH_PENDING_MAX_SECONDS

        self.assertEqual({"1"}, self._request(restarted, self.NOW + bound))
        self.assertEqual(
            set(), self._request(restarted, self.NOW + bound + 1.0)
        )

    def test_the_gate_holds_inside_the_bound_and_lifts_after_it(self):
        restarted = self._crash_after_the_flip()
        bound = self.daemon.CLAUDE_REFRESH_PENDING_MAX_SECONDS

        for offset in (0.0, bound):
            at = self.NOW + offset
            self._scan(restarted, at, self._request(restarted, at))
        self.assertEqual({}, restarted["claudeInvisible"])
        self.assertEqual({}, restarted["incidents"])

        at = self.NOW + bound + 1.0
        self._scan(restarted, at, self._request(restarted, at))

        self.assertEqual(at, restarted["claudeInvisible"]["1"]["since"])

    def test_the_incident_opens_once_after_the_bound(self):
        restarted = self._crash_after_the_flip()
        bound = self.daemon.CLAUDE_REFRESH_PENDING_MAX_SECONDS

        with self.capture_alert_deliveries():
            for offset in (1.0, self.THRESHOLD + 60.0, 7200.0):
                at = self.NOW + bound + offset
                self._scan(restarted, at, self._request(restarted, at))

        self.assertEqual([self._iid()], sorted(restarted["incidents"]))
        self.assertEqual("open", restarted["incidents"][self._iid()]["status"])

    def test_a_garbage_requested_at_never_holds_the_gate_past_the_bound(self):
        # A record whose clock is missing or unparseable must fail OPEN. Read
        # as "age zero" it would be pending forever -- the exact permanence
        # this fold exists to remove.
        for broken in (None, "", "soon", float("nan"), {}):
            with self.subTest(requestedAt=broken):
                restarted = self._crash_after_the_flip()
                record = restarted["claudeKeepaliveRefreshes"][str(self.home)]
                record["requestedAt"] = broken

                self.assertEqual(
                    set(),
                    self._request(
                        restarted,
                        self.NOW
                        + self.daemon.CLAUDE_REFRESH_PENDING_MAX_SECONDS
                        + 1.0,
                    ),
                )

    def test_the_bound_is_the_runners_own_timeout_plus_one_tick(self):
        # One owner for the 120 s wait: the runner reads the same constant the
        # bound is derived from, so they can never drift apart.
        self.assertEqual(
            self.daemon.CLAUDE_KEEPALIVE_RUNNER_TIMEOUT + 60.0,
            self.daemon.CLAUDE_REFRESH_PENDING_MAX_SECONDS,
        )
        self.assertEqual(120.0, self.daemon.CLAUDE_KEEPALIVE_RUNNER_TIMEOUT)

        state = self.daemon.default_state()
        self._request(state)
        self._persist(state)
        timeouts = []

        def runner(_arguments, **kwargs):
            timeouts.append(kwargs.get("timeout"))
            return 0, "", ""

        with patch.object(self.daemon, "run_command", side_effect=runner):
            self.daemon.execute_pending_claude_keepalive_refreshes(
                state, self.log, self.NOW,
            )

        self.assertEqual(
            [self.daemon.CLAUDE_KEEPALIVE_RUNNER_TIMEOUT], timeouts
        )


class ClaudeOrphanedRefreshRunnerTests(ClaudeExpiryRefreshCrashTestCase):
    """The runner ANSWERS an unanswered window instead of re-running it."""

    def test_an_expired_requested_record_becomes_orphaned_and_never_re_runs(self):
        restarted = self._crash_after_the_flip()
        bound = self.daemon.CLAUDE_REFRESH_PENDING_MAX_SECONDS

        with patch.object(self.daemon, "run_command") as runner:
            self.daemon.execute_pending_claude_keepalive_refreshes(
                restarted, self.log, self.NOW + bound + 1.0,
            )

        runner.assert_not_called()
        record = self._persisted()["claudeKeepaliveRefreshes"][str(self.home)]
        self.assertEqual("orphaned", record["status"])
        self.assertEqual("token-expiry", record["reason"])
        self.assertEqual(self.NOW + bound + 1.0, record["orphanedAt"])
        # Never an execution verdict: this daemon died, the credential was
        # never judged, so `auth-401` evidence is not owed.
        self.assertNotIn("exitCode", record)

    def test_an_orphaned_record_is_never_auth_401_evidence(self):
        restarted = self._crash_after_the_flip()
        bound = self.daemon.CLAUDE_REFRESH_PENDING_MAX_SECONDS
        with patch.object(self.daemon, "run_command"):
            self.daemon.execute_pending_claude_keepalive_refreshes(
                restarted, self.log, self.NOW + bound + 1.0,
            )

        snapshot = self.daemon.apply_claude_keepalive_refresh_failures(
            self.daemon.ProviderSnapshot(
                "claude", "1", (self.daemon.AccountSnapshot("1"),)
            ),
            self.claude_config, restarted,
        )

        self.assertIsNone(snapshot.accounts[0].probe_error)
        self.assertEqual(
            "orphaned", self._record(restarted)["status"],
        )

    def test_the_orphaned_counter_counts_once_across_three_ticks(self):
        restarted = self._crash_after_the_flip()
        bound = self.daemon.CLAUDE_REFRESH_PENDING_MAX_SECONDS

        with patch.object(self.daemon, "run_command") as runner:
            for offset in (1.0, 61.0, 121.0):
                self.daemon.execute_pending_claude_keepalive_refreshes(
                    restarted, self.log, self.NOW + bound + offset,
                )

        runner.assert_not_called()
        self.assertEqual(
            1,
            self._persisted()["operationalCounters"][
                "claude_expiry_refresh_orphaned"
            ],
        )

    def test_an_orphaned_window_is_never_reserved_again(self):
        restarted = self._crash_after_the_flip()
        bound = self.daemon.CLAUDE_REFRESH_PENDING_MAX_SECONDS
        with patch.object(self.daemon, "run_command"):
            self.daemon.execute_pending_claude_keepalive_refreshes(
                restarted, self.log, self.NOW + bound + 1.0,
            )

        self.assertEqual(
            set(), self._request(restarted, self.NOW + bound + 61.0)
        )
        self.assertEqual("orphaned", self._record(restarted)["status"])
        self.assertEqual(
            1,
            restarted["operationalCounters"][
                "claude_expiry_refreshes_reserved"
            ],
        )

    def test_a_requested_record_inside_the_bound_is_left_alone(self):
        restarted = self._crash_after_the_flip()

        with patch.object(self.daemon, "run_command") as runner:
            self.daemon.execute_pending_claude_keepalive_refreshes(
                restarted, self.log,
                self.NOW + self.daemon.CLAUDE_REFRESH_PENDING_MAX_SECONDS,
            )

        runner.assert_not_called()
        self.assertEqual(
            "requested",
            self._persisted()["claudeKeepaliveRefreshes"][str(self.home)][
                "status"
            ],
        )

    def test_the_orphan_flip_is_persisted_when_nothing_is_claimed(self):
        # The flip happens on a tick that has NOTHING to run: without its own
        # write the orphaned record never reaches disk and the next restart
        # reads `requested` again.
        restarted = self._crash_after_the_flip()
        bound = self.daemon.CLAUDE_REFRESH_PENDING_MAX_SECONDS

        with patch.object(self.daemon, "run_command") as runner:
            self.daemon.execute_pending_claude_keepalive_refreshes(
                restarted, self.log, self.NOW + bound + 1.0,
            )

        runner.assert_not_called()
        self.assertEqual(
            "orphaned",
            self._persisted()["claudeKeepaliveRefreshes"][str(self.home)][
                "status"
            ],
        )

    def test_a_crash_before_the_flip_still_executes_exactly_once(self):
        # The self-healing half of the same crash: the reservation is on disk
        # but was never promoted, so the runner still owes exactly one run.
        state = self.daemon.default_state()
        self.assertEqual({"1"}, self._request(state))
        self._persist(state)
        restarted = self._persisted()
        self.assertEqual(
            "reserved",
            restarted["claudeKeepaliveRefreshes"][str(self.home)]["status"],
        )
        calls = []

        def runner(arguments, **_kwargs):
            calls.append(list(arguments))
            return self._verified_keepalive()

        with patch.object(self.daemon, "run_command", side_effect=runner):
            self.daemon.execute_pending_claude_keepalive_refreshes(
                restarted, self.log, self.NOW + 1.0,
            )
            self.daemon.execute_pending_claude_keepalive_refreshes(
                restarted, self.log, self.NOW + 61.0,
            )

        self.assertEqual(
            [[str(REPO_ROOT / "bin" / "claude-keepalive"), str(self.home)]],
            calls,
        )
        self.assertEqual(
            "succeeded",
            self._persisted()["claudeKeepaliveRefreshes"][str(self.home)][
                "status"
            ],
        )


class ClaudeRefreshCounterTests(ClaudeExpiryRefreshCrashTestCase):
    """Reservations and executions are two numbers; divergence is the signal."""

    def test_a_crash_after_the_flip_counts_a_reservation_and_no_execution(self):
        counters = self._crash_after_the_flip()["operationalCounters"]

        self.assertEqual(1, counters["claude_expiry_refreshes_reserved"])
        self.assertEqual(0, counters["claude_expiry_refreshes"])

    def test_a_completed_refresh_counts_both(self):
        state = self.daemon.default_state()
        self._request(state)
        self._persist(state)

        with patch.object(
            self.daemon, "run_command", side_effect=self._verified_keepalive,
        ):
            self.daemon.execute_pending_claude_keepalive_refreshes(
                state, self.log, self.NOW,
            )

        counters = self._persisted()["operationalCounters"]
        self.assertEqual(1, counters["claude_expiry_refreshes_reserved"])
        self.assertEqual(1, counters["claude_expiry_refreshes"])

    def test_a_failed_refresh_still_counts_as_executed(self):
        state = self.daemon.default_state()
        self._request(state)
        self._persist(state)

        with patch.object(
            self.daemon, "run_command", return_value=(17, "", "HTTP 401"),
        ):
            self.daemon.execute_pending_claude_keepalive_refreshes(
                state, self.log, self.NOW,
            )

        self.assertEqual(
            1,
            self._persisted()["operationalCounters"]["claude_expiry_refreshes"],
        )

    def test_a_wall_reset_refresh_never_counts_as_an_expiry_refresh(self):
        # The executed counter names the expiry path only, exactly as the
        # reservation counter always did.
        state = self.daemon.default_state()
        self.daemon._request_claude_keepalive_refresh(
            state, str(self.home), {"observedAt": self.NOW - 600.0},
            self.NOW, self.log,
        )
        self._persist(state)

        with patch.object(
            self.daemon, "run_command", return_value=(0, "", ""),
        ):
            self.daemon.execute_pending_claude_keepalive_refreshes(
                state, self.log, self.NOW,
            )

        counters = self._persisted()["operationalCounters"]
        self.assertEqual(
            "succeeded",
            self._persisted()["claudeKeepaliveRefreshes"][str(self.home)][
                "status"
            ],
        )
        self.assertEqual(0, counters["claude_expiry_refreshes"])
        self.assertEqual(0, counters["claude_expiry_refreshes_reserved"])


class ClaudeRefreshSlotTests(ClaudeExpiryRefreshCrashTestCase):
    """One slot per home, and both reasons drive the same runner.

    The darwin half of review-51's P2-1 has no writer on this lineage: the only
    two callers of `_claim_claude_refresh_window` both write `status:
    "reserved"`, so there is no `not-available`/`unsupported` verdict that
    could evict a live reservation and no guard to carry. What IS true here is
    the shape the README now states: one record per home, a later DISTINCT
    window replaces the earlier one, and nothing is lost by that because both
    reasons run the identical `bin/claude-keepalive <home>`.
    """

    def test_a_later_distinct_window_replaces_the_earlier_reservation(self):
        state = self.daemon.default_state()
        self.daemon._request_claude_keepalive_refresh(
            state, str(self.home), {"observedAt": self.NOW - 600.0},
            self.NOW, self.log,
        )
        self.assertEqual("wall-reset", self._record(state)["reason"])

        self.assertEqual({"1"}, self._request(state))

        self.assertEqual("token-expiry", self._record(state)["reason"])
        self.assertEqual("reserved", self._record(state)["status"])
        self.assertEqual(1, len(state["claudeKeepaliveRefreshes"]))

    def test_the_replacement_still_runs_exactly_one_child(self):
        state = self.daemon.default_state()
        self.daemon._request_claude_keepalive_refresh(
            state, str(self.home), {"observedAt": self.NOW - 600.0},
            self.NOW, self.log,
        )
        self._request(state)
        self._persist(state)
        calls = []

        def runner(arguments, **_kwargs):
            calls.append(list(arguments))
            return 0, "", ""

        with patch.object(self.daemon, "run_command", side_effect=runner):
            self.daemon.execute_pending_claude_keepalive_refreshes(
                state, self.log, self.NOW,
            )

        self.assertEqual(
            [[str(REPO_ROOT / "bin" / "claude-keepalive"), str(self.home)]],
            calls,
        )

    def test_no_writer_records_an_unaddressable_verdict_on_this_lineage(self):
        # The guard review-51 asked for would be dead code here. This test is
        # the evidence for that claim, and it fails the day a writer appears.
        source = (REPO_ROOT / "daemon" / "subswitchd.py").read_text(
            encoding="utf-8"
        )
        for verdict in ('"not-available"', '"unsupported"'):
            with self.subTest(verdict=verdict):
                self.assertNotIn(verdict, source)


class ClaudeSpinnerBodiedLabelTests(SubswitchdTestCase):
    """A parenthetical body lifts the label bound; prose keeps it."""

    LONG_BODIED = (
        "· Running the extremely long tool description here for a while… (3s)",
        "✻ Reconciling the entire catalogue of pending observations… "
        "(2m 4s · ↓ 8.1k tokens · esc to interrupt)",
    )
    REAL_FRAMES = (
        "✻ Thinking… (compacting)",
        "· Compacting conversation… (ctrl+o to expand)",
        "✶ Finagling… (43s · thinking with high effort)",
        "· Topsy-turvying… (44s · ↓ 2.5k tokens)",
    )
    PROSE = (
        "· " + "reasoning about the wall for a while " * 2 + "…",
        "· summarized",
    )
    TURN_SUMMARIES = (
        "✻ Worked for 0s · done 9:06 PM",
        "✻ Baked for 1m 6s · done 10:04 PM · 1 monitor still running",
    )

    def test_a_long_label_with_a_body_is_busy_for_both_owners(self):
        for line in self.LONG_BODIED:
            with self.subTest(line=line):
                self.assertIsNotNone(
                    self.daemon.CLAUDE_TUI_SPINNER_RE.fullmatch(line)
                )
                self.assertIsNotNone(self.daemon.PANE_BUSY_RE.search(line))
                capture = busy_capture(line)
                self.assertIsNotNone(
                    self.daemon._claude_tui_status_walk(
                        capture.splitlines()
                    ).spinner_index
                )
                self.assertIsNone(
                    self.daemon._claude_tui_tail(capture.splitlines())
                )

    def test_the_real_frame_shapes_are_unchanged(self):
        for line in self.REAL_FRAMES:
            with self.subTest(line=line):
                self.assertIsNotNone(
                    self.daemon.CLAUDE_TUI_SPINNER_RE.fullmatch(line)
                )
                self.assertIsNotNone(self.daemon.PANE_BUSY_RE.search(line))

    def test_prose_without_a_parenthetical_keeps_the_label_bound(self):
        for line in self.PROSE:
            with self.subTest(line=line):
                self.assertIsNone(
                    self.daemon.CLAUDE_TUI_SPINNER_RE.fullmatch(line)
                )
                self.assertIsNone(self.daemon.PANE_BUSY_RE.search(line))

    def test_the_turn_summary_guard_is_unchanged(self):
        for line in self.TURN_SUMMARIES:
            with self.subTest(line=line):
                self.assertIsNone(
                    self.daemon.CLAUDE_TUI_SPINNER_RE.fullmatch(line)
                )
                self.assertIsNone(self.daemon.PANE_BUSY_RE.search(line))

    def test_an_indented_bodied_frame_is_still_content(self):
        for line in self.LONG_BODIED:
            with self.subTest(line=line):
                self.assertIsNone(
                    self.daemon.CLAUDE_TUI_SPINNER_RE.fullmatch("  " + line)
                )

    def test_the_live_wall_corpus_reads_exactly_as_before(self):
        # Every fixture's standing verdict, asserted as a constant: the wider
        # frame must not turn a current wall into history or a historical one
        # into a hit.
        for name, current in (
            ("wall-sample-project-0-0.txt", False),
            ("wall-sample-media-1-0.txt", True),
            ("wall-shell-152002-0-0.txt", True),
        ):
            with self.subTest(fixture=name):
                capture = (
                    REPO_ROOT / "tests" / "fixtures" / "live-walls" / name
                ).read_text(encoding="utf-8")
                walked = self.daemon._claude_tui_status_walk(
                    capture.splitlines()
                )

                self.assertIsNone(walked.spinner_index)
                self.assertIsNotNone(
                    self.daemon._claude_tui_tail(capture.splitlines())
                )
                self.assertEqual(
                    current, self.daemon._claude_wall_match(capture) is not None
                )

                if name == "wall-sample-project-0-0.txt":
                    # This capture ends in an unsent NBSP prompt draft. The
                    # wider wall frame must stay fail-closed for resume too.
                    self.assertFalse(self.daemon._claude_resume_readiness(
                        capture, "", False, None, "", {},
                    ).idle)


if __name__ == "__main__":
    import unittest

    unittest.main()
