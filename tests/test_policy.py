"""Dry-run unit coverage for the pure subswitch policy engine."""

import sys
import unittest
from dataclasses import replace
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "daemon"))

from policy import (  # noqa: E402
    AccountSnapshot,
    NoneDecision,
    NotifyDecision,
    PolicyConfig,
    PolicyState,
    ProviderSnapshot,
    SwitchDecision,
    Window,
    WindowKind,
    codex_home_is_fresh_healthy,
    evaluate,
    select_codex_target,
)


NOW = 1000.0


def account(
    identifier,
    five=None,
    weekly=None,
    scoped=None,
    observed_at=NOW,
    error=None,
    five_resets_at=None,
    weekly_resets_at=None,
    scoped_resets_at=None,
    probe_error=None,
    probe_succeeded_at=None,
    limit_observed=False,
    limit_last_resort_confirmed=False,
    limit_resets_at=None,
    valid_observation=True,
):
    if probe_error is not None and valid_observation:
        valid_observation = False
    windows = []
    if five is not None:
        windows.append(Window("fiveHour", five, WindowKind.FIVE_HOUR, five_resets_at))
    if weekly is not None:
        windows.append(Window("sevenDay", weekly, WindowKind.WEEKLY, weekly_resets_at))
    if scoped is not None:
        windows.append(Window("scoped:Fable", scoped, WindowKind.WEEKLY, scoped_resets_at))
    wall = {}
    if limit_observed or limit_resets_at is not None or not valid_observation:
        wall = {
            "limit_observed": limit_observed,
            "limit_last_resort_confirmed": limit_last_resort_confirmed,
            "limit_resets_at": limit_resets_at,
            "valid_observation": valid_observation,
        }
    return AccountSnapshot(
        identifier,
        tuple(windows),
        observed_at,
        error,
        probe_error=probe_error,
        probe_succeeded_at=probe_succeeded_at,
        **wall,
    )


def snapshot(active, *accounts, hard_limit_observed=False):
    return ProviderSnapshot("claude", active, tuple(accounts), hard_limit_observed)


def decisions_of(result, kind):
    return [decision for decision in result.decisions if isinstance(decision, kind)]


class PolicyTransitionsTest(unittest.TestCase):
    def setUp(self):
        # Most legacy scenarios describe the former 95% contract explicitly.
        # Keep that fixture intent while production defaults move to 90%.
        self.config = PolicyConfig(five_hour_threshold=95, weekly_threshold=95)

    def check(self, active, *accounts, state=None, now=NOW, hard=False):
        return evaluate(
            snapshot(active, *accounts, hard_limit_observed=hard),
            state or PolicyState(),
            self.config,
            now,
        )

    def test_below_threshold_has_no_switch(self):
        result = self.check("one", account("one", five=89), account("two", five=20))
        self.assertEqual([], decisions_of(result, SwitchDecision))
        self.assertIsInstance(result.decisions[0], NoneDecision)

    def test_evaluation_preserves_fable_usage_separately(self):
        result = self.check("one", account("one", five=10, weekly=20, scoped=91))
        self.assertEqual(91, result.accounts[0].fable_percent)

    def test_five_hour_threshold_switches_with_hysteresis(self):
        result = self.check("one", account("one", five=95), account("two", five=70))
        switch = decisions_of(result, SwitchDecision)[0]
        self.assertEqual(("one", "two"), (switch.from_account_id, switch.to_account_id))
        # Owner decision 2026-07-27: a spent SESSION must escape immediately, so
        # threshold pressure bypasses the cooldown exactly as hard_limit does.
        # Waiting out 300s at 95% is how a session reaches 100%.
        self.assertTrue(switch.bypass_cooldown)

    def test_lane_pressure_prefers_fable_headroom_and_never_handoffs_to_fable_wall(self):
        """Tonight's lane A roster: stored jose is the only Fable-capable peer."""
        self.config = PolicyConfig(fable_exchange_threshold=95)
        roster = (
            account("gus", five=98, weekly=90, scoped=41),
            account("admin", five=10, weekly=85, scoped=96),
            account("hi", five=10, weekly=85, scoped=100),
            account("former-teammate", five=69, weekly=70, scoped=19),
        )
        result = self.check("gus", *roster)
        self.assertEqual("former-teammate", decisions_of(result, SwitchDecision)[0].to_account_id)

        no_headroom = self.check("gus", *roster[:-1])
        self.assertEqual([], decisions_of(no_headroom, SwitchDecision))
        self.assertIn("no Fable-headroom target", no_headroom.decisions[-1].reason)

    def test_red_account_does_not_switch_without_hysteresis_improvement(self):
        # 95/95 - 91/95 = 0.042 is less than the configured 0.05 score improvement.
        result = self.check("one", account("one", five=95), account("two", five=91))
        self.assertEqual([], decisions_of(result, SwitchDecision))
        self.assertIn("hysteresis", result.decisions[0].reason)

    def test_cooldown_never_traps_a_spent_session(self):
        """Owner decision 2026-07-27 — a deliberate contract change.

        This previously asserted that a switch within 300s of the last one was
        REFUSED even at 95%. That is exactly how a session climbs to 100%: the
        daemon sits on a dying account waiting out a timer. Threshold pressure
        now bypasses the cooldown, matching hard_limit.

        Flapping is still impossible: a target must have `session_pressure_margin`
        (20 points) more headroom, so two similarly-loaded accounts can never
        ping-pong. See test_session_pressure_ignores_targets_without_real_headroom.
        """
        state = PolicyState(last_switch_at={"claude": NOW - 1})  # 1s ago
        result = self.check("one", account("one", five=95), account("two", five=70), state=state)
        switch = decisions_of(result, SwitchDecision)[0]
        self.assertEqual("two", switch.to_account_id)
        self.assertTrue(switch.bypass_cooldown)

    def test_session_pressure_escapes_a_spent_session_past_scoped_windows(self):
        """Regression, observed live 2026-07-26.

        Active sat at 97% 5h — minutes from serving nothing — while five other
        accounts had a COMPLETELY FRESH 5h window. The switch was refused
        because `score` folds the per-model scoped window in: the best
        candidate's spent Fable window inflated its score to 0.989 against the
        active's 1.021, leaving an improvement of 0.032, just under the 0.05
        hysteresis. A scoped window gates a MODEL, not an ACCOUNT, so it must
        never trap the user on a spent session.
        """
        result = self.check(
            "three",
            account("three", five=97, weekly=33, scoped=0),
            account("five", five=0, weekly=82, scoped=100),
            account("two", five=0, weekly=71, scoped=94),
        )
        switch = decisions_of(result, SwitchDecision)
        self.assertEqual(1, len(switch), "must escape a 97%% session")
        self.assertEqual("three", switch[0].from_account_id)
        # Ranked purely on 5h headroom; both targets are at 0%, so the tie
        # breaks on account id — either is correct, neither may be refused.
        self.assertIn(switch[0].to_account_id, ("five", "two"))
        self.assertIn("threshold pressure", switch[0].reason)

    def test_session_pressure_ignores_targets_without_real_headroom(self):
        """A marginally-lower 5h is not an escape; it would just flap.

        96 vs 92 is inside the 20-point margin AND inside hysteresis
        (96/95 - 92/95 = 0.042 < 0.05), so neither path may fire.
        """
        result = self.check("one", account("one", five=96), account("two", five=92))
        self.assertEqual([], decisions_of(result, SwitchDecision))

    def test_session_pressure_never_picks_a_fully_blocked_target(self):
        """A target whose own session is spent serves nothing — never choose it."""
        result = self.check(
            "one",
            account("one", five=97, weekly=10),
            account("dead", five=100, weekly=5),
        )
        self.assertEqual([], decisions_of(result, SwitchDecision))

    def test_session_pressure_can_be_disabled(self):
        """The flag disables the PRESSURE path only.

        Other paths (all-red ladder, hard limit) keep working — disabling
        pressure must not disable failover altogether.
        """
        self.config = PolicyConfig(session_pressure_switch=False)
        result = self.check(
            "three",
            account("three", five=97, weekly=33, scoped=0),
            account("five", five=0, weekly=82, scoped=100),
        )
        for switch in decisions_of(result, SwitchDecision):
            self.assertNotIn("threshold pressure", switch.reason)

    def test_pressure_prefers_a_tier_one_account_with_model_headroom(self):
        """Owner rule: prefer >5% left on ALL THREE dimensions.

        Both candidates are universally healthy, but only one still has Fable.
        Fable is a strong preference, so it must win even though the other has
        an equally fresh session.
        """
        result = self.check(
            "one",
            account("one", five=97, weekly=40, scoped=40),
            account("fable-dead", five=0, weekly=10, scoped=100),
            account("fable-alive", five=0, weekly=60, scoped=10),
        )
        switch = decisions_of(result, SwitchDecision)[0]
        self.assertEqual("fable-alive", switch.to_account_id)
        self.assertIn("tier1", switch.reason)

    def test_pressure_falls_back_to_tier_two_when_no_model_headroom_exists(self):
        """Fable matters, but it is NOT a gate — never stay on a dying session."""
        result = self.check(
            "one",
            account("one", five=97, weekly=40, scoped=40),
            account("fable-dead", five=0, weekly=10, scoped=100),
        )
        switch = decisions_of(result, SwitchDecision)[0]
        self.assertEqual("fable-dead", switch.to_account_id)
        self.assertIn("tier2", switch.reason)

    def test_weekly_window_at_threshold_also_forces_an_escape(self):
        """A weekly window at 95% is universal — the account serves nothing soon.

        Before 2026-07-27 only the 5h window had a pressure path, so weekly-red
        still depended on hysteresis and could stall exactly like the original
        bug (active 95 vs others 91 => 0.042 improvement, refused).
        """
        result = self.check(
            "one",
            account("one", five=5, weekly=95, scoped=0),
            account("two", five=5, weekly=91, scoped=0),
        )
        switch = decisions_of(result, SwitchDecision)[0]
        self.assertEqual("two", switch.to_account_id)
        self.assertIn("weekly", switch.reason)

    def test_per_model_pressure_does_not_churn_when_no_target_has_that_model(self):
        """Regression: per-model pressure hijacked the all-red ladder.

        With Fable spent on EVERY account, moving buys nothing on the Fable
        dimension, so the ladder's own rule (most session headroom) must keep
        deciding. Universal pressure is unaffected — there, leaving is mandatory.
        """
        result = self.check(
            "one",
            account("one", five=50, weekly=40, scoped=96),
            account("two", five=40, weekly=40, scoped=100),
        )
        switches = decisions_of(result, SwitchDecision)
        for switch in switches:
            self.assertNotIn("per-model", switch.reason)

    def test_three_unknown_ticks_without_confirmed_auth_failure_never_switch(self):
        """Unknown telemetry is endpoint state, not evidence the account is dead."""
        state = PolicyState()
        switches = []
        for tick in range(3):
            result = self.check(
                "one",
                account("one", error="stale usage (2248s)"),
                account("two", five=0, weekly=10, scoped=0),
                state=state,
                now=NOW + tick * 60,
            )
            switches.extend(decisions_of(result, SwitchDecision))
            state = result.next_state
        self.assertEqual([], switches)

    def test_json_decode_text_with_char_401_is_transport_not_auth_failure(self):
        """A character offset is not an HTTP status code."""
        state = PolicyState()
        error = "Expecting value: line 1 column 402 (char 401)"
        for tick in range(3):
            result = self.check(
                "one",
                account("one", error=error, probe_error=error),
                account("two", five=0, weekly=10, scoped=0),
                state=state,
                now=NOW + tick * 60,
            )
            self.assertEqual([], decisions_of(result, SwitchDecision))
            self.assertIn("usage unknown (transport)", result.decisions[-1].reason)
            state = result.next_state

    def test_transport_certificate_revoked_is_not_an_auth_failure(self):
        """Credential words in a transport diagnostic carry no auth authority."""
        state = PolicyState()
        for tick in range(3):
            result = self.check(
                "one",
                account(
                    "one",
                    error="transport: certificate revoked",
                    probe_error="transport: certificate revoked",
                ),
                account("two", five=0, weekly=10),
                state=state,
                now=NOW + tick * 60,
            )
            self.assertEqual([], decisions_of(result, SwitchDecision))
            self.assertNotIn("one", result.next_state.auth_dead_accounts.get("claude", {}))
            state = result.next_state

    def test_confirmed_auth_failure_switches_once_in_the_same_tick(self):
        # Only explicit local/401 evidence latches auth-dead.  403 and legacy
        # provider wording remain unknown telemetry and cannot authorize this
        # failover.
        for failure in ("HTTP 401",):
            with self.subTest(failure=failure):
                result = self.check(
                    "one",
                    account("one", error=failure, probe_error=failure),
                    account("two", five=0, weekly=10, scoped=0),
                    state=PolicyState(),
                )
                switches = decisions_of(result, SwitchDecision)
                self.assertEqual(1, len(switches))
                self.assertEqual("two", switches[0].to_account_id)
                self.assertTrue(switches[0].bypass_cooldown)
                self.assertIn("same-tick", switches[0].reason)
                state = result.next_state

                landed = self.check(
                    "two",
                    account("one", error=failure, probe_error=failure),
                    account("two", five=0, weekly=10, scoped=0),
                    state=state,
                    now=NOW + 60,
                )
                self.assertEqual(0, landed.next_state.unknown_active_ticks["claude"])

    def test_empty_credentials_switches_active_home_in_same_tick(self):
        result = self.check(
            "one",
            account("one", error="credentials-empty", probe_error="credentials-empty"),
            account("two", five=0, weekly=10),
        )
        switches = decisions_of(result, SwitchDecision)
        self.assertEqual([("one", "two")], [
            (switch.from_account_id, switch.to_account_id) for switch in switches
        ])
        self.assertIn("one", result.next_state.auth_dead_accounts["claude"])

    def test_auth_401_switches_active_home_in_same_tick(self):
        result = self.check(
            "one",
            account("one", error="auth-401", probe_error="auth-401"),
            account("two", five=0, weekly=10),
        )
        switches = decisions_of(result, SwitchDecision)
        self.assertEqual("two", switches[0].to_account_id)
        self.assertIn("one", result.next_state.auth_dead_accounts["claude"])

    def test_collector_auth_status_and_claude_http_401_latch_and_fail_over(self):
        for failure in ("auth-401", "HTTP 401"):
            with self.subTest(failure=failure):
                result = self.check(
                    "one",
                    account("one", error=failure, probe_error=failure),
                    account("two", five=0, weekly=10),
                    state=PolicyState(),
                )
                state = result.next_state
                self.assertIn("one", state.auth_dead_accounts["claude"])
                self.assertEqual("two", decisions_of(result, SwitchDecision)[0].to_account_id)

    def test_auth_latch_drives_failover_across_401_then_429_then_429(self):
        result = self.check(
            "one", account("one", error="auth-401", probe_error="auth-401"),
            account("two", five=0, weekly=10), state=PolicyState(),
        )
        first_switch = decisions_of(result, SwitchDecision)[0]
        state = result.next_state
        for tick in (1, 2):
            result = self.check(
                "one", account("one", error="HTTP 429", probe_error="HTTP 429"),
                account("two", five=0, weekly=10), state=state,
                now=NOW + tick * 60,
            )
            state = result.next_state
        self.assertIn("one", state.auth_dead_accounts["claude"])
        self.assertEqual("two", first_switch.to_account_id)

    def test_legacy_provider_only_unknown_streak_is_discarded_for_active_account(self):
        result = self.check(
            "B",
            account("B", error="HTTP 401", probe_error="HTTP 401"),
            account("C", five=0, weekly=10),
            state=PolicyState(unknown_active_ticks={"claude": 2}),
        )
        self.assertEqual("C", decisions_of(result, SwitchDecision)[0].to_account_id)
        self.assertTrue(decisions_of(result, SwitchDecision)[0].bypass_cooldown)

    def test_unidentified_active_tick_preserves_the_existing_streak_owner(self):
        state = PolicyState(
            unknown_active_ticks={"claude": 2, "claude|A": 2},
            unknown_active_accounts={"claude": "A"},
        )
        result = self.check("", account("B", five=0, weekly=10), state=state)
        self.assertEqual(3, result.next_state.unknown_active_ticks["claude|A"])
        self.assertEqual(3, result.next_state.unknown_active_ticks["claude"])
        self.assertNotIn("claude|", result.next_state.unknown_active_ticks)

    def test_first_auth_failover_bypasses_cooldown_then_unlanded_retry_is_throttled(self):
        """A dead active escapes immediately; only an unlanded retry waits."""
        state = PolicyState(last_switch_at={"claude": NOW})
        first = self.check(
            "one",
            account("one", error="HTTP 401", probe_error="HTTP 401", observed_at=NOW + 60),
            account("two", five=0, weekly=10, observed_at=NOW + 60),
            state=state, now=NOW + 60,
        )
        self.assertTrue(decisions_of(first, SwitchDecision)[0].bypass_cooldown)

        # Failed landing: the daemon retains the old active and switch clock,
        # plus the per-source attempt stamped at t+60. No retry may precede
        # t+360.
        failed_state = replace(first.next_state, last_switch_at={"claude": NOW})
        for offset in (120, 180, 240, 300):
            result = self.check(
                "one",
                account(
                    "one",
                    error="HTTP 401",
                    probe_error="HTTP 401",
                    observed_at=NOW + offset,
                ),
                account("two", five=0, weekly=10, observed_at=NOW + offset),
                state=failed_state,
                now=NOW + offset,
            )
            self.assertEqual([], decisions_of(result, SwitchDecision))
            failed_state = result.next_state

        retry = self.check(
            "one",
            account(
                "one", error="HTTP 401", probe_error="HTTP 401", observed_at=NOW + 360
            ),
            account("two", five=0, weekly=10, observed_at=NOW + 360),
            state=failed_state,
            now=NOW + 360,
        )
        retry_switches = decisions_of(retry, SwitchDecision)
        self.assertEqual(1, len(retry_switches))
        self.assertFalse(retry_switches[0].bypass_cooldown)

        # Landed first attempt: observing B active clears A's retry run and the
        # healthy target remains in place without another decision.
        landed = self.check(
            "two",
            account("one", error="HTTP 401", probe_error="HTTP 401", observed_at=NOW + 120),
            account("two", five=0, weekly=10, observed_at=NOW + 120),
            state=first.next_state,
            now=NOW + 120,
        )
        self.assertEqual([], decisions_of(landed, SwitchDecision))
        self.assertEqual({}, landed.next_state.unlanded_switch_attempts)

    def test_absent_latched_active_bypasses_recent_cooldown(self):
        state = PolicyState(
            last_switch_at={"claude": NOW - 60},
            unknown_active_ticks={"claude": 2, "claude|one": 2},
            unknown_active_accounts={"claude": "one"},
            auth_dead_accounts={"claude": {"one": True}},
            auth_dead_at={"claude": {"one": NOW - 60}},
        )
        result = self.check(
            "one",
            account("two", five=0, weekly=10),
            state=state,
        )

        switches = decisions_of(result, SwitchDecision)
        self.assertEqual([("one", "two")], [
            (switch.from_account_id, switch.to_account_id) for switch in switches
        ])
        self.assertTrue(switches[0].bypass_cooldown)
        # A decision is not proof that the pointer moved. Runtime clears this
        # only after the switch executor verifies the target landed.
        self.assertEqual(2, result.next_state.unknown_active_ticks["claude"])

    def test_unknown_streak_is_scoped_to_the_active_account(self):
        """Each newly dead active escapes in its own same-tick episode."""
        first_a = self.check(
            "A", account("A", error="HTTP 401", probe_error="HTTP 401"),
            account("B", five=0, weekly=10), account("C", five=0, weekly=20),
            state=PolicyState(),
        )
        self.assertEqual("B", decisions_of(first_a, SwitchDecision)[0].to_account_id)
        first_b = self.check(
            "B",
            account("A", five=0, weekly=10),
            account("B", error="HTTP 401", probe_error="HTTP 401"),
            account("C", five=0, weekly=20),
            state=first_a.next_state, now=NOW + 60,
        )
        self.assertEqual("C", decisions_of(first_b, SwitchDecision)[0].to_account_id)

    def test_auth_dead_candidate_is_ineligible_for_every_forced_switch(self):
        cases = (
            (
                "hard limit",
                PolicyState(),
                account("one", five=100, weekly=10),
            ),
            (
                "threshold",
                PolicyState(),
                account("one", five=96, weekly=10),
            ),
            (
                "auth failover",
                PolicyState(
                    unknown_active_ticks={"claude": 2, "claude|one": 2},
                    unknown_active_accounts={"claude": "one"},
                ),
                account("one", error="HTTP 401", probe_error="HTTP 401"),
            ),
        )
        for label, state, active in cases:
            with self.subTest(reason=label):
                result = self.check(
                    "one",
                    active,
                    account("dead", five=0, weekly=0, probe_error="HTTP 401"),
                    account("healthy", five=20, weekly=20),
                    state=state,
                )
                switches = decisions_of(result, SwitchDecision)
                self.assertEqual(1, len(switches))
                self.assertEqual("healthy", switches[0].to_account_id)

    def test_only_auth_dead_candidates_stay_with_precise_reason(self):
        result = self.check(
            "one",
            account("one", five=100, weekly=10),
            account("dead", five=0, weekly=0, probe_error="HTTP 401"),
        )
        self.assertEqual([], decisions_of(result, SwitchDecision))
        self.assertEqual(
            "no eligible target (all candidates auth-dead)",
            decisions_of(result, NoneDecision)[-1].reason,
        )

    def test_auth_dead_candidate_becomes_eligible_after_successful_probe(self):
        failed = self.check(
            "one",
            account("one", five=100, weekly=10),
            account("two", five=0, weekly=0, probe_error="HTTP 401"),
        )
        self.assertEqual([], decisions_of(failed, SwitchDecision))

        recovered = self.check(
            "one",
            account("one", five=100, weekly=10),
            account("two", five=0, weekly=0, probe_succeeded_at=NOW + 60),
            state=failed.next_state,
            now=NOW + 60,
        )
        self.assertEqual("two", decisions_of(recovered, SwitchDecision)[0].to_account_id)

    def test_auth_dead_latch_survives_transport_until_a_successful_probe(self):
        failed = self.check(
            "one",
            account("one", five=100, weekly=10),
            account("two", five=0, weekly=0, probe_error="HTTP 401"),
        )
        self.assertTrue(next(a for a in failed.accounts if a.account_id == "two").auth_dead)

        delayed = self.check(
            "one",
            account("one", five=100, weekly=10),
            account("two", five=0, weekly=0, probe_error="HTTP 429"),
            state=failed.next_state,
            now=NOW + 60,
        )
        self.assertEqual([], decisions_of(delayed, SwitchDecision))
        self.assertTrue(next(a for a in delayed.accounts if a.account_id == "two").auth_dead)

        recovered = self.check(
            "one",
            account("one", five=100, weekly=10),
            account("two", five=0, weekly=0, probe_succeeded_at=NOW + 120),
            state=delayed.next_state,
            now=NOW + 120,
        )
        self.assertEqual("two", decisions_of(recovered, SwitchDecision)[0].to_account_id)
        self.assertFalse(next(a for a in recovered.accounts if a.account_id == "two").auth_dead)

    def test_cache_cannot_clear_auth_latch_but_strictly_newer_probe_can(self):
        failed = self.check(
            "one",
            account("one", error="auth-401", probe_error="auth-401"),
            account("two", five=0, weekly=10),
            now=100.0,
        ).next_state
        cached = self.check(
            "one",
            account("one", five=10, weekly=20, observed_at=50.0),
            account("two", five=0, weekly=10, observed_at=110.0),
            state=failed,
            now=110.0,
        ).next_state
        self.assertIn("one", cached.auth_dead_accounts["claude"])
        same_probe = self.check(
            "one",
            account("one", five=10, weekly=20, observed_at=100.0, probe_succeeded_at=100.0),
            account("two", five=0, weekly=10, observed_at=110.0),
            state=cached,
            now=110.0,
        ).next_state
        self.assertIn("one", same_probe.auth_dead_accounts["claude"])
        recovered = self.check(
            "one",
            account("one", five=10, weekly=20, observed_at=111.0, probe_succeeded_at=111.0),
            account("two", five=0, weekly=10, observed_at=111.0),
            state=same_probe,
            now=111.0,
        ).next_state
        self.assertNotIn("one", recovered.auth_dead_accounts.get("claude", {}))

    def test_blind_active_still_stays_put_when_no_target_exists(self):
        """Fleeing is only better than blindness if there is somewhere to go."""
        result = self.check(
            "one",
            account("one", five=None, weekly=None, error="stale usage"),
            account("dead", five=100, weekly=100),
        )
        self.assertEqual([], decisions_of(result, SwitchDecision))

    def test_weekly_threshold_crossing_switches(self):
        result = self.check("one", account("one", five=10, weekly=95), account("two", five=10, weekly=30))
        self.assertEqual("two", decisions_of(result, SwitchDecision)[0].to_account_id)

    def test_scoped_weekly_window_crossing_switches(self):
        result = self.check("one", account("one", five=10, scoped=95), account("two", five=10, scoped=30))
        self.assertEqual("two", decisions_of(result, SwitchDecision)[0].to_account_id)

    def test_window_hard_limit_bypasses_cooldown(self):
        state = PolicyState(last_switch_at={"claude": NOW})
        result = self.check("one", account("one", five=100), account("two", five=70), state=state)
        switch = decisions_of(result, SwitchDecision)[0]
        self.assertTrue(switch.bypass_cooldown)
        self.assertIn("100%", switch.reason)

    def test_unlanded_hard_limit_retry_obeys_cooldown_then_clears_on_landing(self):
        """Only the first A->B hard-limit attempt gets the emergency bypass."""
        self.config = PolicyConfig(cooldown_seconds=300)
        state = PolicyState()
        attempts = []

        for tick in range(1, 6):
            now = NOW + (tick - 1) * 60
            result = self.check(
                "one",
                account("one", five=100, observed_at=now),
                account("two", five=0, observed_at=now),
                state=state,
                now=now,
            )
            switches = decisions_of(result, SwitchDecision)
            attempts.extend(switches)
            if tick == 1:
                self.assertEqual(1, len(switches))
                self.assertTrue(switches[0].bypass_cooldown)
            else:
                self.assertEqual([], switches)
                self.assertEqual(
                    "retry after unlanded switch, next in %ds"
                    % (self.config.cooldown_seconds - (tick - 1) * 60),
                    result.decisions[0].reason,
                )

            # Mirror the daemon: the active identity did not change and the
            # ordinary switch timestamp is rolled back, while retry memory must
            # survive the failed landing.
            state = replace(result.next_state, last_switch_at={})

        retry_at = NOW + self.config.cooldown_seconds
        retry = self.check(
            "one",
            account("one", five=100, observed_at=retry_at),
            account("two", five=0, observed_at=retry_at),
            state=state,
            now=retry_at,
        )
        retry_switch = decisions_of(retry, SwitchDecision)
        self.assertEqual(1, len(retry_switch))
        self.assertFalse(retry_switch[0].bypass_cooldown)
        self.assertEqual(2, len(attempts + retry_switch))

        # The retry lands. On the next tick the active identity is B and the
        # A->B retry throttle is gone; ordinary healthy policy resumes.
        landed_at = retry_at + 60
        landed = self.check(
            "two",
            account("one", five=100, observed_at=landed_at),
            account("two", five=0, observed_at=landed_at),
            state=retry.next_state,
            now=landed_at,
        )
        self.assertEqual([], decisions_of(landed, SwitchDecision))

    def test_unlanded_retry_throttle_is_shared_across_targets_for_one_source(self):
        """A failed A->B attempt throttles an immediate A->C attempt too."""
        self.config = PolicyConfig(cooldown_seconds=300)
        first = self.check(
            "one",
            account("one", five=100),
            account("two", five=0),
            account("three", five=20),
        )
        failed_state = replace(first.next_state, last_switch_at={})

        retry = self.check(
            "one",
            account("one", five=100, observed_at=NOW + 60),
            account("two", five=20, observed_at=NOW + 60),
            account("three", five=0, observed_at=NOW + 60),
            state=failed_state,
            now=NOW + 60,
        )

        self.assertEqual([], decisions_of(retry, SwitchDecision))
        self.assertEqual(
            "retry after unlanded switch, next in 240s",
            retry.decisions[0].reason,
        )

    def test_identityless_tick_preserves_unlanded_source_throttle(self):
        """Empty collector identity cannot erase evidence of a failed attempt."""
        self.config = PolicyConfig(cooldown_seconds=300)
        first = self.check(
            "one",
            account("one", five=100),
            account("two", five=0),
        )
        failed_state = replace(first.next_state, last_switch_at={})

        identityless = evaluate(
            ProviderSnapshot("claude", "", ()),
            failed_state,
            self.config,
            NOW + 60,
        )
        self.assertEqual(
            failed_state.unlanded_switch_attempts,
            identityless.next_state.unlanded_switch_attempts,
        )

        recovered = self.check(
            "one",
            account("one", five=100, observed_at=NOW + 120),
            account("two", five=0, observed_at=NOW + 120),
            state=identityless.next_state,
            now=NOW + 120,
        )
        self.assertEqual([], decisions_of(recovered, SwitchDecision))
        self.assertEqual(
            "retry after unlanded switch, next in 180s",
            recovered.decisions[0].reason,
        )

    def test_observed_hard_limit_switches_even_when_active_usage_is_healthy(self):
        state = PolicyState(last_switch_at={"claude": NOW})
        result = self.check(
            "one", account("one", five=10), account("two", five=20), state=state, hard=True
        )
        switch = decisions_of(result, SwitchDecision)[0]
        self.assertEqual("two", switch.to_account_id)
        self.assertTrue(switch.bypass_cooldown)

    def test_confirmed_active_pane_wall_switches_immediately_and_latches_until_reset(self):
        """A Claude pane banner is provider evidence, not a transport failure."""
        reset_at = NOW + 2 * 60 * 60
        result = self.check(
            "one",
            account(
                "one", five=10, weekly=10,
                weekly_resets_at=NOW + 60,
                limit_observed=True, limit_resets_at=reset_at,
            ),
            account("two", five=20, weekly=20),
            state=PolicyState(last_switch_at={"claude": NOW}),
        )

        switch = decisions_of(result, SwitchDecision)[0]
        self.assertEqual(("one", "two"), (switch.from_account_id, switch.to_account_id))
        self.assertTrue(switch.bypass_cooldown)
        self.assertEqual(
            reset_at,
            result.next_state.exhausted["one"]["resetAt"],
        )

    def test_confirmed_non_active_pane_wall_preserves_pointer_and_excludes_home(self):
        """A wall on another home is a target exclusion, never a pointer switch."""
        reset_at = NOW + 2 * 60 * 60
        observed = self.check(
            "one",
            account("one", five=10, weekly=10),
            account("two", five=0, weekly=0, limit_observed=True, limit_resets_at=reset_at),
            account("three", five=20, weekly=20),
        )
        self.assertEqual([], decisions_of(observed, SwitchDecision))
        self.assertEqual(reset_at, observed.next_state.exhausted["two"]["resetAt"])

        forced = self.check(
            "one",
            account("one", five=100, weekly=20, observed_at=NOW + 60),
            account("two", five=0, weekly=0, observed_at=NOW + 60),
            account("three", five=20, weekly=20, observed_at=NOW + 60),
            state=observed.next_state,
            now=NOW + 60,
        )
        self.assertEqual("three", decisions_of(forced, SwitchDecision)[0].to_account_id)

    def test_confirmed_wall_uses_token_valid_unknown_target_only_as_last_resort(self):
        active = AccountSnapshot(
            "one",
            (Window("fiveHour", 10, WindowKind.FIVE_HOUR),
             Window("sevenDay", 10, WindowKind.WEEKLY)),
            NOW,
            limit_observed=True,
            limit_last_resort_confirmed=True,
        )
        unknown_with_token = AccountSnapshot(
            "two", error="usageStatus=unavailable", credential_usable=True
        )
        result = evaluate(
            ProviderSnapshot("claude", "one", (active, unknown_with_token), True),
            PolicyState(),
            PolicyConfig(harvest_enabled=False),
            NOW,
        )
        switch = decisions_of(result, SwitchDecision)[0]
        self.assertEqual("two", switch.to_account_id)
        self.assertEqual("confirmed-wall target=last-resort", switch.reason)

    def test_single_banner_sighting_never_uses_last_resort_target(self):
        active = AccountSnapshot(
            "one",
            (Window("fiveHour", 10, WindowKind.FIVE_HOUR),
             Window("sevenDay", 10, WindowKind.WEEKLY)),
            NOW,
            limit_observed=True,
            limit_last_resort_confirmed=False,
        )
        unknown_with_token = AccountSnapshot(
            "two", error="usageStatus=unavailable", credential_usable=True
        )
        result = evaluate(
            ProviderSnapshot("claude", "one", (active, unknown_with_token), True),
            PolicyState(), PolicyConfig(harvest_enabled=False), NOW,
        )
        self.assertEqual([], decisions_of(result, SwitchDecision))

    def test_single_banner_sighting_uses_only_a_fresh_healthy_target(self):
        active = account("one", five=10, weekly=10, limit_observed=True)
        stale = account("stale", five=1, weekly=1, observed_at=NOW - 901)
        fresh = account("fresh", five=20, weekly=20, observed_at=NOW)
        result = evaluate(
            ProviderSnapshot("claude", "one", (active, stale, fresh), True),
            PolicyState(), PolicyConfig(harvest_enabled=False, stale_max_seconds=900), NOW,
        )
        self.assertEqual(
            "fresh", decisions_of(result, SwitchDecision)[0].to_account_id
        )

        only_red = evaluate(
            ProviderSnapshot("claude", "one", (
                active,
                account("red", five=96, weekly=20, observed_at=NOW),
            ), True),
            PolicyState(), PolicyConfig(harvest_enabled=False), NOW,
        )
        self.assertEqual([], decisions_of(only_red, SwitchDecision))

    def test_plain_telemetry_unknown_never_uses_token_valid_last_resort(self):
        active = AccountSnapshot("one", error="usageStatus=unavailable")
        unknown_with_token = AccountSnapshot(
            "two", error="usageStatus=unavailable", credential_usable=True
        )
        result = evaluate(
            ProviderSnapshot("claude", "one", (active, unknown_with_token)),
            PolicyState(),
            PolicyConfig(unknown_ticks=1, harvest_enabled=False),
            NOW,
        )
        self.assertEqual([], decisions_of(result, SwitchDecision))

    def test_malformed_pane_banner_has_no_policy_limit_effect(self):
        """Only the watcher may classify a recognized provider banner as a wall."""
        result = self.check(
            "one",
            account("one", five=10, weekly=10),
            account("two", five=20, weekly=20),
        )
        self.assertEqual([], decisions_of(result, SwitchDecision))
        self.assertNotIn("one", result.next_state.exhausted)

    def test_unknown_counter_survives_alternating_non_evidence_harvest_stays(self):
        """A cached harvest decision cannot erase a 429-earned unknown streak."""
        state = PolicyState()
        expected_ticks = (1, 1, 2, 2, 3)
        for tick, expected in enumerate(expected_ticks):
            now = NOW + tick * 60
            if tick % 2 == 0:
                active = account(
                    "one", five=12, weekly=13, observed_at=now,
                    weekly_resets_at=now + 10 * 60 * 60, probe_error="HTTP 429",
                )
            else:
                active = account(
                    "one", five=12, weekly=13, observed_at=now,
                    weekly_resets_at=now + 10 * 60 * 60, valid_observation=False,
                )
            result = self.check(
                "one",
                active,
                account(
                    "two", five=12, weekly=13, observed_at=now,
                    weekly_resets_at=now + 12 * 60 * 60,
                ),
                state=state,
                now=now,
            )
            if tick % 2:
                self.assertEqual("active account is the harvest target", result.decisions[-1].reason)
            self.assertEqual(expected, result.next_state.unknown_active_ticks["claude"])
            state = result.next_state

    def test_all_red_entry_notifies_exactly_once_on_consecutive_ticks(self):
        first = self.check("one", account("one", five=96), account("two", five=97))
        self.assertEqual(1, len(decisions_of(first, NotifyDecision)))
        second = self.check(
            "one", account("one", five=96), account("two", five=97), state=first.next_state, now=NOW + 1
        )
        self.assertEqual([], decisions_of(second, NotifyDecision))

    def test_all_red_rides_lowest_max_raw_account(self):
        # The gap must clear LADDER_BIN_PERCENT: riding an account raises its own
        # 5h usage ~1%/min, so a within-bin difference is self-inflicted noise,
        # not headroom (see test_all_red_ladder_does_not_storm_on_ride_drift).
        # Production shape: red because the per-model window is spent, with real
        # spread on weekly. An all-red fleet cannot differ by much on 5h alone
        # (everything is in [95,100] by definition of red).
        # scoped=96 keeps both accounts red while staying under ladder_percent,
        # so no rotation is due and the entry ("riding") branch is the one under
        # test; weekly supplies the spread.
        result = self.check(
            "one",
            account("one", five=0, weekly=73, scoped=96),
            account("two", five=0, weekly=50, scoped=96),
        )
        switch = decisions_of(result, SwitchDecision)[0]
        self.assertEqual("two", switch.to_account_id)
        self.assertIn("riding", switch.reason)

    def test_all_red_ladder_skips_cached_healthy_auth_dead_candidate(self):
        """A dead-but-low cached candidate cannot suppress the all-red ladder."""
        self.config = PolicyConfig(session_pressure_switch=False)
        result = self.check(
            "one",
            account("one", five=99, weekly=10),
            account("dead", five=0, weekly=0, probe_error="HTTP 401"),
            account("serviceable-red", five=0, weekly=70, scoped=100),
        )
        dead = next(account for account in result.accounts if account.account_id == "dead")
        self.assertFalse(dead.healthy)
        switch = decisions_of(result, SwitchDecision)[0]
        self.assertEqual("serviceable-red", switch.to_account_id)
        self.assertIn("ladder rotation", switch.reason)

    def test_all_red_ladder_ignores_sub_bin_differences(self):
        """98 vs 96 is noise between two near-dead accounts, not an improvement.

        Rotating on it produced a measured 1 -> 4 -> 6 -> 1 cycle every 62s on
        2026-07-28, each hop rewriting the keychain.
        """
        result = self.check("one", account("one", five=98), account("two", five=96))
        self.assertEqual([], decisions_of(result, SwitchDecision))

    def test_ladder_rotates_at_99_percent_after_rotation_interval(self):
        # five=99 was caught by the earlier threshold-pressure branch, so this
        # asserted nothing about the ladder — the whole rotation implementation
        # could have been deleted and it would still have passed. Redness now
        # comes from the per-model window (pressure cannot act on it without a
        # tier-1 target), and the reason string is asserted.
        result = self.check(
            "one",
            account("one", five=0, weekly=73, scoped=100),
            account("two", five=0, weekly=50, scoped=100),
        )
        switch = decisions_of(result, SwitchDecision)[0]
        notices = decisions_of(result, NotifyDecision)
        self.assertEqual("two", switch.to_account_id)
        self.assertIn("ladder rotation", switch.reason)
        self.assertTrue(switch.bypass_cooldown)
        self.assertTrue(notices[-1].bypass_dedupe)

    def test_blocked_active_evacuates_without_waiting_for_the_interval(self):
        """"Never idle" outranks the rotation interval.

        {five=10, weekly=100} serves nothing; the peer serves everything except
        Fable. Pressure rejects the peer at the 95% weekly threshold, so the
        ladder is the only exit — and raising the interval to 900s turned a
        one-minute stall into a fifteen-minute one.
        """
        state = PolicyState(
            ladder_active={"claude": True},
            last_ladder_rotation_at={"claude": NOW - 1},
        )
        result = self.check(
            "one",
            account("one", five=10, weekly=100),
            account("two", five=10, weekly=95, scoped=100),
            state=state,
        )
        switch = decisions_of(result, SwitchDecision)[0]
        self.assertEqual("two", switch.to_account_id)

    def test_all_blocked_fleet_does_not_storm_on_the_evacuation_bypass(self):
        """The bypass needs a peer that can actually serve, or it is a storm.

        Every account universally blocked must NOT rotate every poll: there is
        nowhere better to go, and each hop rewrites the keychain.
        """
        state = PolicyState(
            ladder_active={"claude": True},
            last_ladder_rotation_at={"claude": NOW - 1},
        )
        result = self.check(
            "one",
            account("one", five=10, weekly=100),
            account("two", five=10, weekly=100),
            state=state,
        )
        self.assertEqual([], decisions_of(result, SwitchDecision))

    def test_ladder_ignores_pressure_filter_when_pressure_is_disabled(self):
        self.config = PolicyConfig(session_pressure_switch=False)
        result = self.check(
            "one",
            account("one", five=94, weekly=94, scoped=98),
            account("two", five=0, weekly=95, scoped=98),
        )
        switch = decisions_of(result, SwitchDecision)[0]
        self.assertEqual("two", switch.to_account_id)

    def test_ladder_still_flees_an_account_that_serves_nothing(self):
        """Binning must never trap us on a 100% account beside a usable peer."""
        result = self.check("one", account("one", five=100), account("two", five=96))
        switch = decisions_of(result, SwitchDecision)[0]
        self.assertEqual("two", switch.to_account_id)

    def test_ladder_rotation_is_blocked_inside_the_rotation_interval(self):
        state = PolicyState(
            ladder_active={"claude": True},
            last_ladder_rotation_at={"claude": NOW - 59},
        )
        result = self.check(
            "one",
            account("one", five=0, weekly=73, scoped=100),
            account("two", five=0, weekly=50, scoped=100),
            state=state,
        )
        self.assertEqual([], decisions_of(result, SwitchDecision))
        self.assertEqual([], decisions_of(result, NotifyDecision))

    def test_ladder_entry_also_respects_the_rotation_interval(self):
        """One invariant for the whole ladder: at most one move per interval.

        Only the rotation branch stamped last_ladder_rotation_at, so an entry
        move could land one tick after a rotation and immediately re-pick.
        """
        state = PolicyState(
            ladder_active={"claude": True},
            last_ladder_rotation_at={"claude": NOW - 59},
        )
        result = self.check(
            "one",
            account("one", five=0, weekly=80, scoped=100),
            account("two", five=0, weekly=50, scoped=100),
            state=state,
        )
        self.assertEqual([], decisions_of(result, SwitchDecision))

    def test_ladder_will_not_ride_onto_an_account_pressure_evicts(self):
        """Ladder and pressure must agree on what is a tolerable account.

        Measured 2026-07-28: the ladder rode onto the account with the freshest
        SESSION (weekly 95%), and threshold pressure evicted it on the very next
        tick — a permanent two-tick bounce.
        """
        result = self.check(
            "one",
            account("one", five=98, weekly=70, scoped=100),
            account("two", five=0, weekly=95, scoped=36),   # pressure would evict
            account("three", five=0, weekly=70, scoped=100),
        )
        switch = decisions_of(result, SwitchDecision)[0]
        self.assertEqual("three", switch.to_account_id)

    def test_all_red_ladder_does_not_storm_on_ride_drift(self):
        """End-to-end: the real 2026-07-28 fleet must not cycle.

        Every account red on Fable, three of them universally healthy. Riding
        costs 1 point of 5h per poll. Before the fix this rotated on every one
        of 120 polls; the ladder may now move at most once per interval.
        """
        fleet = {"one": 73.0, "two": 69.0, "three": 70.0}
        five = {name: 0.0 for name in fleet}
        active = "one"
        state = PolicyState()
        switches = []
        for tick in range(120):
            now = NOW + tick * 60
            result = evaluate(
                snapshot(
                    active,
                    *(
                        account(name, five=five[name], weekly=weekly, scoped=100.0, observed_at=now)
                        for name, weekly in fleet.items()
                    ),
                ),
                state,
                self.config,
                now,
            )
            state = result.next_state
            for decision in decisions_of(result, SwitchDecision):
                switches.append((tick, decision.to_account_id))
                active = decision.to_account_id
            five[active] = min(five[active] + 1.0, 100.0)

        self.assertLessEqual(len(switches), 120 * 60 / self.config.ladder_rotation_seconds)
        gaps = [b[0] - a[0] for a, b in zip(switches, switches[1:])]
        self.assertTrue(
            all(gap * 60 >= self.config.ladder_rotation_seconds for gap in gaps),
            "ladder moved twice inside one rotation interval: %s" % switches,
        )

    def test_ladder_recovery_notifies_and_clears_flag(self):
        state = PolicyState(ladder_active={"claude": True})
        result = self.check("one", account("one", five=80), account("two", five=96), state=state)
        notices = decisions_of(result, NotifyDecision)
        self.assertEqual("ladder-recovery", notices[0].key)
        self.assertFalse(result.next_state.ladder_active["claude"])

    def test_invalid_claude_active_switches_to_healthy_peer_on_first_tick(self):
        """A stale/invalid pointer is corrected without waiting on unknown ticks."""
        result = self.check("missing", account("two", five=20), state=PolicyState(), now=NOW + 1)
        switches = decisions_of(result, SwitchDecision)
        self.assertEqual(1, len(switches))
        self.assertEqual("two", switches[0].to_account_id)
        self.assertTrue(switches[0].bypass_cooldown)

    def test_persistent_blindness_cannot_become_a_switch_storm(self):
        """A broken measurement path never gains switch authority over time."""
        state = PolicyState()
        switches = 0
        for tick in range(12):  # 12 minutes at a 60s poll
            result = self.check(
                "one",
                account("one", error="stale usage (2248s)"),
                account("two", five=0, weekly=10),
                state=state,
                now=NOW + tick * 60,
            )
            switches += len(decisions_of(result, SwitchDecision))
            state = result.next_state
        self.assertEqual(0, switches)

    def test_known_recovery_resets_unknown_streak_and_real_limit_still_switches(self):
        state = PolicyState()
        for tick in range(3):
            result = self.check(
                "one",
                account("one", error="network timeout"),
                account("two", five=0, weekly=10),
                state=state,
                now=NOW + tick * 60,
            )
            state = result.next_state
        result = self.check(
            "one",
            account(
                "one",
                five=100,
                weekly=10,
                observed_at=NOW + 180,
                probe_error="HTTP 429",
            ),
            account("two", five=0, weekly=10, observed_at=NOW + 180),
            state=state,
            now=NOW + 180,
        )
        self.assertEqual(4, result.next_state.unknown_active_ticks["claude"])
        self.assertEqual("two", decisions_of(result, SwitchDecision)[0].to_account_id)

    def test_unknown_active_does_not_switch_without_candidate(self):
        state = PolicyState(
            unknown_active_ticks={"claude": 2, "claude|missing": 2},
            unknown_active_accounts={"claude": "missing"},
        )
        result = self.check("missing", account("broken", error="collector error"), state=state)
        self.assertEqual([], decisions_of(result, SwitchDecision))
        self.assertEqual(3, result.next_state.unknown_active_ticks["claude"])

    def test_unknown_streak_resets_when_active_becomes_known(self):
        state = PolicyState(unknown_active_ticks={"claude": 2})
        result = self.check("one", account("one", five=20), account("two", five=30), state=state)
        self.assertEqual(0, result.next_state.unknown_active_ticks["claude"])

    def test_stale_usage_is_unknown_and_never_a_target(self):
        stale = account("two", five=20, observed_at=NOW - self.config.stale_max_seconds - 1)
        result = self.check("one", account("one", five=90), stale)
        self.assertEqual([], decisions_of(result, SwitchDecision))
        evaluation = next(item for item in result.accounts if item.account_id == "two")
        self.assertFalse(evaluation.known)
        self.assertIn("stale", evaluation.unknown_reason)

    def test_stale_confirmed_threshold_breach_remains_actionable(self):
        stale_100 = account(
            "one",
            five=100,
            weekly=10,
            observed_at=NOW - self.config.stale_max_seconds - 1,
        )
        result = self.check("one", stale_100, account("two", five=0, weekly=10))
        self.assertEqual("two", decisions_of(result, SwitchDecision)[0].to_account_id)

    def test_passed_reset_does_not_refresh_another_stale_window(self):
        result = self.check(
            "one",
            account(
                "one",
                five=100,
                weekly=20,
                five_resets_at=NOW + 300,
                weekly_resets_at=NOW + 86_400,
            ),
            account(
                "two",
                five=100,
                weekly=20,
                observed_at=NOW - 1_201,
                five_resets_at=NOW - 60,
                weekly_resets_at=NOW + 86_400,
            ),
        )

        target = next(item for item in result.accounts if item.account_id == "two")
        self.assertFalse(target.known)
        self.assertIn("stale usage", target.unknown_reason)
        self.assertEqual([], decisions_of(result, SwitchDecision))

    def test_passed_reset_refreshes_its_own_cached_window(self):
        result = self.check(
            "one",
            account("one", five=100, five_resets_at=NOW + 300),
            account(
                "two",
                five=100,
                observed_at=NOW - 1_200,
                five_resets_at=NOW - 60,
            ),
        )

        target = next(item for item in result.accounts if item.account_id == "two")
        self.assertTrue(target.known)
        self.assertTrue(target.healthy)
        self.assertEqual(0, target.five_hour_percent)
        self.assertEqual("two", decisions_of(result, SwitchDecision)[0].to_account_id)

    def test_collector_error_account_is_unknown_and_never_a_target(self):
        result = self.check("one", account("one", five=90), account("two", error="usageStatus=error"))
        self.assertEqual([], decisions_of(result, SwitchDecision))
        evaluation = next(item for item in result.accounts if item.account_id == "two")
        self.assertFalse(evaluation.known)
        self.assertIn("error", evaluation.unknown_reason)

    def test_harvest_switches_to_low_usage_weekly_window_resetting_in_22_hours(self):
        reset_at = NOW + 22 * 60 * 60
        result = self.check(
            "one",
            account("one", five=20, weekly=70),
            account("two", five=12, weekly=13, weekly_resets_at=reset_at),
        )

        switch = decisions_of(result, SwitchDecision)[0]
        notice = decisions_of(result, NotifyDecision)[0]
        self.assertEqual(("one", "two"), (switch.from_account_id, switch.to_account_id))
        self.assertFalse(switch.bypass_cooldown)
        self.assertTrue(switch.reason.startswith("harvest: weekly resets in 22"))
        self.assertIn("with 87", switch.reason)
        self.assertTrue(switch.reason.endswith("% left"))
        self.assertEqual("harvest:two:%s" % reset_at, notice.key)
        self.assertEqual(NOW, result.next_state.last_harvest_at["claude"])
        self.assertEqual(reset_at, result.next_state.harvested_resets["claude"]["two"])

    def test_harvest_does_not_fire_when_reset_is_beyond_harvest_window(self):
        result = self.check(
            "one",
            account("one", five=20, weekly=70),
            account(
                "two",
                five=12,
                weekly=13,
                weekly_resets_at=NOW + self.config.harvest_window_seconds + 1,
            ),
        )
        self.assertEqual([], decisions_of(result, SwitchDecision))

    def test_harvest_respects_provider_cooldown(self):
        state = PolicyState(
            last_harvest_at={"claude": NOW - self.config.harvest_cooldown_seconds + 1}
        )
        result = self.check(
            "one",
            account("one", five=20, weekly=70),
            account("two", five=12, weekly=13, weekly_resets_at=NOW + 22 * 60 * 60),
            state=state,
        )
        self.assertEqual([], decisions_of(result, SwitchDecision))

    def test_harvest_never_reuses_the_same_account_reset_after_cooldown(self):
        reset_at = NOW + 22 * 60 * 60
        first = self.check(
            "one",
            account("one", five=20, weekly=70),
            account("two", five=12, weekly=13, weekly_resets_at=reset_at),
        )
        later = NOW + self.config.harvest_cooldown_seconds + 1
        again = self.check(
            "one",
            account("one", five=20, weekly=70, observed_at=later),
            account("two", five=12, weekly=13, weekly_resets_at=reset_at, observed_at=later),
            state=first.next_state,
            now=later,
        )
        self.assertEqual([], decisions_of(again, SwitchDecision))

    def test_harvest_requires_every_five_hour_window_to_be_below_50_percent(self):
        result = self.check(
            "one",
            account("one", five=20, weekly=70),
            account("two", five=50, weekly=13, weekly_resets_at=NOW + 22 * 60 * 60),
        )
        self.assertEqual([], decisions_of(result, SwitchDecision))

    def test_active_harvest_target_stays_put_and_records_its_reset(self):
        active_reset = NOW + 10 * 60 * 60
        result = self.check(
            "one",
            account("one", five=12, weekly=13, weekly_resets_at=active_reset),
            account("two", five=12, weekly=13, weekly_resets_at=NOW + 12 * 60 * 60),
        )
        self.assertEqual([], decisions_of(result, SwitchDecision))
        self.assertIsInstance(result.decisions[-1], NoneDecision)
        self.assertEqual("active account is the harvest target", result.decisions[-1].reason)
        self.assertEqual(active_reset, result.next_state.harvested_resets["claude"]["one"])
        self.assertNotIn("claude", result.next_state.last_harvest_at)

    def test_red_switch_target_prefers_soonest_reset_over_lower_score(self):
        result = self.check(
            "one",
            account("one", five=91, weekly=20),
            account("lowest-score", five=10, weekly=10),
            account(
                "soonest-reset",
                five=20,
                weekly=20,
                weekly_resets_at=NOW + 22 * 60 * 60,
            ),
        )
        self.assertEqual("soonest-reset", decisions_of(result, SwitchDecision)[0].to_account_id)

    def test_red_switch_target_prefers_reset_far_beyond_harvest_window(self):
        # Regression (2026-07-16 live miss): a 44h-away weekly reset was
        # ranked as infinity because ranking was capped at the 24h harvest
        # window, so a slightly lower-score far-reset account won instead.
        result = self.check(
            "one",
            account("one", five=95, weekly=20),
            account("lowest-score-far-reset", five=4, weekly=2),
            account(
                "resets-in-44h",
                five=7,
                weekly=2,
                weekly_resets_at=NOW + 44 * 60 * 60,
            ),
        )
        self.assertEqual("resets-in-44h", decisions_of(result, SwitchDecision)[0].to_account_id)

    def test_red_switch_skips_soonest_reset_with_exhausted_five_hour(self):
        # Owner rule (2026-07-16): never switch TO an account whose 5h window
        # is mostly spent, even if its weekly resets soonest — pick the NEXT
        # soonest-reset rideable account instead.
        result = self.check(
            "one",
            account("one", five=96, weekly=20),
            account(
                "soonest-but-5h-dead",
                five=90,
                weekly=20,
                weekly_resets_at=NOW + 19 * 60 * 60,
            ),
            account(
                "next-soonest-rideable",
                five=5,
                weekly=1,
                weekly_resets_at=NOW + 44 * 60 * 60,
            ),
            account("far-reset-fresh", five=2, weekly=1),
        )
        self.assertEqual(
            "next-soonest-rideable", decisions_of(result, SwitchDecision)[0].to_account_id
        )

    def test_unknown_reset_is_not_harvestable_but_remains_a_healthy_threshold_target(self):
        no_harvest = self.check(
            "one",
            account("one", five=20, weekly=70),
            account("two", five=12, weekly=13),
        )
        self.assertEqual([], decisions_of(no_harvest, SwitchDecision))

        red_switch = self.check(
            "one",
            account("one", five=95, weekly=20),
            account("two", five=12, weekly=13),
        )
        self.assertEqual("two", decisions_of(red_switch, SwitchDecision)[0].to_account_id)

    def test_harvest_result_is_deterministic(self):
        inputs = snapshot(
            "one",
            account("one", five=20, weekly=70),
            account("two", five=12, weekly=13, weekly_resets_at=NOW + 22 * 60 * 60),
        )
        self.assertEqual(
            evaluate(inputs, PolicyState(), self.config, NOW),
            evaluate(inputs, PolicyState(), self.config, NOW),
        )

    def test_same_inputs_produce_identical_result(self):
        inputs = snapshot("one", account("one", weekly=96), account("two", five=30))
        state = PolicyState(last_switch_at={"claude": 1})
        self.assertEqual(
            evaluate(inputs, state, self.config, NOW),
            evaluate(inputs, state, self.config, NOW),
        )


HOUR = 3600.0
DAY = 86400.0


class LadderUsabilityTest(unittest.TestCase):
    """When all accounts are red, the ladder must ride an account that can
    actually serve — never one whose 5h session window is fully spent."""

    def setUp(self):
        self.config = PolicyConfig()

    def _acct(self, ident, five, weekly, fable):
        return AccountSnapshot(ident, (
            Window("fiveHour", five, WindowKind.FIVE_HOUR),
            Window("sevenDay", weekly, WindowKind.WEEKLY),
            Window("scoped:Fable", fable, WindowKind.WEEKLY, NOW + 6 * DAY),
        ), NOW)

    def test_ladder_skips_session_dead_account(self):
        # active (4) just exhausted 5h; slot1 is 5h-dead+Fable-free, slot2 is
        # 5h-free+Fable-dead. Must ride slot2 (can serve), not slot1 (useless).
        snap = ProviderSnapshot("claude", "4", (
            self._acct("1", 100, 32, 52),
            self._acct("2", 0, 67, 100),
            self._acct("4", 100, 25, 45),
        ))
        r = evaluate(snap, PolicyState(), self.config, NOW)
        sw = [d for d in r.decisions if isinstance(d, SwitchDecision)]
        self.assertTrue(sw)
        self.assertEqual("2", sw[0].to_account_id)

    def test_ladder_prefers_most_session_headroom(self):
        snap = ProviderSnapshot("claude", "3", (
            self._acct("1", 50, 90, 100),
            self._acct("2", 10, 90, 100),
            self._acct("3", 80, 90, 100),
        ))
        r = evaluate(snap, PolicyState(), self.config, NOW)
        sw = [d for d in r.decisions if isinstance(d, SwitchDecision)]
        self.assertEqual("2", sw[0].to_account_id)  # lowest 5h among usable

    def test_ladder_stays_serviceable_active_over_session_dead_only_alt(self):
        # active red-but-serviceable (5h 10%, weekly 99%); only alt is 5h-dead.
        # Must NOT trade a serviceable active for a useless one.
        snap = ProviderSnapshot("claude", "1", (
            self._acct("1", 10, 99, 100),
            self._acct("2", 100, 30, 100),
        ))
        r = evaluate(snap, PolicyState(), self.config, NOW)
        self.assertEqual([], [d for d in r.decisions if isinstance(d, SwitchDecision)])

    def test_observed_limit_flees_to_red_serviceable_when_no_healthy(self):
        # usage-limit observed; no healthy account, but a red-serviceable one
        # exists. Tier B may switch to it; Tier A is fresh-healthy only.
        snap = ProviderSnapshot("claude", "1", (
            replace(
                self._acct("1", 10, 60, 100),
                limit_observed=True,
                limit_last_resort_confirmed=True,
            ),
            self._acct("2", 20, 96, 100),  # red (weekly 96) but serviceable
        ), hard_limit_observed=True)
        r = evaluate(snap, PolicyState(), self.config, NOW)
        sw = [d for d in r.decisions if isinstance(d, SwitchDecision)]
        self.assertEqual("2", sw[0].to_account_id)

    def test_codex_weekly_only_account_stays_usable(self):
        # Codex reports only a weekly window (no 5h). With require_five_hour=False
        # it must remain KNOWN and switchable — never marked unknown.
        cfg = PolicyConfig(require_five_hour=False)
        snap = ProviderSnapshot("codex", "a", (
            AccountSnapshot("a", (Window("secondary", 99, WindowKind.WEEKLY),), NOW,
                            probe_succeeded_at=NOW, probe_allowed=True),
            AccountSnapshot("b", (Window("secondary", 20, WindowKind.WEEKLY),), NOW,
                            probe_succeeded_at=NOW, probe_allowed=True),
        ))
        r = evaluate(snap, PolicyState(), cfg, NOW)
        sw = [d for d in r.decisions if isinstance(d, SwitchDecision)]
        self.assertEqual("b", sw[0].to_account_id)  # red weekly → switch to healthy weekly

    def test_codex_5h_requirement_auto_disabled_by_default_config(self):
        # Even with the DEFAULT config (require_five_hour=True), a provider that
        # reports NO 5h window (Codex) must not have its accounts marked unknown.
        snap = ProviderSnapshot("codex", "a", (
            AccountSnapshot("a", (Window("secondary", 99, WindowKind.WEEKLY),), NOW,
                            probe_succeeded_at=NOW, probe_allowed=True),
            AccountSnapshot("b", (Window("secondary", 20, WindowKind.WEEKLY),), NOW,
                            probe_succeeded_at=NOW, probe_allowed=True),
        ))
        r = evaluate(snap, PolicyState(), PolicyConfig(), NOW)  # default: require True
        self.assertTrue(all(a.known for a in r.accounts))
        self.assertTrue([d for d in r.decisions if isinstance(d, SwitchDecision)])

    def test_codex_fallback_ranks_universal_headroom_before_unrelated_model_usage(self):
        def item(name, weekly, scoped=None):
            windows = [Window("weekly", weekly, WindowKind.WEEKLY, NOW+3600)]
            if scoped is not None:
                windows.append(Window("scoped:opus", scoped, WindowKind.WEEKLY, NOW+3600))
            return AccountSnapshot(name, tuple(windows), NOW, probe_allowed=True,
                probe_succeeded_at=NOW, probe_started_at=NOW)
        snapshot = ProviderSnapshot("codex", "source", (
            item("source", 100), item("room", 10, 99), item("almost-spent", 96)), hard_limit_observed=True)
        result = evaluate(snapshot, PolicyState(), PolicyConfig(require_five_hour=False), NOW)
        self.assertEqual(["room"], [d.to_account_id for d in result.decisions if isinstance(d, SwitchDecision)])

    def test_peer_wall_and_unknown_permission_never_become_codex_targets(self):
        config = PolicyConfig(weekly_threshold=95, require_five_hour=False)
        source = AccountSnapshot("source", (Window("weekly", 100, WindowKind.WEEKLY, NOW+3600),), NOW,
            probe_allowed=True, probe_succeeded_at=NOW, probe_started_at=NOW)
        for allowed, wall, used in ((True, True, 95), (True, True, 20), (None, False, 20)):
            peer = AccountSnapshot("peer", (Window("weekly", used, WindowKind.WEEKLY, NOW+3600),), NOW,
                probe_allowed=allowed, probe_succeeded_at=NOW, probe_started_at=NOW, limit_observed=wall)
            snap = ProviderSnapshot("codex", "source", (source, peer), hard_limit_observed=True)
            result = evaluate(snap, PolicyState(), config, NOW)
            self.assertFalse([d for d in result.decisions if isinstance(d, SwitchDecision)])
            self.assertIsNone(select_codex_target(snap, result.accounts, result.next_state, config, NOW,
                actual_limit_fallback=True))
            # Normal pressure selection must agree with execution as well.
            snap = replace(snap, accounts=(replace(source, windows=(Window("weekly", 96, WindowKind.WEEKLY, NOW+3600),)), peer), hard_limit_observed=False)
            result = evaluate(snap, PolicyState(), config, NOW)
            self.assertFalse([d for d in result.decisions if isinstance(d, SwitchDecision)])

    def test_proven_codex_wall_can_use_serviceable_pressure_fallback(self):
        """95% is proactive pressure, not the same as a 100% destination wall.

        The normal selector remains strict at the configured 95% threshold.
        Once Hi's current wall is proven, owner (5% remaining) is a valid
        fallback and must beat Admin (1% remaining), even if Admin's reset is
        earlier.  This is deliberately not a global threshold change.
        """
        config = PolicyConfig(weekly_threshold=95.0, require_five_hour=False)
        snapshot = ProviderSnapshot("codex", "hi", (
            AccountSnapshot(
                "hi", (Window("weekly", 100.0, WindowKind.WEEKLY, 2000.0),),
                NOW, probe_succeeded_at=NOW, probe_started_at=NOW,
                probe_allowed=True,
            ),
            AccountSnapshot(
                "gus", (Window("weekly", 95.0, WindowKind.WEEKLY, 3000.0),),
                NOW, probe_succeeded_at=NOW, probe_started_at=NOW,
                probe_allowed=True,
            ),
            AccountSnapshot(
                "admin", (Window("weekly", 99.0, WindowKind.WEEKLY, 1001.0),),
                NOW, probe_succeeded_at=NOW, probe_started_at=NOW,
                probe_allowed=True,
            ),
        ), hard_limit_observed=True)

        result = evaluate(snapshot, PolicyState(), config, NOW)
        switches = decisions_of(result, SwitchDecision)
        self.assertEqual(["gus"], [switch.to_account_id for switch in switches])

        normal = select_codex_target(
            snapshot, result.accounts, result.next_state, config, NOW,
        )
        self.assertIsNone(normal)
        fallback = select_codex_target(
            snapshot, result.accounts, result.next_state, config, NOW,
            actual_limit_fallback=True,
        )
        self.assertEqual("gus", fallback.account_id if fallback else None)
        evaluations = {item.account_id: item for item in result.accounts}
        self.assertFalse(codex_home_is_fresh_healthy(
            snapshot, evaluations["gus"], result.next_state, config, NOW,
        ))
        self.assertTrue(codex_home_is_fresh_healthy(
            snapshot, evaluations["gus"], result.next_state, config, NOW,
            actual_limit_fallback=True,
        ))

    def test_excluded_codex_active_switches_to_healthy_home_on_first_tick(self):
        """Duplicate/control exclusions are routing facts, not telemetry gaps."""
        snap = ProviderSnapshot("codex", "/h/duplicate", (
            AccountSnapshot("/h/duplicate", (), None, "duplicate of /h/healthy"),
            AccountSnapshot(
                "/h/healthy",
                (Window("secondary", 20, WindowKind.WEEKLY),),
                NOW,
                probe_succeeded_at=NOW,
                probe_allowed=True,
            ),
        ))
        result = evaluate(snap, PolicyState(), PolicyConfig(), NOW)
        switches = [d for d in result.decisions if isinstance(d, SwitchDecision)]
        self.assertEqual(1, len(switches))
        self.assertEqual("/h/healthy", switches[0].to_account_id)
        self.assertTrue(switches[0].bypass_cooldown)

    def test_scope_blocked_account_is_a_valid_escape_from_fully_blocked(self):
        # A: universal weekly 100% (serves nothing) = fully_blocked.
        # B: only scoped Fable 100%, 5h+weekly free (serves non-Fable) = NOT fully_blocked.
        # Must escape A -> B (not stay stuck), since B can serve something.
        snap = ProviderSnapshot("claude", "1", (
            AccountSnapshot("1", (Window("fiveHour", 10, WindowKind.FIVE_HOUR),
                                  Window("sevenDay", 100, WindowKind.WEEKLY)), NOW),
            AccountSnapshot("2", (Window("fiveHour", 50, WindowKind.FIVE_HOUR),
                                  Window("sevenDay", 50, WindowKind.WEEKLY),
                                  Window("scoped:Fable", 100, WindowKind.WEEKLY)), NOW),
        ))
        r = evaluate(snap, PolicyState(), self.config, NOW)
        sw = [d for d in r.decisions if isinstance(d, SwitchDecision)]
        self.assertTrue(sw)
        self.assertEqual("2", sw[0].to_account_id)

    def test_weekly_only_account_is_unknown_not_a_target(self):
        # An account with no 5h window (its session state is unknowable) must not
        # be a switch target — active red 5h, alt weekly-only must NOT be chosen.
        snap = ProviderSnapshot("claude", "1", (
            self._acct("1", 100, 20, 20),
            AccountSnapshot("2", (Window("sevenDay", 10, WindowKind.WEEKLY),), NOW),
        ))
        r = evaluate(snap, PolicyState(), self.config, NOW)
        self.assertEqual([], [d for d in r.decisions if isinstance(d, SwitchDecision)])

    def test_no_pingpong_between_two_weekly_maxed_accounts(self):
        # Both accounts: 5h free, weekly 100% (hard_limit, serviceable). The
        # forced path must NOT switch every tick (would ping-pong) — it defers
        # to the paced ladder, which also should not rotate to a no-better peer.
        acc = lambda i, five: AccountSnapshot(i, (
            Window("fiveHour", five, WindowKind.FIVE_HOUR),
            Window("sevenDay", 100, WindowKind.WEEKLY),
        ), NOW)
        snap = ProviderSnapshot("claude", "1", (acc("1", 20), acc("2", 30)))
        r = evaluate(snap, PolicyState(), self.config, NOW)
        sw = [d for d in r.decisions if isinstance(d, SwitchDecision)]
        # active (5h 20) is the lower-5h serviceable one → stays; no pointless move.
        self.assertEqual([], sw)

    def test_absent_active_does_not_fall_through_to_ladder(self):
        # Red peers do not turn missing active telemetry into switch authority.
        state = PolicyState(unknown_active_ticks={"claude": 2})
        snap = ProviderSnapshot("claude", "missing", (
            self._acct("2", 20, 96, 100),
            self._acct("3", 10, 97, 100),
        ))
        r = evaluate(snap, state, self.config, NOW)
        sw = [d for d in r.decisions if isinstance(d, SwitchDecision)]
        self.assertEqual([], sw)
        self.assertIn("no confirmed auth failure", r.decisions[-1].reason)


if __name__ == "__main__":
    unittest.main()
