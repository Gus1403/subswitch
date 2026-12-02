"""Seeded generative checks for the pure subscription failover policy.

These deliberately model the daemon's successful switch persistence: the
active identity changes only after a returned switch has landed.  A simulated
landing failure retains the old identity and rolls back the decision timestamp,
matching the daemon's retry contract.  That distinction is important here: a
test that merely edits ``active_account_id`` cannot find switch storms or a
failed landing that reuses somebody else's unknown-telemetry streak.
"""

import json
import random
import sys
import tempfile
import unittest
import urllib.error
from collections import defaultdict
from dataclasses import dataclass
from dataclasses import replace
from pathlib import Path
from typing import Dict, List, Mapping, NamedTuple, Optional, Sequence, Tuple
from unittest.mock import mock_open, patch

import tests.network_guard_bootstrap  # noqa: F401,E402


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "daemon"))

from policy import (  # noqa: E402
    AccountSnapshot,
    PolicyConfig,
    PolicyState,
    ProviderSnapshot,
    SwitchDecision,
    Window,
    WindowKind,
    evaluate,
)


PROVIDER = "claude"
SEQUENCE_COUNT = 3_000
FIRST_SEED = 74_000
TICK_SECONDS = 60.0


@dataclass
class FakeClock:
    """Deterministic injected wall+monotonic clock for scheduler invariants."""

    wall: float
    mono: Optional[float] = None
    boot_id: str = "invariant-boot"
    process_clock_id: str = "invariant-process"

    def __post_init__(self):
        if self.mono is None:
            self.mono = self.wall

    @property
    def now(self) -> float:
        return self.wall

    def now_wall(self) -> float:
        return self.wall

    def now_mono(self) -> float:
        return float(self.mono)

    def advance(self, seconds: float) -> float:
        self.wall += seconds
        self.mono = float(self.mono) + seconds
        return self.wall

    def jump_wall(self, seconds: float) -> float:
        self.wall += seconds
        return self.wall


class WindowObservation(NamedTuple):
    """Independent usage, freshness, and reset metadata for one window."""

    percent: int
    age_seconds: int
    resets_in_seconds: Optional[int]


@dataclass(frozen=True)
class ObservedWindow(Window):
    """Window-shaped policy input carrying generator-only observation time."""

    observed_at: float = 0.0


class Observation(NamedTuple):
    """One account's collector result for one generated tick."""

    kind: str
    five_hour: Optional[WindowObservation] = None
    weekly: Optional[WindowObservation] = None
    scoped: Optional[WindowObservation] = None
    probe_failure: str = ""


class GeneratedTick(NamedTuple):
    observations: Dict[str, Observation]
    landing_fails: bool = False
    identityless: bool = False
    expect_unlanded_retry: bool = False


def _known_observation(percent: int, resets_in_seconds: Optional[int] = 1_800) -> Observation:
    window = WindowObservation(percent, 0, resets_in_seconds)
    return Observation("known", window, window, window)


def _pressure_observations(
    account_ids: Sequence[str], active: str, best: str, other: str
) -> Dict[str, Observation]:
    """Three-plus known accounts with a different best target each call."""
    observations = {
        account_id: _known_observation(40 + index)
        for index, account_id in enumerate(account_ids)
    }
    observations[active] = _known_observation(100)
    observations[best] = _known_observation(0)
    observations[other] = _known_observation(20)
    return observations


PROBE_ERRORS = {
    "401": "HTTP 401",
    "429": "HTTP 429",
    "transport": "transport: timeout",
}


def _account(account_id: str, observation: Observation, now: float) -> AccountSnapshot:
    """Translate a generated collector observation into the real policy input."""
    probe_error = PROBE_ERRORS.get(observation.probe_failure)
    if observation.kind in {"known", "successful-probe"}:
        windows = []
        for name, kind, window in (
            ("fiveHour", WindowKind.FIVE_HOUR, observation.five_hour),
            ("sevenDay", WindowKind.WEEKLY, observation.weekly),
            ("scoped:Fable", WindowKind.WEEKLY, observation.scoped),
        ):
            if window is None:
                continue
            windows.append(
                ObservedWindow(
                    name,
                    window.percent,
                    kind,
                    None if window.resets_in_seconds is None
                    else now + window.resets_in_seconds,
                    now - window.age_seconds,
                )
            )
        observed_at = min(
            (window.observed_at for window in windows), default=now
        )
        return AccountSnapshot(
            account_id,
            tuple(windows),
            observed_at,
            probe_error=probe_error,
            valid_observation=probe_error is None,
            probe_succeeded_at=(
                observed_at if observation.kind == "successful-probe" else None
            ),
        )
    errors = {
        "unknown-429": "HTTP 429",
        "unknown-transport": "transport: timeout",
        "confirmed-401": "HTTP 401",
    }
    return AccountSnapshot(
        account_id,
        (),
        now,
        error=errors[observation.kind],
        probe_error=errors[observation.kind],
    )


def _is_unknown(observation: Observation) -> bool:
    return bool(observation.probe_failure) or observation.kind in {
        "unknown-429", "unknown-transport", "confirmed-401", "absent"
    }


def _is_healthy_target(
    account_id: str,
    observations: Mapping[str, Observation],
    state: PolicyState,
    config: PolicyConfig,
) -> bool:
    """A deliberately strong definition of eligible for forced-switch checks.

    The policy may use red-but-serviceable fallbacks.  For I4/I6 we require a
    fresh, below-threshold peer, so a failure means the policy dropped a clear
    escape route rather than merely disagreeing about a degraded fallback.
    """
    observation = observations.get(account_id)
    windows = _effective_windows(observation, config) if observation is not None else ()
    return (
        observation is not None
        and observation.kind in {"known", "successful-probe"}
        and not observation.probe_failure
        and bool(windows)
        and all(fresh and percent < threshold for percent, fresh, threshold in windows)
        and account_id not in state.auth_dead_accounts.get(PROVIDER, {})
    )


def _effective_windows(
    observation: Observation, config: PolicyConfig
) -> Tuple[Tuple[int, bool, float], ...]:
    """Return effective percent, per-window freshness, and threshold."""
    values = []
    for window, threshold in (
        (observation.five_hour, config.five_hour_threshold),
        (observation.weekly, config.weekly_threshold),
        (observation.scoped, config.weekly_threshold),
    ):
        if window is None:
            continue
        values.append(_effective_window(window, threshold, config))
    return tuple(values)


def _effective_window(
    window: WindowObservation, threshold: float, config: PolicyConfig
) -> Tuple[int, bool, float]:
    reset_since_observation = (
        window.resets_in_seconds is not None
        and window.resets_in_seconds <= 0
        and window.age_seconds > abs(window.resets_in_seconds)
    )
    effective_percent = 0 if reset_since_observation else window.percent
    effective_age = (
        abs(window.resets_in_seconds or 0)
        if reset_since_observation else window.age_seconds
    )
    return (
        effective_percent,
        effective_age <= config.stale_max_seconds,
        threshold,
    )


def _trace(sequence: Sequence[GeneratedTick]) -> List[dict]:
    """Compact but complete, assertion-friendly rendering of an input sequence."""
    return [
        {
            "landing_fails": tick.landing_fails,
            "identityless": tick.identityless,
            "expect_unlanded_retry": tick.expect_unlanded_retry,
            "accounts": {
                account_id: (
                    observation.kind,
                    observation.five_hour,
                    observation.weekly,
                    observation.scoped,
                    observation.probe_failure,
                )
                for account_id, observation in sorted(tick.observations.items())
            },
        }
        for tick in sequence
    ]


class PolicyInvariantTest(unittest.TestCase):
    """Randomized contract tests with reproducible seeds and full failure traces."""

    def _generated_sequence(
        self, seed: int, account_ids: Sequence[str]
    ) -> Tuple[PolicyConfig, List[GeneratedTick]]:
        rng = random.Random(seed)
        config = PolicyConfig(
            cooldown_seconds=float(rng.choice((120, 180, 240, 300))),
            unknown_ticks=3,
            harvest_enabled=False,
        )
        kinds = (
            "known",
            "unknown-429",
            "unknown-transport",
            "confirmed-401",
            "absent",
            "successful-probe",
        )
        sequence = []
        for _ in range(rng.randint(1, 40)):
            observations = {}
            for account_id in account_ids:
                kind = rng.choice(kinds)
                success_age = rng.randint(0, 1_800) if kind == "successful-probe" else None

                def generated_window() -> WindowObservation:
                    return WindowObservation(
                        rng.randint(0, 100),
                        success_age if success_age is not None
                        else rng.choice((0, 0, 0, 1_200, 1_800)),
                        rng.choice((-1_800, -60, 60, 1_800, None)),
                    )

                # Cached usage and a current probe failure are independent
                # facts. In particular, a cached 0--100% record can coexist
                # with a 401, 429, or transport failure on the same tick.
                probe_failure = (
                    rng.choice(("", "", "", "401", "429", "transport"))
                    if kind == "known" else ""
                )
                if kind in {"known", "successful-probe"}:
                    observations[account_id] = Observation(
                        kind,
                        generated_window(),
                        generated_window(),
                        generated_window(),
                        probe_failure,
                    )
                else:
                    observations[account_id] = Observation(kind)
            # A failed landing is an execution outcome, not an edited active
            # identity.  It must leave the persisted active account unchanged.
            sequence.append(GeneratedTick(observations, rng.randrange(10) == 0))
        # Fixed-seed prefixes make each newly modeled edge deterministic while
        # retaining the randomized tail that exercises interactions afterward.
        if seed == FIRST_SEED:
            active = account_ids[0]
            target = account_ids[1]
            absent_latched = [
                GeneratedTick(
                    {
                        active: Observation(
                            "known", WindowObservation(10, 0, 1_800),
                            WindowObservation(10, 0, 1_800),
                            WindowObservation(10, 0, 1_800), "401",
                        ),
                        target: Observation(
                            "known", WindowObservation(5, 0, 1_800),
                            WindowObservation(5, 0, 1_800),
                            WindowObservation(5, 0, 1_800),
                        ),
                    },
                )
            ]
            absent_latched.extend(
                GeneratedTick(
                    {
                        active: Observation("absent"),
                        target: Observation(
                            "known", WindowObservation(5, 0, 1_800),
                            WindowObservation(5, 0, 1_800),
                            WindowObservation(5, 0, 1_800),
                        ),
                    },
                )
                for _ in range(6)
            )
            sequence = absent_latched + sequence
        elif seed == FIRST_SEED + 1:
            active = account_ids[0]
            target = account_ids[1]
            sequence.insert(
                0,
                GeneratedTick(
                    {
                        active: Observation(
                            "known", WindowObservation(100, 0, 1_800),
                            WindowObservation(100, 0, 1_800),
                            WindowObservation(100, 0, 1_800),
                        ),
                        target: Observation(
                            "known", WindowObservation(100, 1_200, -60),
                            WindowObservation(100, 1_200, -60),
                            WindowObservation(100, 1_200, -60),
                        ),
                    },
                ),
            )
        elif seed == FIRST_SEED + 2:
            active = account_ids[0]
            target = account_ids[1]
            sequence[0:0] = [
                GeneratedTick(
                    {
                        active: Observation(
                            "known", WindowObservation(10, 0, 1_800),
                            WindowObservation(10, 0, 1_800),
                            WindowObservation(10, 0, 1_800), "401",
                        ),
                        target: Observation(
                            "known", WindowObservation(5, 0, 1_800),
                            WindowObservation(5, 0, 1_800),
                            WindowObservation(5, 0, 1_800),
                        ),
                    },
                ),
                GeneratedTick(
                    {
                        active: Observation(
                            "successful-probe", WindowObservation(10, 0, 1_800),
                            WindowObservation(10, 0, 1_800),
                            WindowObservation(10, 0, 1_800),
                        ),
                        target: Observation(
                            "known", WindowObservation(5, 0, 1_800),
                            WindowObservation(5, 0, 1_800),
                            WindowObservation(5, 0, 1_800),
                        ),
                    },
                ),
            ]
        elif seed == FIRST_SEED + 3:
            active = account_ids[0]
            first, second = account_ids[1:3]
            # I5: failed A->B then A->C. The retry window belongs to source A,
            # so changing the best destination must not bypass it.
            sequence[0:0] = [
                GeneratedTick(
                    _pressure_observations(account_ids, active, first, second), True
                ),
                GeneratedTick(
                    _pressure_observations(account_ids, active, second, first), True
                ),
            ]
        elif seed == FIRST_SEED + 4:
            active, target, other = account_ids[:3]
            sequence[0:0] = [
                GeneratedTick(
                    _pressure_observations(account_ids, active, target, other), True
                ),
                GeneratedTick(
                    {account_id: Observation("absent") for account_id in account_ids},
                    identityless=True,
                ),
                GeneratedTick(
                    _pressure_observations(account_ids, active, target, other), True
                ),
            ]
        elif seed == FIRST_SEED + 5:
            active, stale_target, healthy_target = account_ids[:3]
            sequence.insert(
                0,
                GeneratedTick(
                    {
                        active: Observation(
                            "known", WindowObservation(100, 0, 1_800),
                            WindowObservation(10, 0, 1_800),
                            WindowObservation(10, 0, 1_800),
                        ),
                        stale_target: Observation(
                            "known", WindowObservation(100, 1_800, -60),
                            WindowObservation(100, 3_600, -1_800),
                            WindowObservation(100, 3_600, -1_800),
                        ),
                        healthy_target: Observation(
                            "known", WindowObservation(10, 0, None),
                            WindowObservation(10, 0, None),
                            WindowObservation(10, 0, None),
                        ),
                        **{
                            account_id: Observation(
                                "known", WindowObservation(20, 0, None),
                                WindowObservation(20, 0, None),
                                WindowObservation(20, 0, None),
                            )
                            for account_id in account_ids[3:]
                        },
                    }
                ),
            )
        elif seed == FIRST_SEED + 6:
            active, target = account_ids[:2]
            sequence[0:0] = [
                GeneratedTick(
                    {
                        active: Observation(
                            "known", WindowObservation(10, 0, 1_800),
                            WindowObservation(10, 0, 1_800),
                            WindowObservation(10, 0, 1_800), "401",
                        ),
                        target: _known_observation(5),
                    },
                ),
                GeneratedTick(
                    {
                        active: Observation(
                            "successful-probe", WindowObservation(10, 120, 1_800),
                            WindowObservation(10, 120, 1_800),
                            WindowObservation(10, 120, 1_800),
                        ),
                        target: _known_observation(5),
                    },
                ),
            ]
        elif seed == FIRST_SEED + 7:
            # I5: an all-red ladder attempt fails at t0. The daemon rolls the
            # 900s ladder clock back but retains the source attempt timestamp,
            # so the retry is due at the 300s cooldown, not the ladder interval.
            config = replace(config, cooldown_seconds=300.0)
            active = account_ids[0]
            all_red = {
                account_id: _known_observation(99) for account_id in account_ids
            }
            all_red[active] = _known_observation(100)
            sequence[0:0] = [
                GeneratedTick(
                    dict(all_red),
                    landing_fails=True,
                    expect_unlanded_retry=(tick == 5),
                )
                for tick in range(6)
            ]
        for tick in sequence:
            for account_id in account_ids:
                tick.observations.setdefault(account_id, Observation("absent"))
        return config, sequence

    def _assert_sequence(self, seed: int) -> None:
        rng = random.Random(seed ^ 0x5EED)
        account_ids = tuple("acct-%d" % number for number in range(rng.randint(3, 4)))
        config, sequence = self._generated_sequence(seed, account_ids)
        full_trace = _trace(sequence)
        now = float(seed)
        active = account_ids[0]
        # Random initial cooldown state, including a switch that is still in its
        # cooldown window.  The active account itself only changes after an
        # executed/persisted switch below.
        initial_age = rng.randrange(0, int(config.cooldown_seconds) + 121)
        state = PolicyState(last_switch_at={PROVIDER: now - initial_age})
        switch_attempts: List[Tuple[float, str, str, bool, bool]] = []
        qualifying_unknown_ticks = 0

        def check(condition: bool, tick: int, invariant: str, detail: str = "") -> None:
            self.assertTrue(
                condition,
                "%s failed; seed=%d tick=%d active=%s %s\nfull tick sequence=%r"
                % (invariant, seed, tick, active, detail, full_trace),
            )

        for tick, generated_tick in enumerate(sequence):
            observations = generated_tick.observations
            landing_fails = generated_tick.landing_fails
            now += TICK_SECONDS
            prior_state = state
            present = tuple(
                _account(account_id, observation, now)
                for account_id, observation in observations.items()
                if observation.kind != "absent"
            )
            result = evaluate(
                ProviderSnapshot(
                    PROVIDER,
                    "" if generated_tick.identityless else active,
                    present,
                ),
                state,
                config,
                now,
            )
            switches = [
                decision for decision in result.decisions
                if isinstance(decision, SwitchDecision)
            ]
            active_observation = observations[active]

            # I1: an active account known to be below every threshold does not
            # move merely because peers have different measurements.
            active_evaluation = next(
                (account for account in result.accounts if account.account_id == active),
                None,
            )
            active_known_below_threshold = (
                active_evaluation is not None
                and active_evaluation.known
                and active_evaluation.five_hour_percent is not None
                and active_evaluation.five_hour_percent < config.five_hour_threshold
                and (active_evaluation.weekly_percent is None
                     or active_evaluation.weekly_percent < config.weekly_threshold)
                and (active_evaluation.scoped_percent is None
                     or active_evaluation.scoped_percent < config.weekly_threshold)
                and active not in result.next_state.auth_dead_accounts.get(PROVIDER, {})
            )
            if active_known_below_threshold and not _is_unknown(active_observation) and not generated_tick.identityless:
                check(not switches, tick, "I1", "healthy active emitted a switch")

            # I2: unknown telemetry needs confirmed auth death or bounded
            # decay with cached pressure/elapsed absence. A non-empty
            # active ID absent from the collector is different: it is an
            # invalid pointer and I20 repairs it immediately when a healthy
            # peer exists.  The expected streak is calculated before evaluate
            # resets it after a decision.
            invalid_active_pointer = (
                active_observation.kind == "absent"
                and not generated_tick.identityless
            )
            if _is_unknown(active_observation) and not invalid_active_pointer:
                previous_owner = state.unknown_active_accounts.get(PROVIDER)
                expected_streak = (
                    state.unknown_active_ticks.get(PROVIDER, 0) + 1
                    if previous_owner == active else 1
                )
                for switch in switches:
                    if (
                        active_evaluation is not None
                        and active_evaluation.known
                        and active_evaluation.red
                    ):
                        # A current probe can fail while an independently aged
                        # cached window retains an authoritative threshold
                        # breach. The cached breach, not UNKNOWN, drives this.
                        continue
                    confirmed_auth_dead = (
                        active in result.next_state.auth_dead_accounts.get(PROVIDER, {})
                    )
                    source = next((a for a in present if a.account_id == active), None)
                    pressure_cache = source is not None and any(
                        w.used_percent >= (config.five_hour_threshold
                                           if w.kind == WindowKind.FIVE_HOUR else config.weekly_threshold)
                        and (w.resets_at is None or w.resets_at > now)
                        for w in source.windows
                    )
                    absent_since = state.unknown_active_since.get(PROVIDER + "|" + active, now)
                    last_data = source.observed_at if source is not None else None
                    decay_ready = expected_streak >= config.unknown_ticks and (
                        pressure_cache or now - min(absent_since, last_data if last_data is not None else now)
                        >= config.stale_max_seconds * config.unknown_ticks
                    )
                    check(
                        confirmed_auth_dead or decay_ready,
                        tick,
                        "I2",
                        "unknown telemetry switched without confirmed auth failure or bounded decay; "
                        "streak=%d owner=%r" % (expected_streak, previous_owner),
                    )

            # I3: an account latched auth-dead is never a switch target.
            for switch in switches:
                check(
                    switch.to_account_id not in result.next_state.auth_dead_accounts.get(PROVIDER, {}),
                    tick,
                    "I3",
                    "selected auth-dead target %s" % switch.to_account_id,
                )

            # I4: while a latched active remains UNKNOWN (including being absent
            # from the collector list) and a plainly healthy target remains
            # available, the first failover must be offered within unknownTicks
            # ticks. Only a prior unlanded attempt may defer a retry. Count only
            # uninterrupted qualifying ticks; success, target loss, or an actual
            # landing starts a new run.
            healthy_peer_exists = any(
                account_id != active
                and _is_healthy_target(
                    account_id, observations, result.next_state, config
                )
                for account_id in account_ids
            )
            if (
                _is_unknown(active_observation)
                and active in result.next_state.auth_dead_accounts.get(PROVIDER, {})
                and healthy_peer_exists
            ):
                qualifying_unknown_ticks += 1
            else:
                qualifying_unknown_ticks = 0
            retry_attempt = state.unlanded_switch_attempts.get(PROVIDER)
            retry_elapsed = float("inf")
            if (
                isinstance(retry_attempt, (list, tuple))
                and len(retry_attempt) == 3
                and retry_attempt[0] == active
            ):
                retry_elapsed = now - float(retry_attempt[2])
            if (
                qualifying_unknown_ticks >= config.unknown_ticks
                and retry_elapsed >= config.cooldown_seconds
            ):
                check(bool(switches), tick, "I4", "eligible auth failover was trapped")

            # I8: freshness belongs to each window. A recent reset may refresh
            # that window's inferred zero, but must never refresh a stale
            # observation (including an older reset-inferred zero) elsewhere.
            stale_window_ids = set()
            for account_id, observation in observations.items():
                if observation.kind not in {"known", "successful-probe"}:
                    continue
                windows = _effective_windows(observation, config)
                if windows and any(not fresh for _percent, fresh, _threshold in windows):
                    stale_window_ids.add(account_id)
                    evaluation = next(
                        (item for item in result.accounts if item.account_id == account_id),
                        None,
                    )
                    check(
                        evaluation is None or not evaluation.healthy,
                        tick,
                        "I8",
                        "stale window on %s became eligible" % account_id,
                    )
            # I9: positive evidence is ordered by its observation time, not the
            # collection tick. Newer success clears the latch and streak; older
            # cached success retains both so confirmed-auth failover can proceed.
            if (
                active_observation.kind == "successful-probe"
                and active in state.auth_dead_accounts.get(PROVIDER, {})
            ):
                observed_at = min(
                    now - window.age_seconds
                    for window in (
                        active_observation.five_hour,
                        active_observation.weekly,
                        active_observation.scoped,
                    )
                    if window is not None
                )
                latch_at = state.auth_dead_at.get(PROVIDER, {}).get(active, float("-inf"))
                if observed_at > latch_at:
                    check(
                        active not in result.next_state.auth_dead_accounts.get(PROVIDER, {}),
                        tick,
                        "I9",
                        "newer successful observation retained auth-dead latch",
                    )
                else:
                    check(
                        active in result.next_state.auth_dead_accounts.get(PROVIDER, {}),
                        tick,
                        "I9",
                        "older successful observation cleared auth-dead latch",
                    )

            # I6: a confirmed 100% universal observation is authoritative
            # whenever there is a plainly healthy target. This includes cache
            # records generated at age 1,200/1,800s, beyond the 900s window.
            active_is_confirmed_100 = (
                active_observation.kind in {"known", "successful-probe"}
                and any(
                    percent == 100 and fresh
                    for window, threshold in (
                        (active_observation.five_hour, config.five_hour_threshold),
                        (active_observation.weekly, config.weekly_threshold),
                    )
                    if window is not None
                    for percent, fresh, _threshold in (
                        _effective_window(window, threshold, config),
                    )
                )
            )
            if active_is_confirmed_100 and healthy_peer_exists:
                check(
                    bool(switches) or any(
                        "retry after unlanded switch, next in " in decision.reason
                        for decision in result.decisions
                    ),
                    tick,
                    "I6",
                    "100% active lost its escape route",
                )

            # I7 is checked against the daemon's active identity *at evaluation
            # time*.  The following landing step may change active, and the next
            # policy tick will then reset owner/streak before it can be reused.
            owner = result.next_state.unknown_active_accounts.get(PROVIDER, "")
            check(
                owner in ("", active),
                tick,
                "I7",
                "streak owner=%r crossed from active=%r" % (owner, active),
            )

            # Apply the daemon outcome. A switch decision is an attempt; only a
            # landed attempt is a successful switch. I5 counts bypass and
            # non-bypass attempts alike: after an attempt from source A does not
            # land, every retry from A is cooldown-paced regardless of target.
            if generated_tick.expect_unlanded_retry:
                retry_attempt = state.unlanded_switch_attempts.get(PROVIDER)
                check(
                    isinstance(retry_attempt, (list, tuple))
                    and len(retry_attempt) == 3
                    and retry_attempt[0] == active,
                    tick,
                    "I5",
                    "expected prior unlanded attempt is missing",
                )
                check(
                    now - float(retry_attempt[2]) == config.cooldown_seconds,
                    tick,
                    "I5",
                    "retry window was not exactly one cooldown",
                )
                check(
                    bool(switches),
                    tick,
                    "I5",
                    "all-red failed landing did not retry at cooldown",
                )
            for switch in switches:
                landed = not landing_fails
                prior_same_source = [
                    attempt for attempt in switch_attempts
                    if attempt[1] == switch.from_account_id
                ]
                if prior_same_source and not prior_same_source[-1][4]:
                    prior = prior_same_source[-1][0]
                    check(
                        now - prior >= config.cooldown_seconds,
                        tick,
                        "I5",
                        "unlanded attempt at %.0f retried at %.0f"
                        % (prior, now),
                    )
                if switch.reason.startswith("confirmed auth failure"):
                    if prior_same_source and not prior_same_source[-1][4]:
                        check(
                            not switch.bypass_cooldown,
                            tick,
                            "I5",
                            "auth retry bypassed the per-source throttle",
                        )
                    else:
                        check(
                            switch.bypass_cooldown,
                            tick,
                            "I5",
                            "first confirmed-auth attempt did not bypass cooldown",
                        )
                switch_attempts.append(
                    (
                        now,
                        switch.from_account_id,
                        switch.to_account_id,
                        switch.bypass_cooldown,
                        landed,
                    )
                )

                if landed and not switch.bypass_cooldown:
                    for (
                        prior,
                        _prior_from,
                        _prior_to,
                        _prior_bypass,
                        prior_landed,
                    ) in switch_attempts[:-1]:
                        if prior_landed:
                            check(
                                now - prior >= config.cooldown_seconds,
                                tick,
                                "I5",
                                "landed switch at %.0f followed by normal switch at %.0f"
                                % (prior, now),
                            )

            state = result.next_state
            if switches and not landing_fails:
                switch = switches[0]
                active = switch.to_account_id
                landed_ticks = dict(state.unknown_active_ticks)
                landed_ticks[PROVIDER] = 0
                for key in tuple(landed_ticks):
                    if key.startswith(PROVIDER + "|"):
                        landed_ticks[key] = 0
                landed_baselines = dict(state.unknown_active_baselines)
                landed_baselines[PROVIDER] = 0
                landed_owners = dict(state.unknown_active_accounts)
                landed_owners[PROVIDER] = active
                state = replace(
                    state,
                    unknown_active_ticks=landed_ticks,
                    unknown_active_baselines=landed_baselines,
                    unknown_active_accounts=landed_owners,
                )
                qualifying_unknown_ticks = 0
            elif switches:
                # Mirror the daemon's failed-landing persistence exactly: keep
                # transition flags/counters and the per-source attempt stamped
                # by this evaluation, but roll every action clock back. We do
                # not alter ``active`` because the switch did not land.
                state = replace(
                    state,
                    last_switch_at=prior_state.last_switch_at,
                    last_ladder_rotation_at=prior_state.last_ladder_rotation_at,
                    last_harvest_at=prior_state.last_harvest_at,
                    harvested_resets=prior_state.harvested_resets,
                    unlanded_switch_attempts=state.unlanded_switch_attempts,
                )
                # The policy did offer an escape, so this run is not a trap;
                # the next retry must earn a fresh same-owner streak.
                qualifying_unknown_ticks = 0

    def test_seeded_policy_invariants(self):
        """3,000 fixed-seed sequences, each with randomized policy ticks."""
        for seed in range(FIRST_SEED, FIRST_SEED + SEQUENCE_COUNT):
            with self.subTest(seed=seed):
                self._assert_sequence(seed)

    def test_non_evidence_policy_support_preserves_unknown_counter(self):
        """Pure-policy support for the runtime I18 path below."""
        for seed in range(201_000, 202_000):
            with self.subTest(seed=seed):
                rng = random.Random(seed)
                config = PolicyConfig(unknown_ticks=3)
                state = PolicyState()
                now = float(seed)
                earned = 0
                unknown_events = rng.randint(config.unknown_ticks, 8)
                for event in range(unknown_events):
                    now += TICK_SECONDS
                    active = AccountSnapshot(
                        "active",
                        (
                            Window("fiveHour", 12.0, WindowKind.FIVE_HOUR),
                            Window("sevenDay", 13.0, WindowKind.WEEKLY, now + 10 * 3600),
                        ),
                        now,
                        probe_error="HTTP 429",
                        valid_observation=False,
                    )
                    target = AccountSnapshot(
                        "target",
                        (
                            Window("fiveHour", 12.0, WindowKind.FIVE_HOUR),
                            Window("sevenDay", 13.0, WindowKind.WEEKLY, now + 12 * 3600),
                        ),
                        now,
                    )
                    result = evaluate(
                        ProviderSnapshot(PROVIDER, "active", (active, target)),
                        state,
                        config,
                        now,
                    )
                    earned = min(earned + 1, config.unknown_ticks)
                    self.assertEqual(
                        earned,
                        result.next_state.unknown_active_ticks[PROVIDER],
                        "I18 unknown observation lost its streak; seed=%d event=%d"
                        % (seed, event),
                    )
                    state = result.next_state

                    for _ in range(rng.randint(1, 4)):
                        now += TICK_SECONDS
                        cached_active = AccountSnapshot(
                            "active",
                            (
                                Window("fiveHour", 12.0, WindowKind.FIVE_HOUR),
                                Window(
                                    "sevenDay", 13.0, WindowKind.WEEKLY, now + 10 * 3600
                                ),
                            ),
                            now,
                            valid_observation=False,
                        )
                        cached_target = AccountSnapshot(
                            "target",
                            (
                                Window("fiveHour", 12.0, WindowKind.FIVE_HOUR),
                                Window(
                                    "sevenDay", 13.0, WindowKind.WEEKLY, now + 12 * 3600
                                ),
                            ),
                            now,
                        )
                        result = evaluate(
                            ProviderSnapshot(
                                PROVIDER, "active", (cached_active, cached_target)
                            ),
                            state,
                            config,
                            now,
                        )
                        self.assertEqual(
                            "active account is the harvest target",
                            result.decisions[-1].reason,
                            "I18 fixture must exercise the non-evidence harvest stay; "
                            "seed=%d event=%d" % (seed, event),
                        )
                        self.assertEqual(
                            earned,
                            result.next_state.unknown_active_ticks[PROVIDER],
                            "I18 non-evidence stay reset streak; seed=%d event=%d"
                            % (seed, event),
                        )
                        state = result.next_state
                self.assertGreaterEqual(
                    state.unknown_active_ticks[PROVIDER],
                    config.unknown_ticks,
                    "I18 did not reach unknownTicks; seed=%d" % seed,
                )

    def test_confirmed_active_wall_policy_support_always_escapes(self):
        """Pure-policy support for the runtime I19 path below."""
        for seed in range(202_000, 203_000):
            with self.subTest(seed=seed):
                rng = random.Random(seed)
                now = float(seed)
                reset_at = now + rng.randint(60, 12 * 3600)
                active = AccountSnapshot(
                    "active",
                    (
                        Window("fiveHour", float(rng.randrange(0, 40)), WindowKind.FIVE_HOUR),
                        Window("sevenDay", float(rng.randrange(0, 40)), WindowKind.WEEKLY),
                    ),
                    now,
                    limit_observed=True,
                    limit_resets_at=reset_at,
                )
                healthy = AccountSnapshot(
                    "healthy",
                    (
                        Window("fiveHour", float(rng.randrange(0, 70)), WindowKind.FIVE_HOUR),
                        Window("sevenDay", float(rng.randrange(0, 70)), WindowKind.WEEKLY),
                    ),
                    now,
                )
                result = evaluate(
                    ProviderSnapshot(PROVIDER, "active", (active, healthy)),
                    PolicyState(last_switch_at={PROVIDER: now}),
                    PolicyConfig(),
                    now,
                )
                switches = [
                    decision for decision in result.decisions
                    if isinstance(decision, SwitchDecision)
                ]
                self.assertEqual(1, len(switches), "I19 active wall stayed; seed=%d" % seed)
                self.assertEqual(
                    ("active", "healthy"),
                    (switches[0].from_account_id, switches[0].to_account_id),
                    "I19 active wall picked the wrong target; seed=%d" % seed,
                )
                self.assertEqual(
                    reset_at,
                    result.next_state.exhausted["active"]["resetAt"],
                    "I19 wall reset was not latched; seed=%d" % seed,
                )

    def test_i9_fresh_cswap_ok_clears_auth_dead_latch(self):
        """Fresh cswap success is positive auth evidence in the same tick."""
        import subswitchd

        seed = FIRST_SEED + 2
        now = float(seed)
        payload = {
            "activeAccountNumber": 1,
            "accounts": [
                {
                    "number": 1,
                    "usageStatus": "ok",
                    "usageAgeSeconds": 0,
                    "usage": {
                        "fiveHour": {"pct": 10},
                        "sevenDay": {"pct": 20},
                    },
                }
            ],
        }

        class QuietLog:
            def write(self, *_args, **_kwargs):
                pass

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch.multiple(
                subswitchd, **subswitchd.subswitch_paths(root)
            ), patch.object(
                subswitchd,
                "run_command",
                return_value=(0, json.dumps(payload), ""),
            ):
                snapshot = subswitchd.collect_claude(
                    {"directFallback": False, "planGuard": False}, now, QuietLog()
                )
        state = PolicyState(
            auth_dead_accounts={PROVIDER: {"1": True}},
            auth_dead_at={PROVIDER: {"1": now - 1}},
        )
        result = evaluate(snapshot, state, PolicyConfig(), now)
        self.assertNotIn(
            "1",
            result.next_state.auth_dead_accounts.get(PROVIDER, {}),
            "I9 failed; seed=%d sequence=%r"
            % (seed, [{"usageStatus": "ok", "usageAgeSeconds": 0}]),
        )


class ClaudeRuntimeWallInvariantTest(unittest.TestCase):
    """I18/I19 drive the production tick, executor, and mutable cswap pointer."""

    UUID = "123e4567-e89b-12d3-a456-426614174000"

    class QuietLog:
        def write(self, *_args, **_kwargs):
            pass

    def _config(self):
        return {
            "enforce": True,
            "notify": False,
            "watcher": {"resumeMode": "enforce"},
            "probing": {
                "directMinIntervalSeconds": 900,
                "http429BackoffSeconds": 3600,
            },
            "claude": {
                "enabled": True,
                "identityGuard": False,
                "planGuard": False,
                "directFallback": False,
                "staleMaxSeconds": 900,
                "unknownTicks": 3,
                "harvest": {"enabled": False},
                "watcher": {"autoResume": False},
            },
            "codex": {"enabled": False},
        }

    @staticmethod
    def _account(slot, status="ok", age=0, five=10, weekly=10):
        record = {
            "number": slot,
            "email": "slot-%s@example.test" % slot,
            "usageStatus": status,
            "usageAgeSeconds": age,
        }
        if status == "ok":
            record["usage"] = {
                "fiveHour": {
                    "pct": five, "resetsAt": "2099-01-01T00:00:00Z"
                },
                "sevenDay": {
                    "pct": weekly, "resetsAt": "2099-01-08T00:00:00Z"
                },
            }
        return record

    def _tick(self, subswitchd, root, seed, payload, state, wall_hits=(),
              dry_run=False, switch_outcome="landed", valid_token_slots=()):
        state_path = root / "state.json"
        now = float(seed * 10)
        capture = (
            Path(__file__).resolve().parent / "fixtures" /
            "claude-two-sample-banner.txt"
        ).read_text(encoding="utf-8")
        wall_hit = wall_hits[0] if wall_hits else None
        if wall_hit and wall_hit.get("lastResortConfirmed"):
            fingerprint = subswitchd.claude_limit_fingerprint(capture, 100, now)
            state.setdefault("claudePanes", {})["%1"] = {
                "consecutiveWallFingerprint": fingerprint,
                "consecutiveWallSamples": 1,
            }
        state_path.write_text(
            json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        switch_commands = []

        def command(arguments, **_kwargs):
            if len(arguments) > 1 and arguments[1] == "list-panes":
                listing = (
                    "%1\t77\tclaude\t100\tforge\tshell-1\t/work\t@old\n"
                    if wall_hit else ""
                )
                return 0, listing, ""
            if arguments[:2] == ["tmux", "capture-pane"]:
                return 0, capture, ""
            if arguments[:2] == ["cswap", "switch"]:
                switch_commands.append(list(arguments))
                target = int(arguments[2])
                if switch_outcome == "failed":
                    return 1, "", "credential lock busy"
                if switch_outcome == "landed":
                    payload["activeAccountNumber"] = target
                return 0, json.dumps({
                    "activeAccountNumber": payload["activeAccountNumber"]
                }), ""
            return 0, "", ""

        with patch.multiple(
            subswitchd, **subswitchd.subswitch_paths(root)
        ), patch.object(
            subswitchd, "run_command", side_effect=command
        ), patch.object(
            subswitchd, "_run_claude_roster",
            side_effect=lambda: (0, json.dumps(payload), ""),
        ), patch.object(
            subswitchd, "_pane_claude_info",
            return_value={
                "home": str((wall_hit or {}).get("home") or ""),
                "pids": ["77"], "claudePid": "77", "directChildPids": [],
            },
        ), patch.object(
            subswitchd, "claude_live_uuid", return_value=("", None)
        ), patch.object(
            subswitchd, "_claude_home_access_token",
            side_effect=lambda _config, slot, _now: (
                "token-%s" % slot if str(slot) in set(valid_token_slots) else None
            ),
        ), patch.object(
            subswitchd, "scan_invisible_claude_accounts"
        ), patch.object(
            subswitchd, "scan_unusable_claude_fleet"
        ), patch.object(
            subswitchd, "scan_unlanded_switches"
        ):
            subswitchd.tick(
                self._config(), state, dry_run, self.QuietLog(),
                force_probes=True,
                clock=FakeClock(now, now, "wall-%d" % seed),
                inventory_source=lambda: {},
            )
        return switch_commands

    def _assert_i18_seed_range(self, first_seed, stop_seed):
        """I18: disjoint seeds cross collect→evaluate→execute→pointer/state."""
        import subswitchd

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for seed in range(first_seed, stop_seed):
                with self.subTest(seed=seed):
                    rng = random.Random(seed)

                    def seeded_state():
                        state = subswitchd.default_state()
                        state["providers"]["claude"]["unknown_active_ticks"] = {"claude": 2}
                        state["providers"]["claude"]["unknown_active_accounts"] = {"claude": "1"}
                        return state

                    fresh = {
                        "activeAccountNumber": 1,
                        "accounts": [self._account(1, age=rng.randrange(0, 901))],
                    }
                    state = seeded_state()
                    self._tick(subswitchd, root, seed, fresh, state)
                    self.assertEqual(
                        0,
                        state["providers"]["claude"]["unknown_active_ticks"]["claude"],
                        "I18 fresh observation did not reset; seed=%d age=%s"
                        % (seed, fresh["accounts"][0]["usageAgeSeconds"]),
                    )

                    stale = {
                        "activeAccountNumber": 1,
                        "accounts": [
                            self._account(
                                1,
                                age=int(subswitchd.observation_freshness_seconds(
                                    self._config(), "claude",
                                )) + 1 + rng.randrange(0, 900),
                                five=100,
                            ),
                            self._account(2, age=0, five=100),
                        ],
                    }
                    state = seeded_state()
                    self._tick(subswitchd, root, seed + 1, stale, state)
                    self.assertGreaterEqual(
                        state["providers"]["claude"]["unknown_active_ticks"]["claude"], 2
                    )

                    changed_unknown = {
                        "activeAccountNumber": 2,
                        "accounts": [
                            self._account(1, age=0),
                            self._account(2, status="unavailable", age=901),
                        ],
                    }
                    state = seeded_state()
                    self._tick(
                        subswitchd, root, seed + 2, changed_unknown, state
                    )
                    self.assertGreaterEqual(
                        state["providers"]["claude"]["unknown_active_ticks"]["claude"],
                        2,
                        "I18 unknown active-ID change reset streak; seed=%d" % seed,
                    )
                    self.assertEqual(
                        "2",
                        state["providers"]["claude"]["unknown_active_accounts"]["claude"],
                    )

                    for offset, dry_run, outcome in (
                        (3, True, "landed"),
                        (4, False, "failed"),
                        (5, False, "unlanded"),
                    ):
                        payload = {
                            "activeAccountNumber": 1,
                            "accounts": [self._account(1), self._account(2, five=5)],
                        }
                        state = seeded_state()
                        commands = self._tick(
                            subswitchd, root, seed + offset, payload, state,
                            wall_hits=({"pane": "%1", "home": "1", "fingerprint": "wall"},),
                            dry_run=dry_run, switch_outcome=outcome,
                        )
                        self.assertEqual(1, payload["activeAccountNumber"])
                        self.assertEqual(
                            2,
                            state["providers"]["claude"]["unknown_active_ticks"]["claude"],
                        )
                        self.assertEqual(bool(not dry_run), bool(commands))

                    payload = {
                        "activeAccountNumber": 1,
                        "accounts": [self._account(1), self._account(2, five=5)],
                    }
                    state = seeded_state()
                    commands = self._tick(
                        subswitchd, root, seed + 5, payload, state,
                        wall_hits=({"pane": "%1", "home": "1", "fingerprint": "wall"},),
                        switch_outcome="landed",
                    )
                    self.assertEqual(2, payload["activeAccountNumber"])
                    self.assertEqual(1, len(commands))
                    self.assertEqual(0, state["providers"]["claude"]["unknown_active_ticks"]["claude"])
                    self.assertEqual("2", state["providers"]["claude"]["unknown_active_accounts"]["claude"])

    def test_i18_seeded_real_tick_resets_part_1(self):
        self._assert_i18_seed_range(201_000, 201_250)

    def test_i18_seeded_real_tick_resets_part_2(self):
        self._assert_i18_seed_range(201_250, 201_500)

    def test_i18_seeded_real_tick_resets_part_3(self):
        self._assert_i18_seed_range(201_500, 201_750)

    def test_i18_seeded_real_tick_resets_part_4(self):
        self._assert_i18_seed_range(201_750, 202_000)

    def test_i19_seeded_confirmed_wall_last_resort_never_serves_plain_unknown(self):
        """I19: 1,000 paired real ticks prove the last-resort boundary."""
        import subswitchd

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for seed in range(202_000, 203_000):
                with self.subTest(seed=seed):
                    rng = random.Random(seed)
                    banner = rng.choice((True, False))
                    active_five = 10 if banner else 100
                    payload = {
                        "activeAccountNumber": 1,
                        "accounts": [
                            self._account(1, five=active_five),
                            self._account(2, status="unavailable", age=901),
                            self._account(3, status="unavailable", age=901),
                        ],
                    }
                    state = subswitchd.default_state()
                    hits = (
                        ({"pane": "%1", "home": "1", "fingerprint": "wall",
                          "lastResortConfirmed": True},)
                        if banner else ()
                    )
                    commands = self._tick(
                        subswitchd, root, seed, payload, state,
                        wall_hits=hits, valid_token_slots=("2",),
                    )
                    self.assertEqual(1, len(commands), "I19 wall did not escape seed=%d" % seed)
                    self.assertEqual("2", commands[0][2])
                    self.assertEqual(2, payload["activeAccountNumber"])
                    self.assertTrue(any(
                        item.get("kind") == "switch"
                        and item.get("reason") == "confirmed-wall target=last-resort"
                        for item in state["lastDecisions"]
                    ))

                    unknown_payload = {
                        "activeAccountNumber": 1,
                        "accounts": [
                            self._account(1, status="unavailable", age=901),
                            self._account(2, status="unavailable", age=901),
                        ],
                    }
                    unknown_state = subswitchd.default_state()
                    commands = self._tick(
                        subswitchd, root, seed + 1, unknown_payload, unknown_state,
                        valid_token_slots=("2",),
                    )
                    self.assertEqual([], commands, "I19 plain unknown escaped seed=%d" % seed)
                    self.assertEqual(1, unknown_payload["activeAccountNumber"])
                    self.assertFalse(any(
                        item.get("reason") == "confirmed-wall target=last-resort"
                        for item in unknown_state["lastDecisions"]
                    ))



class ClaudeProbeInvariantTest(unittest.TestCase):
    """I15--I17 exercise real provider-call admission with a fake transport."""

    SEQUENCE_COUNT = 1_000
    FIRST_SEED = 103_000
    CONFIG = {
        "host": {"role": "server"},
        "probing": {
            "directMinIntervalSeconds": 900,
            "http429BackoffSeconds": 3600,
        },
        "staleMaxSeconds": 900,
    }

    class FakeTransport:
        """The only fake: records every operation that reached the provider."""

        def __init__(self):
            self.calls = defaultdict(list)
            self.failures = {}

        def call(self, provider, slot, kind):
            self.calls[(provider, slot, kind)].append((provider, slot, kind))
            failure = self.failures.pop((provider, slot, kind), None)
            if failure == 429:
                raise urllib.error.HTTPError(
                    "https://provider.invalid/%s" % kind, 429, "too many requests", {}, None
                )
            return {"provider": provider, "slot": slot, "kind": kind}

        def count(self, provider, slot, kind):
            return len(self.calls[(provider, slot, kind)])

        def total(self, provider, slot):
            return sum(
                len(calls) for (seen_provider, seen_slot, _), calls in self.calls.items()
                if (seen_provider, seen_slot) == (provider, slot)
            )

    class FakeResponse:
        def __init__(self, payload):
            self.payload = json.dumps(payload).encode("utf-8")

        def read(self):
            return self.payload

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class FakeLog:
        def write(self, message, level="INFO"):
            del message, level

    @staticmethod
    def _identity(provider, slot):
        if provider == "codex":
            return "acct-%s|" % slot
        return "%s@example.test" % slot

    def _real_provider_call(self, daemon, state, transport, provider, slot, kind, now,
                            force=False, clock=None):
        """Enter the production call site; fake only its final network transport."""
        identity = self._identity(provider, slot)

        def provider_response(request, timeout=None):
            del request, timeout
            transport.call(provider, slot, kind)
            if provider == "claude" and kind == "direct":
                payload = {
                    "five_hour": {
                        "utilization": 34.0,
                        "resets_at": "2099-01-01T00:00:00Z",
                    },
                    "seven_day": {
                        "utilization": 20.0,
                        "resets_at": "2099-01-08T00:00:00Z",
                    },
                }
            elif provider == "claude":
                payload = {
                    "account": {"email": identity, "has_claude_max": True},
                    "organization": {"rate_limit_tier": "max"},
                }
            elif kind == "direct":
                payload = {
                    "rate_limit": {
                        "allowed": True,
                        "primary_window": {
                            "used_percent": 34.0,
                            "limit_window_seconds": 604800,
                        },
                    }
                }
            else:
                payload = {"code": "reset", "windows_reset": 1}
            return self.FakeResponse(payload)

        try:
            if provider == "claude" and kind == "telemetry":
                def telemetry_command(arguments, **kwargs):
                    del arguments, kwargs
                    transport.call(provider, slot, kind)
                    return 0, json.dumps({"activeAccountNumber": slot, "accounts": []}), ""

                with patch.object(daemon, "run_command", side_effect=telemetry_command):
                    return daemon.collect_claude(
                        {"directFallback": False}, now, self.FakeLog(), state,
                        telemetry=True, runtime_config=self.CONFIG, force_probes=force,
                        clock=clock,
                    )
            if provider == "claude" and kind == "direct":
                with patch.object(daemon.urllib.request, "urlopen", side_effect=provider_response):
                    result = daemon._claude_direct_windows(
                        "token", state, slot, now, self.CONFIG, self.FakeLog(),
                        identity, force, with_result=True, clock=clock,
                    )
                if result[0] and result[1].attempted:
                    daemon.record_direct_probe(
                        state, daemon._provider_key(provider, slot), now,
                        self.CONFIG, "success", result[0],
                        identity=identity, clock=clock,
                    )
                return result
            if provider == "claude" and kind == "identity":
                daemon._CLAUDE_PROFILE_CACHE.clear()
                with patch.object(daemon.urllib.request, "urlopen", side_effect=provider_response):
                    return daemon._claude_token_email(
                        "token", now, state, slot, self.CONFIG, self.FakeLog(),
                        identity, force, clock=clock,
                    )
            if provider == "claude" and kind == "plan":
                daemon._CLAUDE_PROFILE_CACHE.clear()
                with patch.object(daemon.urllib.request, "urlopen", side_effect=provider_response):
                    return daemon._claude_plan_verdict(
                        "token", state, slot, now, self.CONFIG, self.FakeLog(),
                        identity, force, clock=clock,
                    )
            if provider == "claude" and kind == "switch":
                def switch_command(arguments, **kwargs):
                    del arguments, kwargs
                    transport.call(provider, slot, kind)
                    return 0, json.dumps({"activeAccountNumber": slot}), ""

                decision = daemon.SwitchDecision(
                    "claude", "invariant", "source", slot
                )
                with patch.object(daemon, "run_command", side_effect=switch_command):
                    return daemon.execute_switch(
                        decision, True, self.FakeLog(), state, now, self.CONFIG,
                        force, False, clock,
                    )

            auth = json.dumps({"tokens": {
                "access_token": "token", "account_id": "acct-%s" % slot,
            }})
            auth_payload = json.loads(auth)
            with patch.object(Path, "read_text", return_value=auth), patch.object(
                Path, "open", mock_open(read_data=auth)
            ), patch.object(
                daemon, "_codex_auth_snapshot",
                return_value=(auth_payload, "invariant-auth-sha256")
            ), patch.object(
                daemon.urllib.request, "urlopen", side_effect=provider_response
            ):
                if kind == "direct":
                    result = daemon._codex_direct_observation(
                        slot, state, now, self.CONFIG, self.FakeLog(), force,
                        True, with_result=True, clock=clock,
                    )
                    if result[0] and result[2].attempted:
                        daemon.record_direct_probe(
                            state, daemon._provider_key(provider, slot), now,
                            self.CONFIG, "success", result[0], result[1],
                            identity=identity, clock=clock,
                        )
                    return result
                return daemon.provider_call(
                    state,
                    daemon._provider_key("codex", slot),
                    "redeem",
                    now,
                    self.CONFIG,
                    self.FakeLog(),
                    lambda: daemon._read_provider_bytes(
                        daemon.urllib.request.urlopen(
                            "https://provider.invalid/redeem", timeout=10
                        )
                    ),
                    force=force,
                    identity=identity,
                    clock=clock,
                )
        except urllib.error.HTTPError:
            # Provider errors are caller-visible, but accounting/backoff must
            # already be durable before the exception crosses this boundary.
            return None

    def _memory_persistence(self, daemon):
        """Serialize and reload exactly as a restart does, without host I/O."""
        durable = {}

        def load(path, fallback):
            content = durable.get(str(path))
            return json.loads(content) if content is not None else fallback

        def write(path, content, mode=0o600):
            durable[str(path)] = content

        return durable, patch.object(daemon, "load_json", side_effect=load), patch.object(
            daemon, "atomic_write", side_effect=write
        ), patch.object(daemon, "acquire_control_lock", return_value=None), patch.object(
            daemon, "release_control_lock"
        )

    def _assert_i17_lane(self, expect_direct, telemetry_calls, direct_calls, seed):
        if telemetry_calls and direct_calls:
            actual = "both"
        elif telemetry_calls:
            actual = "telemetry"
        elif direct_calls:
            actual = "direct"
        else:
            actual = "none"
        # The roster phase is now a cache-only local read.  Therefore the only
        # provider transport a tick may reach is its selected direct lane.
        expected = "direct" if expect_direct else "none"
        self.assertEqual(
            expected,
            actual,
            "I17 selected %s but reached %s transport; seed=%d"
            % (expected, actual, seed),
        )

    def test_i17_lane_oracle_rejects_flipped_mode_mutations(self):
        with self.assertRaises(AssertionError):
            self._assert_i17_lane(True, telemetry_calls=1, direct_calls=0, seed=-1)
        with self.assertRaises(AssertionError):
            self._assert_i17_lane(False, telemetry_calls=0, direct_calls=1, seed=-2)
        with self.assertRaises(AssertionError):
            self._assert_i17_lane(False, telemetry_calls=1, direct_calls=0, seed=-3)

    def test_i15_seeded_direct_calls_are_spaced_persisted_and_forceable(self):
        """I15: 1,000 fresh/stale traces count real direct transport entries."""
        import subswitchd

        self.assertTrue(hasattr(subswitchd, "provider_call"),
                        "I15 requires the single provider_call admission gate")
        for seed in range(self.FIRST_SEED, self.FIRST_SEED + self.SEQUENCE_COUNT):
            with self.subTest(seed=seed):
                rng = random.Random(seed)
                clock = FakeClock(float(seed * 10_000))
                state = subswitchd.default_state()
                transport = self.FakeTransport()
                attempts = defaultdict(list)
                durable, load, write, lock, unlock = self._memory_persistence(subswitchd)
                with load, write, lock, unlock:
                    for tick in range(rng.randint(12, 24)):
                        now = clock.advance(rng.choice((1.0, 30.0, 300.0, 899.0, 900.0)))
                        telemetry_is_fresh = rng.choice((True, False))
                        kind = "telemetry" if telemetry_is_fresh else "direct"
                        provider = "claude" if telemetry_is_fresh else rng.choice(("claude", "codex"))
                        slot = "one" if telemetry_is_fresh else rng.choice(("one", "two", "three"))
                        force = (not telemetry_is_fresh and rng.randrange(13) == 0)
                        before = transport.count(provider, slot, kind)
                        self._real_provider_call(
                            subswitchd, state, transport, provider, slot, kind, now,
                            force=force, clock=clock,
                        )
                        if kind != "direct" or transport.count(provider, slot, kind) == before:
                            continue
                        prior = attempts[(provider, slot)]
                        if prior and not force:
                            self.assertGreaterEqual(
                                now - prior[-1], 900.0,
                                "I15 early direct call seed=%d tick=%d provider=%s slot=%s"
                                % (seed, tick, provider, slot),
                            )
                        if force and prior and now - prior[-1] < 900.0:
                            self.assertLess(
                                now - prior[-1], 900.0,
                                "I15 forced case was not actually an interval bypass; seed=%d" % seed,
                            )
                        prior.append(now)

                    # A restart must reload the last reservation rather than
                    # treating the in-memory trace as authoritative.
                    restored = subswitchd.merge_state(json.loads(durable[str(subswitchd.STATE_PATH)]))
                    provider, slot = "claude", "restart-slot"
                    self._real_provider_call(
                        subswitchd, restored, transport, provider, slot, "direct",
                        clock.now, clock=clock,
                    )
                    before = transport.count(provider, slot, "direct")
                    clock.advance(899.0)
                    self._real_provider_call(
                        subswitchd, subswitchd.merge_state(json.loads(durable[str(subswitchd.STATE_PATH)])),
                        transport, provider, slot, "direct", clock.now, clock=clock,
                    )
                    self.assertEqual(before, transport.count(provider, slot, "direct"),
                                     "I15 restart lost reservation; seed=%d" % seed)
                    clock.advance(1.0)
                    self._real_provider_call(
                        subswitchd,
                        subswitchd.merge_state(json.loads(durable[str(subswitchd.STATE_PATH)])),
                        transport, provider, slot, "direct", clock.now, clock=clock,
                    )
                    self.assertGreaterEqual(
                        transport.count(provider, slot, "direct"), before + 1,
                        "I15 ordinary direct probe was not admitted after 900s; seed=%d" % seed,
                    )

                    # Every batch proves both exceptional paths explicitly:
                    # forced probes may bypass the interval, ordinary probes may
                    # not. Random traces then cover their interactions.
                    forced_slot = "forced-slot"
                    clock.advance(2_000.0)
                    self._real_provider_call(
                        subswitchd, restored, transport, provider, forced_slot,
                        "direct", clock.now, clock=clock,
                    )
                    forced_before = transport.count(provider, forced_slot, "direct")
                    clock.advance(1.0)
                    self._real_provider_call(subswitchd, restored, transport, provider, forced_slot,
                                        "direct", clock.now, force=True, clock=clock)
                    self.assertEqual(forced_before + 1,
                                     transport.count(provider, forced_slot, "direct"),
                                     "I15 forced direct probe was not admitted; seed=%d" % seed)
                    denied_slot = "denied-slot"
                    clock.advance(2_000.0)
                    self._real_provider_call(subswitchd, restored, transport, provider, denied_slot,
                                        "direct", clock.now, clock=clock)
                    denied_before = transport.count(provider, denied_slot, "direct")
                    clock.advance(1.0)
                    self._real_provider_call(subswitchd, restored, transport, provider, denied_slot,
                                        "direct", clock.now, clock=clock)
                    self.assertEqual(denied_before,
                                     transport.count(provider, denied_slot, "direct"),
                                     "I15 missing denied interval case; seed=%d" % seed)

    def test_i16_seeded_429_blocks_every_kind_preserves_cache_and_uses_monotonic_time(self):
        """I16: a random telemetry 429 freezes that provider/slot for an hour."""
        import subswitchd

        self.assertTrue(hasattr(subswitchd, "provider_call"),
                        "I16 requires the single provider_call admission gate")
        cached = (
            Window("fiveHour", 34.0, WindowKind.FIVE_HOUR),
            Window("sevenDay", 20.0, WindowKind.WEEKLY),
        )
        peer = AccountSnapshot(
            "two", (Window("fiveHour", 10.0, WindowKind.FIVE_HOUR),
                    Window("sevenDay", 10.0, WindowKind.WEEKLY)), 0.0,
        )
        for seed in range(self.FIRST_SEED, self.FIRST_SEED + self.SEQUENCE_COUNT):
            with self.subTest(seed=seed):
                rng = random.Random(seed ^ 0x429)
                state = subswitchd.default_state()
                transport = self.FakeTransport()
                provider = rng.choice(("claude", "codex"))
                slot = rng.choice(("one", "two", "three"))
                kinds = (
                    ("direct", "identity", "plan")
                    if provider == "claude" else ("direct", "redeem")
                )
                failing_kind = rng.choice(kinds)
                wall_now = float(seed * 10_000)
                clock = FakeClock(wall_now - 900.0, float(seed), "i16-%d" % seed)
                durable, load, write, lock, unlock = self._memory_persistence(subswitchd)
                with load, write, lock, unlock:
                    # Seed a valid usage cache. The 429 must never erase it.
                    subswitchd.record_direct_probe(
                        state, subswitchd._provider_key(provider, slot),
                        wall_now - 900.0, self.CONFIG, "success", cached,
                        identity=self._identity(provider, slot), clock=clock,
                    )
                    clock.wall = wall_now
                    transport.failures[(provider, slot, failing_kind)] = 429
                    self._real_provider_call(
                        subswitchd, state, transport, provider, slot, failing_kind,
                        wall_now, clock=clock,
                    )
                    entry = state["probeLedger"][provider][slot]
                    self.assertEqual("http-429", entry.get("reason"), "I16 must classify 429")
                    self.assertEqual(wall_now - 900.0, entry.get("observed_at"),
                                     "I16 must retain newest valid cache")

                    restored = subswitchd.merge_state(json.loads(durable[str(subswitchd.STATE_PATH)]))
                    frozen = transport.total(provider, slot)
                    decision_windows = None
                    # A huge forward wall jump and a backward correction with
                    # only seconds of monotonic elapsed cannot shorten backoff.
                    for offset, monotonic in ((86_400.0, seed + 1.0), (-86_400.0, seed + 2.0)):
                        clock.wall = wall_now + offset
                        clock.mono = float(monotonic)
                        for kind in kinds:
                            outcome = self._real_provider_call(
                                subswitchd, restored, transport, provider, slot, kind,
                                clock.now, clock=clock,
                            )
                            if offset > 0 and kind == "direct":
                                decision_windows = outcome[0]
                    self.assertEqual(frozen, transport.total(provider, slot),
                                     "I16 429 admitted a provider call before one hour; seed=%d" % seed)
                    self.assertEqual(
                        cached, decision_windows,
                        "I16 decision input was not newest valid cache; seed=%d" % seed,
                    )

                    active = AccountSnapshot(
                        slot, decision_windows, wall_now - 900.0, probe_error="HTTP 429"
                    )
                    result = evaluate(
                        ProviderSnapshot("claude", slot, (active, peer)), PolicyState(), PolicyConfig(), wall_now
                    )
                    self.assertTrue(next(item for item in result.accounts if item.account_id == slot).known,
                                    "I16 cache stopped being policy input; seed=%d" % seed)

                    # The hour may expire only after matching monotonic elapsed.
                    expiry_kind = rng.choice(kinds)
                    clock.wall = wall_now + 3601.0
                    clock.mono = seed + 3601.0
                    self._real_provider_call(
                        subswitchd, restored, transport, provider, slot, expiry_kind,
                        clock.now, clock=clock,
                    )
                    self.assertEqual(frozen + 1, transport.total(provider, slot),
                                     "I16 expiry did not resume; seed=%d" % seed)

    def test_i17_seeded_tick_never_reaches_telemetry_and_direct_for_one_slot(self):
        """I17: real Claude collection ticks reach telemetry or direct, never both."""
        import subswitchd

        self.assertTrue(hasattr(subswitchd, "provider_call"),
                        "I17 requires the single provider_call admission gate")
        for seed in range(self.FIRST_SEED, self.FIRST_SEED + self.SEQUENCE_COUNT):
            with self.subTest(seed=seed):
                rng = random.Random(seed ^ 0x17)
                state = subswitchd.default_state()
                transport = self.FakeTransport()
                durable, load, write, lock, unlock = self._memory_persistence(subswitchd)
                with load, write, lock, unlock:
                    # Put every generated tick on the server's real phase so
                    # `expect_direct` alone determines the lane under test.
                    now = float(seed * 60)
                    slots = ("one", "two", "three")
                    payload = {
                        "activeAccountNumber": "one",
                        "accounts": [
                            {
                                "number": slot,
                                "email": "%s@example.test" % slot,
                                "usageStatus": "unavailable",
                                "usageAgeSeconds": 901,
                            }
                            for slot in slots
                        ],
                    }
                    expect_direct = rng.choice((True, False))
                    clock = FakeClock(now, now, "i17-%d" % seed)
                    if expect_direct:
                        state["claudeTelemetry"] = {"at": now - 60.0, "payload": payload}
                    def fake_command(arguments, **kwargs):
                        del kwargs
                        if arguments[:3] == ["cswap", "list", "--json"]:
                            transport.call("claude", "one", "telemetry")
                            return 0, json.dumps(payload), ""
                        return 1, "", "not available in invariant fixture"

                    def fake_urlopen(request, timeout=None):
                        del timeout
                        authorization = request.get_header("Authorization") or ""
                        slot = authorization.rsplit("token-", 1)[-1]
                        self.assertIn(slot, slots)
                        if request.full_url.endswith("/usage"):
                            transport.call("claude", slot, "direct")
                            return self.FakeResponse({
                                "five_hour": {"utilization": 34.0},
                                "seven_day": {"utilization": 20.0},
                            })
                        kind = "identity" if request.full_url.endswith("/profile") else "plan"
                        transport.call("claude", slot, kind)
                        return self.FakeResponse({
                            "account": {
                                "email": "%s@example.test" % slot,
                                "has_claude_max": True,
                            },
                            "organization": {"rate_limit_tier": "max"},
                        })

                    with patch.object(
                        subswitchd, "run_command", side_effect=fake_command
                    ), patch.object(
                        subswitchd, "_run_claude_roster",
                        return_value=(0, json.dumps(payload), ""),
                    ), patch.object(
                        subswitchd, "_claude_home_access_token",
                        side_effect=lambda _config, slot, _now: "token-%s" % slot,
                    ), patch.object(
                        subswitchd.urllib.request, "urlopen", side_effect=fake_urlopen
                    ):
                        mode, selected_slots = subswitchd.claude_collection_mode(
                            self.CONFIG, state, now, clock=clock,
                        )
                        subswitchd.collect_claude(
                            {
                                "directFallback": True,
                                "staleRefreshSeconds": 600,
                                "planGuard": True,
                            },
                            now,
                            self.FakeLog(),
                            state,
                            telemetry=(mode == "telemetry"),
                            runtime_config=self.CONFIG,
                            probe_slots=selected_slots,
                            clock=clock,
                        )

                    telemetry_calls = transport.count("claude", "one", "telemetry")
                    direct_calls = sum(
                        transport.count("claude", slot, kind)
                        for slot in slots
                        for kind in ("identity", "plan", "direct")
                    )
                    self._assert_i17_lane(
                        expect_direct, telemetry_calls, direct_calls, seed
                    )
                    observed_direct_slots = {
                        slot for slot in slots
                        if any(
                            transport.count("claude", slot, kind)
                            for kind in ("identity", "plan", "direct")
                        )
                    }
                    self.assertEqual(
                        set(selected_slots) if expect_direct else set(),
                        observed_direct_slots,
                        "I17 reached the wrong physical-slot lane; seed=%d" % seed,
                    )


class CodexPolicyInvariantTest(unittest.TestCase):
    """Codex quota and runtime pointer paths obey I10-I14."""

    def test_codex_latch_reconciliation_requires_fresh_evidence_before_reset(self):
        home = "/h/a"
        stale_exhausted = AccountSnapshot(
            home,
            (Window("weekly", 100.0, WindowKind.WEEKLY, 5000.0),),
            1000.0,
        )
        created = evaluate(
            ProviderSnapshot("codex", home, (stale_exhausted,)),
            PolicyState(),
            PolicyConfig(),
            3000.0,
        )
        self.assertNotIn(home, created.next_state.exhausted)

        latch = PolicyState(
            exhausted={
                home: {
                    "observedAt": 1000.0,
                    "resetAt": 3100.0,
                    "reason": "usage-limit",
                    "generation": 1,
                }
            }
        )
        stale_allowed = AccountSnapshot(
            home,
            (Window("weekly", 0.0, WindowKind.WEEKLY, 5000.0),),
            1101.0,
            probe_succeeded_at=1101.0,
            probe_started_at=1101.0,
            probe_generation=1,
            probe_allowed=True,
        )
        retained = evaluate(
            ProviderSnapshot("codex", home, (stale_allowed,)),
            latch,
            PolicyConfig(),
            3000.0,
        )
        self.assertIn(home, retained.next_state.exhausted)

        fresh_allowed = replace(
            stale_allowed,
            observed_at=2990.0,
            probe_succeeded_at=2990.0,
            probe_started_at=2990.0,
        )
        cleared = evaluate(
            ProviderSnapshot("codex", home, (fresh_allowed,)),
            latch,
            PolicyConfig(),
            3000.0,
        )
        self.assertNotIn(home, cleared.next_state.exhausted)

    def test_seeded_codex_exhaustion_invariants(self):
        for seed in range(91_000, 92_000):
            with self.subTest(seed=seed):
                rng = random.Random(seed)
                now = float(seed)
                homes = ("/h/a", "/h/b", "/h/c")
                active = homes[0]
                latched = {
                    home: {"observedAt": now - 30.0, "reason": "usage-limit"}
                    for home in homes[1:]
                    if rng.choice((False, True))
                }
                target_ages = {
                    # Every sequence contains one stale universal breach. Its
                    # reset alternates across past/future cycles so reset
                    # inference can never smuggle an old observation into the
                    # target set.
                    homes[1]: float(rng.choice((1_201, 1_500, 1_800))),
                    homes[2]: float(rng.choice((0, 0, 1_201, 1_500))),
                }
                target_resets = {
                    home: now + float(rng.choice((-1_800, -60, 600, 3_600)))
                    for home in homes[1:]
                }
                target_percents = {
                    homes[1]: 100.0,
                    homes[2]: float(rng.randrange(0, 80)),
                }
                accounts = (
                    AccountSnapshot(
                        active,
                        (Window("weekly", 10.0, WindowKind.WEEKLY, now + 600),),
                        now,
                        probe_succeeded_at=now,
                        probe_started_at=now,
                        probe_allowed=True,
                    ),
                    *(
                        AccountSnapshot(
                            home,
                            (
                                Window(
                                    "weekly",
                                    target_percents[home],
                                    WindowKind.WEEKLY,
                                    target_resets[home],
                                ),
                            ),
                            now - target_ages[home],
                            probe_succeeded_at=now - target_ages[home],
                            probe_started_at=now - target_ages[home],
                            probe_allowed=True,
                        )
                        for home in homes[1:]
                    ),
                )
                result = evaluate(
                    ProviderSnapshot("codex", active, accounts, hard_limit_observed=True),
                    PolicyState(exhausted=latched),
                    PolicyConfig(),
                    now,
                )
                switches = [d for d in result.decisions if isinstance(d, SwitchDecision)]
                fresh_healthy = {
                    home
                    for home in homes[1:]
                    if target_ages[home] <= PolicyConfig().stale_max_seconds
                    and target_percents[home] < PolicyConfig().weekly_threshold
                    and home not in result.next_state.exhausted
                }
                if fresh_healthy:
                    self.assertEqual(1, len(switches), "I10")
                    self.assertIn(switches[0].to_account_id, fresh_healthy, "I10")
                else:
                    self.assertFalse(
                        switches,
                        "I10 fail-closed freshness failed; seed=%d sequence=%r"
                        % (
                            seed,
                            [
                                {
                                    "home": home,
                                    "percent": target_percents[home],
                                    "age": target_ages[home],
                                    "resetAt": target_resets[home],
                                    "latched": home in result.next_state.exhausted,
                                }
                                for home in homes[1:]
                            ],
                        ),
                    )

                negative = rng.choice((
                    "HTTP 429",
                    "transport: timeout",
                    "transport: DNS",
                    "invalid JSON",
                    "malformed response",
                ))
                unknown = AccountSnapshot(active, (), None, negative, probe_error=negative)
                peer = AccountSnapshot(
                    homes[1],
                    (Window("weekly", 10.0, WindowKind.WEEKLY, now + 600),),
                    now,
                    probe_succeeded_at=now,
                    probe_allowed=True,
                )
                stale_age = rng.choice((0.0, 0.0, 901.0, 1200.0))
                stale_limit = AccountSnapshot(
                    active,
                    (Window("weekly", 100.0, WindowKind.WEEKLY, now + 600),),
                    now - stale_age,
                )
                stale_limit_result = evaluate(
                    ProviderSnapshot("codex", active, (stale_limit, peer)),
                    PolicyState(),
                    PolicyConfig(),
                    now,
                )
                if stale_age > PolicyConfig().stale_max_seconds:
                    self.assertNotIn(
                        active,
                        stale_limit_result.next_state.exhausted,
                        "I10 freshness failed; seed=%d sequence=%r"
                        % (seed, [("weekly", 100.0, stale_age)]),
                    )
                else:
                    self.assertIn(active, stale_limit_result.next_state.exhausted, "I10")
                negative_state = PolicyState()
                for negative_tick in range(10):
                    negative_result = evaluate(
                        ProviderSnapshot("codex", active, (unknown, peer)),
                        negative_state,
                        PolicyConfig(),
                        now + negative_tick * TICK_SECONDS,
                    )
                    self.assertFalse(negative_result.next_state.exhausted, "I11")
                    self.assertFalse(
                        any(
                            isinstance(d, SwitchDecision)
                            for d in negative_result.decisions
                        ),
                        "I11",
                    )
                    negative_state = negative_result.next_state

                confirmed = evaluate(
                    ProviderSnapshot("codex", active, (accounts[0], peer), hard_limit_observed=True),
                    PolicyState(),
                    PolicyConfig(),
                    now,
                )
                confirmed_switches = [
                    d for d in confirmed.decisions if isinstance(d, SwitchDecision)
                ]
                self.assertEqual(1, len(confirmed_switches), "I12")
                self.assertIn(active, confirmed.next_state.exhausted, "I12")
                landed = confirmed_switches[0].to_account_id
                follow_up = evaluate(
                    ProviderSnapshot("codex", landed, (accounts[0], peer)),
                    confirmed.next_state,
                    PolicyConfig(),
                    now + 60.0,
                )
                self.assertFalse(
                    any(isinstance(d, SwitchDecision) for d in follow_up.decisions),
                    "I12",
                )

                reset_at = now + float(rng.choice((-1900.0, 600.0)))
                latch_at = now - 2000.0
                probe_age = rng.choice((10.0, 901.0, 1200.0))
                probe_at = now - probe_age
                recovering = AccountSnapshot(
                    active,
                    (Window("weekly", 0.0, WindowKind.WEEKLY, now + 1000),),
                    probe_at,
                    probe_succeeded_at=probe_at,
                    probe_started_at=probe_at,
                    probe_generation=1,
                    probe_allowed=True,
                )
                recovery = evaluate(
                    ProviderSnapshot("codex", active, (recovering, peer)),
                    PolicyState(
                        exhausted={
                            active: {
                                "observedAt": latch_at,
                                "resetAt": reset_at,
                                "reason": "usage-limit",
                                "generation": 1,
                            }
                        }
                    ),
                    PolicyConfig(),
                    now,
                )
                recovery_barrier = reset_at if reset_at <= now else latch_at
                if (
                    probe_at > recovery_barrier
                    and probe_age <= PolicyConfig().stale_max_seconds
                ):
                    self.assertNotIn(active, recovery.next_state.exhausted, "I13")
                else:
                    self.assertIn(
                        active,
                        recovery.next_state.exhausted,
                        "I13 freshness failed; seed=%d sequence=%r"
                        % (
                            seed,
                            [
                                {
                                    "latchObservedAt": latch_at,
                                    "resetAt": reset_at,
                                    "probeObservedAt": probe_at,
                                    "evaluationAt": now,
                                }
                            ],
                        ),
                    )

    def test_i14_real_tick_pointer_requires_fresh_healthy_evidence(self):
        """I14: the watcher may move only to a freshly proven healthy home.

        This drives ``tick()`` through collection, policy evaluation, the pane
        watcher, state persistence, and the real atomic pointer writer.  A
        stale 100% observation whose reset passed is deliberately present in
        every sequence: derived health may infer that it reset, but only a
        fresh provider observation may authorize a process-boundary launch.
        """
        import subswitchd  # imported lazily so this test controls its paths

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_path = root / "state.json"
            pointer_path = root / "codex-current"
            log = subswitchd.Log(root / "test.log")
            home_paths = tuple(root / name for name in ("codex-a", "codex-b", "codex-c"))
            for index, home_path in enumerate(home_paths):
                home_path.mkdir(mode=0o700)
                auth_path = home_path / "auth.json"
                auth_path.write_text(
                    json.dumps(
                        {
                            "tokens": {
                                "access_token": "token-%d" % index,
                                "account_id": "account-%d" % index,
                            }
                        }
                    ),
                    encoding="utf-8",
                )
                auth_path.chmod(0o600)
            homes = tuple(str(home_path.resolve()) for home_path in home_paths)
            active, stale, candidate = homes
            config = {
                "enforce": True,
                "notify": False,
                "claude": {"enabled": False},
                "codex": {
                    "enabled": True,
                    "homes": list(homes),
                    "configGuard": False,
                    "harvest": {"enabled": False},
                    "watcher": {"autoResume": False},
                },
            }
            config_path = root / "config.json"
            subswitchd.atomic_write(
                config_path, json.dumps(config, indent=2, sort_keys=True) + "\n"
            )

            for seed in range(92_000, 93_000):
                rng = random.Random(seed)
                now = float(seed)
                candidate_age = float(rng.choice((0, 30, 899, 901, 1_800)))
                candidate_percent = float(rng.randrange(0, 80))
                candidate_latched = rng.choice((False, False, True))
                exhausted = (
                    {
                        candidate: {
                            "observedAt": now,
                            "reason": "usage-limit",
                        }
                    }
                    if candidate_latched else {}
                )
                state = subswitchd.default_state()
                state["providers"]["codex"]["exhausted"] = exhausted
                subswitchd.atomic_write(
                    state_path, json.dumps(state, indent=2, sort_keys=True) + "\n"
                )
                subswitchd.atomic_write(pointer_path, active + "\n")
                snapshot = ProviderSnapshot(
                    "codex",
                    active,
                    (
                        AccountSnapshot(
                            active,
                            (Window("weekly", 89.0, WindowKind.WEEKLY, now + 600),),
                            now,
                            probe_succeeded_at=now,
                            probe_started_at=now,
                            probe_allowed=True,
                        ),
                        AccountSnapshot(
                            stale,
                            (Window("weekly", 100.0, WindowKind.WEEKLY, now - 60),),
                            now - 901.0,
                            probe_succeeded_at=now - 901.0,
                            probe_started_at=now - 901.0,
                            probe_allowed=True,
                        ),
                        AccountSnapshot(
                            candidate,
                            (
                                Window(
                                    "weekly",
                                    candidate_percent,
                                    WindowKind.WEEKLY,
                                    now + 600,
                                ),
                            ),
                            now - candidate_age,
                            probe_succeeded_at=now - candidate_age,
                            probe_started_at=now - candidate_age,
                            probe_allowed=True,
                        ),
                    ),
                )
                pane_hit = {
                    "pane": "%1",
                    "fingerprint": "seed-%d" % seed,
                    "sessionId": "session-%d" % seed,
                    # Keep the authoritative banner off the active home. Policy
                    # evaluation must stay put; only the watcher may write.
                    "home": stale,
                }
                expected_result = subswitchd.evaluate(
                    snapshot,
                    subswitchd.policy_state(state["providers"]["codex"]),
                    subswitchd.policy_config(config["codex"]),
                    now,
                )
                selector_answer = subswitchd.healthy_codex_target(
                    snapshot,
                    expected_result,
                    subswitchd.policy_config(config["codex"]),
                    now,
                    preferred=None,
                )

                with patch.multiple(
                    subswitchd, **subswitchd.subswitch_paths(root)
                ), patch.object(
                    subswitchd.time, "time", return_value=now
                ), patch.object(
                    subswitchd, "collect_codex", return_value=snapshot
                ), patch.object(
                    subswitchd, "scan_codex_panes", return_value=[pane_hit]
                ), patch.object(
                    subswitchd, "resolve_codex_homes", return_value=list(homes)
                ), patch.object(
                    subswitchd, "codex_active_home", return_value=active
                ), patch.object(
                    subswitchd, "guard_codex_identities", return_value={}
                ), patch.object(
                    subswitchd, "resume_panes"
                ), patch.object(
                    subswitchd, "scan_dead_codex_auth"
                ), patch.object(
                    subswitchd, "scan_unusable_codex_fleet"
                ), patch.object(
                    subswitchd, "scan_unlanded_switches"
                ), patch.object(
                    subswitchd, "scan_walled_codex_processes"
                ), patch.object(
                    subswitchd, "execute_switch"
                ) as execute_switch:
                    subswitchd.tick(
                        config, state, False, log,
                        inventory_source=lambda: {},
                    )

                execute_switch.assert_not_called()

                fresh_healthy = (
                    candidate_age <= PolicyConfig().stale_max_seconds
                    and not candidate_latched
                )
                pointer = pointer_path.read_text(encoding="utf-8").strip()
                trace = {
                    "candidateAge": candidate_age,
                    "candidatePercent": candidate_percent,
                    "candidateLatched": candidate_latched,
                    "staleResetAt": now - 60.0,
                }
                self.assertEqual(
                    selector_answer or active,
                    pointer,
                    "I14 watcher pointer differed from selector; seed=%d sequence=%r"
                    % (seed, trace),
                )
                if fresh_healthy:
                    self.assertEqual(candidate, selector_answer, "I14")
                    self.assertEqual(
                        candidate, pointer,
                        "I14 moved outside fresh healthy set; seed=%d sequence=%r"
                        % (seed, trace),
                    )
                else:
                    self.assertEqual(active, selector_answer, "I14")
                    self.assertEqual(
                        active, pointer,
                        "I14 moved without fresh healthy evidence; seed=%d sequence=%r"
                        % (seed, trace),
                    )
