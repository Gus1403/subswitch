"""Pure subscription failover policy for subswitchd.

The module deliberately performs no I/O and reads no ambient time.  Callers
provide an observation, prior state, configuration, and ``now``; ``evaluate``
returns typed decisions plus a new state without mutating any input.

Window names are data, not policy.  A collector classifies each reported
window as either FIVE_HOUR or WEEKLY, so scoped model windows (for example,
"Fable") automatically receive the weekly threshold.
"""

from dataclasses import dataclass, field
from enum import Enum
from typing import Iterable, List, Mapping, Optional, Sequence, Tuple


class WindowKind(str, Enum):
    """Threshold family for a provider usage window."""

    FIVE_HOUR = "five_hour"
    WEEKLY = "weekly"


@dataclass(frozen=True)
class Window:
    """One known usage window, expressed as a percentage from 0 upward."""

    name: str
    used_percent: float
    kind: WindowKind
    resets_at: Optional[float] = None


@dataclass(frozen=True)
class ResetCredit:
    """One available rate-limit reset credit for an account.

    ``credit_id`` is the opaque server id passed to the consume endpoint.
    ``expires_at`` is when the credit is lost if unused (use-it-or-lose-it).
    """

    credit_id: str
    expires_at: Optional[float] = None
    reset_type: str = ""


@dataclass(frozen=True)
class AccountSnapshot:
    """Usage observation for one account.

    ``observed_at`` is when the provider usage was fresh, not merely when the
    collector ran.  For cswap, callers should use ``now-usageAgeSeconds``.
    Any error, absent windows, or observation older than ``stale_max_seconds``
    makes the account UNKNOWN.  UNKNOWN accounts are never switch targets.

    ``reset_credits`` carries the account's available reset credits (empty for
    providers/accounts without them), used by the redemption policy.
    """

    account_id: str
    windows: Tuple[Window, ...] = ()
    observed_at: Optional[float] = None
    error: Optional[str] = None
    reset_credits: Tuple[ResetCredit, ...] = ()


@dataclass(frozen=True)
class ProviderSnapshot:
    """A provider's candidate accounts and currently active account."""

    provider: str
    active_account_id: str
    accounts: Tuple[AccountSnapshot, ...]
    hard_limit_observed: bool = False


@dataclass(frozen=True)
class PolicyConfig:
    """Policy knobs for one provider."""

    five_hour_threshold: float = 90.0
    weekly_threshold: float = 95.0
    ladder_percent: float = 99.0
    cooldown_seconds: float = 300.0
    hysteresis: float = 0.05
    unknown_ticks: int = 3
    stale_max_seconds: float = 900.0
    ladder_rotation_seconds: float = 60.0
    rideable_five_hour_pct: float = 75.0
    harvest_enabled: bool = True
    harvest_window_seconds: float = 86400.0
    harvest_min_weekly_left_pct: float = 40.0
    harvest_max_five_hour_pct: float = 50.0
    harvest_cooldown_seconds: float = 10800.0


@dataclass(frozen=True)
class PolicyState:
    """Persistable policy state shared across provider evaluations."""

    last_switch_at: Mapping[str, float] = field(default_factory=dict)
    last_ladder_rotation_at: Mapping[str, float] = field(default_factory=dict)
    ladder_active: Mapping[str, bool] = field(default_factory=dict)
    unknown_active_ticks: Mapping[str, int] = field(default_factory=dict)
    last_harvest_at: Mapping[str, float] = field(default_factory=dict)
    harvested_resets: Mapping[str, Mapping[str, float]] = field(default_factory=dict)


@dataclass(frozen=True)
class AccountEvaluation:
    """Derived account health exposed for runtime status and watcher use."""

    account_id: str
    known: bool
    score: Optional[float]
    max_raw_percent: Optional[float]
    hard_limit: bool
    unknown_reason: Optional[str] = None

    @property
    def healthy(self) -> bool:
        return self.known and self.score is not None and self.score < 1.0

    @property
    def red(self) -> bool:
        return self.known and self.score is not None and self.score >= 1.0


@dataclass(frozen=True)
class Decision:
    """Base class for typed policy decisions."""

    provider: str
    reason: str


@dataclass(frozen=True)
class SwitchDecision(Decision):
    """Request an account switch.  The runtime decides how to execute it."""

    from_account_id: str
    to_account_id: str
    bypass_cooldown: bool = False


@dataclass(frozen=True)
class NotifyDecision(Decision):
    """Request a deduplicated operator notification."""

    key: str
    message: str
    bypass_dedupe: bool = False


@dataclass(frozen=True)
class NoneDecision(Decision):
    """Explain why no switch or notification is requested this tick."""

    pass


@dataclass(frozen=True)
class PolicyResult:
    """Complete, deterministic result of one provider evaluation."""

    decisions: Tuple[Decision, ...]
    next_state: PolicyState
    accounts: Tuple[AccountEvaluation, ...]


def evaluate_account(
    account: AccountSnapshot, config: PolicyConfig, now: float
) -> AccountEvaluation:
    """Classify one account without consulting any other account."""

    if account.error:
        return AccountEvaluation(
            account.account_id, False, None, None, False, "error: %s" % account.error
        )
    if account.observed_at is None:
        return AccountEvaluation(
            account.account_id, False, None, None, False, "missing usage timestamp"
        )
    age = max(0.0, now - account.observed_at)
    if age > config.stale_max_seconds:
        return AccountEvaluation(
            account.account_id,
            False,
            None,
            None,
            False,
            "stale usage (%.0fs)" % age,
        )
    if not account.windows:
        return AccountEvaluation(
            account.account_id, False, None, None, False, "missing usage windows"
        )

    scores = []
    raw = []
    for window in account.windows:
        threshold = (
            config.five_hour_threshold
            if window.kind == WindowKind.FIVE_HOUR
            else config.weekly_threshold
        )
        # A non-positive threshold is invalid configuration.  Treat the
        # account as unknown rather than inventing headroom or dividing by 0.
        if threshold <= 0.0:
            return AccountEvaluation(
                account.account_id,
                False,
                None,
                None,
                False,
                "invalid threshold for %s" % window.kind.value,
            )
        scores.append(window.used_percent / threshold)
        raw.append(window.used_percent)

    return AccountEvaluation(
        account.account_id,
        True,
        max(scores),
        max(raw),
        any(value >= 100.0 for value in raw),
    )


def healthy_candidates(result: PolicyResult) -> Tuple[AccountEvaluation, ...]:
    """Return known sub-threshold accounts, ordered by score then id."""

    return tuple(
        sorted(
            (account for account in result.accounts if account.healthy),
            key=_score_key,
        )
    )


def _soonest_weekly_reset(account: AccountSnapshot) -> Optional[Window]:
    """Return an account's next known weekly reset, if it has one."""

    weekly = [
        window
        for window in account.windows
        if window.kind == WindowKind.WEEKLY and window.resets_at is not None
    ]
    if not weekly:
        return None
    return min(weekly, key=lambda window: window.resets_at or float("inf"))


def _reset_score_key(
    account: AccountEvaluation,
    snapshots: Mapping[str, AccountSnapshot],
    config: PolicyConfig,
    now: float,
) -> Tuple[int, float, float, str]:
    """Prefer rideable accounts whose weekly quota is about to reset.

    Two tiers: an account whose 5h window is mostly spent (>= rideable
    cutoff) is not worth switching TO even if its weekly resets soonest —
    it would go red again within minutes. Such accounts rank behind every
    rideable one, still ordered by reset then score.
    """

    snapshot = snapshots[account.account_id]
    five_hour = [
        window.used_percent
        for window in snapshot.windows
        if window.kind == WindowKind.FIVE_HOUR
    ]
    tier = 1 if five_hour and max(five_hour) >= config.rideable_five_hour_pct else 0
    window = _soonest_weekly_reset(snapshot)
    resets_at = window.resets_at if window is not None else None
    # UNCAPPED on purpose: when a switch happens anyway, always prefer the
    # candidate whose weekly quota expires soonest (use-it-or-lose-it), no
    # matter how far away the reset is. The 24h harvest window only gates
    # PROACTIVE harvest switches, never target ranking.
    if resets_at is None or resets_at < now:
        resets_at = float("inf")
    assert account.score is not None
    return (tier, resets_at, account.score, account.account_id)


def _harvest_window(
    account: AccountEvaluation,
    snapshot: AccountSnapshot,
    config: PolicyConfig,
    now: float,
) -> Optional[Window]:
    """Return the reset window when an otherwise healthy account can harvest."""

    if not account.healthy:
        return None
    weekly = _soonest_weekly_reset(snapshot)
    if weekly is None or weekly.resets_at is None:
        return None
    if weekly.resets_at < now or weekly.resets_at - now > config.harvest_window_seconds:
        return None
    if weekly.used_percent > 100.0 - config.harvest_min_weekly_left_pct:
        return None
    if any(
        window.used_percent >= config.harvest_max_five_hour_pct
        for window in snapshot.windows
        if window.kind == WindowKind.FIVE_HOUR
    ):
        return None
    return weekly


def evaluate(
    snapshot: ProviderSnapshot,
    state: PolicyState,
    config: PolicyConfig,
    now: float,
) -> PolicyResult:
    """Evaluate one provider observation and return decisions plus next state.

    A switch timestamp is recorded when a switch is *decided*.  If execution
    fails, the runtime should retain the old timestamp so the next tick can
    retry (notably cswap's retryable credential-lock timeout).
    """

    evaluations = tuple(
        evaluate_account(account, config, now) for account in snapshot.accounts
    )
    by_id = {account.account_id: account for account in evaluations}
    active = by_id.get(snapshot.active_account_id)
    provider = snapshot.provider

    last_switch = dict(state.last_switch_at)
    last_rotation = dict(state.last_ladder_rotation_at)
    ladders = dict(state.ladder_active)
    unknown_ticks = dict(state.unknown_active_ticks)
    last_harvest = dict(state.last_harvest_at)
    harvested_resets = {
        name: dict(resets) for name, resets in state.harvested_resets.items()
    }
    was_ladder = bool(ladders.get(provider, False))
    started_in_ladder = was_ladder
    decisions = []  # type: List[Decision]

    known = [account for account in evaluations if account.known]
    snapshots_by_id = {account.account_id: account for account in snapshot.accounts}
    healthy = sorted(
        (account for account in known if account.healthy),
        key=lambda account: _reset_score_key(account, snapshots_by_id, config, now),
    )
    alternatives = [
        account
        for account in healthy
        if account.account_id != snapshot.active_account_id
    ]

    # A reset ends ladder mode even when the active account itself is UNKNOWN.
    # Recovery is emitted once because next_state clears the ladder flag.
    if was_ladder and healthy:
        ladders[provider] = False
        decisions.append(
            NotifyDecision(
                provider=provider,
                reason="a candidate account is below threshold again",
                key="ladder-recovery",
                message="%s usage recovered; leaving the all-red ladder." % provider,
            )
        )
        was_ladder = False

    # An observed Codex usage-limit message is authoritative even when its
    # account telemetry is stale, errored, or absent from the snapshot.
    if snapshot.hard_limit_observed and alternatives:
        if active is not None and active.known:
            unknown_ticks[provider] = 0
        else:
            unknown_ticks[provider] = unknown_ticks.get(provider, 0) + 1
        target = alternatives[0]
        decisions.append(
            SwitchDecision(
                provider,
                "hard limit: observed usage-limit error",
                snapshot.active_account_id,
                target.account_id,
                True,
            )
        )
        last_switch[provider] = now
        return _result(
            decisions, last_switch, last_rotation, ladders, unknown_ticks, last_harvest,
            harvested_resets, evaluations
        )

    if active is None:
        streak = unknown_ticks.get(provider, 0) + 1
        unknown_ticks[provider] = streak
        if streak >= config.unknown_ticks and alternatives:
            target = alternatives[0]
            decisions.append(
                SwitchDecision(
                    provider,
                    "active account absent for %d consecutive cycles" % streak,
                    snapshot.active_account_id,
                    target.account_id,
                    True,
                )
            )
            decisions.append(
                NotifyDecision(
                    provider=provider,
                    reason="active account absent; known-good account available",
                    key="unknown-failover:%s" % snapshot.active_account_id,
                    message="Active %s account %s is absent from usage data; failing over to %s."
                    % (provider, snapshot.active_account_id, target.account_id),
                )
            )
            last_switch[provider] = now
        else:
            reason = "active account is absent from candidate snapshot"
            if not alternatives:
                reason += "; no known-good switch target"
            else:
                reason += "; failover streak %d/%d" % (streak, config.unknown_ticks)
            decisions.append(NoneDecision(provider, reason))
        return _result(
            decisions, last_switch, last_rotation, ladders, unknown_ticks, last_harvest,
            harvested_resets, evaluations
        )

    if active.known:
        unknown_ticks[provider] = 0
    else:
        streak = unknown_ticks.get(provider, 0) + 1
        unknown_ticks[provider] = streak
        if streak >= config.unknown_ticks and alternatives:
            target = alternatives[0]
            decisions.append(
                SwitchDecision(
                    provider,
                    "active usage unknown for %d consecutive cycles" % streak,
                    active.account_id,
                    target.account_id,
                    True,
                )
            )
            decisions.append(
                NotifyDecision(
                    provider=provider,
                    reason="active usage unknown; known-good account available",
                    key="unknown-failover:%s" % active.account_id,
                    message="Active %s account %s has unknown usage; failing over to %s."
                    % (provider, active.account_id, target.account_id),
                )
            )
            last_switch[provider] = now
        else:
            reason = active.unknown_reason or "active usage unknown"
            if not alternatives:
                reason += "; no known-good switch target"
            else:
                reason += "; failover streak %d/%d" % (streak, config.unknown_ticks)
            decisions.append(NoneDecision(provider, reason))
        return _result(
            decisions, last_switch, last_rotation, ladders, unknown_ticks, last_harvest,
            harvested_resets, evaluations
        )

    forced = active.hard_limit
    if forced and alternatives:
        target = alternatives[0]
        decisions.append(
            SwitchDecision(
                provider,
                "hard limit: window reached 100%",
                active.account_id,
                target.account_id,
                True,
            )
        )
        decisions.append(
            NotifyDecision(
                provider=provider,
                reason="hard limit reached",
                key="switch:%s:%s" % (active.account_id, target.account_id),
                message="%s hit a hard limit on %s; switched to %s."
                % (provider, active.account_id, target.account_id),
                bypass_dedupe=True,
            )
        )
        last_switch[provider] = now
        return _result(
            decisions, last_switch, last_rotation, ladders, unknown_ticks, last_harvest,
            harvested_resets, evaluations
        )

    if active.red and alternatives:
        target = alternatives[0]
        cooldown_ready = now - last_switch.get(provider, float("-inf")) >= config.cooldown_seconds
        improvement = active.score - target.score  # type: ignore[operator]
        if cooldown_ready and improvement >= config.hysteresis:
            decisions.append(
                SwitchDecision(
                    provider,
                    "active score %.3f is red; target %.3f improves by %.3f"
                    % (active.score, target.score, improvement),
                    active.account_id,
                    target.account_id,
                )
            )
            decisions.append(
                NotifyDecision(
                    provider=provider,
                    reason="routine threshold switch",
                    key="switch:%s:%s" % (active.account_id, target.account_id),
                    message="%s switched %s → %s (threshold crossed)."
                    % (provider, active.account_id, target.account_id),
                    bypass_dedupe=True,
                )
            )
            last_switch[provider] = now
        elif not cooldown_ready:
            decisions.append(NoneDecision(provider, "active red; provider cooldown active"))
        else:
            decisions.append(
                NoneDecision(
                    provider,
                    "active red; best healthy account does not beat hysteresis %.3f"
                    % config.hysteresis,
                )
            )
        return _result(
            decisions, last_switch, last_rotation, ladders, unknown_ticks, last_harvest,
            harvested_resets, evaluations
        )

    # All-red means there are known accounts, but none has score < 1. UNKNOWN
    # accounts do not count as headroom and are never selected.
    all_red = bool(known) and not healthy
    if all_red:
        entering = not bool(ladders.get(provider, False))
        ladders[provider] = True
        if entering:
            decisions.append(
                NotifyDecision(
                    provider=provider,
                    reason="all known accounts are red",
                    key="ladder-entry",
                    message="All known %s accounts are above threshold; entering the all-red ladder."
                    % provider,
                )
            )

        other_known = [
            account for account in known if account.account_id != active.account_id
        ]
        other_known.sort(key=_raw_key)
        rotation_due = (
            active.max_raw_percent is not None
            and active.max_raw_percent >= config.ladder_percent
        ) or snapshot.hard_limit_observed or active.hard_limit
        interval_ready = (
            now - last_rotation.get(provider, float("-inf"))
            >= config.ladder_rotation_seconds
        )

        if rotation_due and interval_ready and other_known:
            target = other_known[0]
            if snapshot.hard_limit_observed:
                rotation_reason = "all-red ladder rotation after observed usage-limit error"
            elif active.hard_limit:
                rotation_reason = "all-red ladder rotation after a window reached 100%"
            else:
                rotation_reason = "all-red ladder rotation at %.1f%% raw usage" % (
                    active.max_raw_percent or 0.0
                )
            decisions.append(
                SwitchDecision(
                    provider,
                    rotation_reason,
                    active.account_id,
                    target.account_id,
                    True,
                )
            )
            decisions.append(
                NotifyDecision(
                    provider=provider,
                    reason="riding account reached ladder rotation point",
                    key="ladder-rotation:%s:%s"
                    % (active.account_id, target.account_id),
                    message="%s all-red ladder rotating from %s to %s."
                    % (provider, active.account_id, target.account_id),
                    bypass_dedupe=True,
                )
            )
            last_switch[provider] = now
            last_rotation[provider] = now
        elif not rotation_due and other_known:
            # Enter (or keep) the ladder on the account with greatest raw
            # headroom. Re-evaluating this whenever it is still needed makes
            # Historical context removed
            # ladder or repeating its one-time notification.
            best = min(known, key=_raw_key)
            if best.account_id != active.account_id:
                decisions.append(
                    SwitchDecision(
                        provider,
                        "all-red ladder riding lowest max-raw account",
                        active.account_id,
                        best.account_id,
                        True,
                    )
                )
                last_switch[provider] = now

        if not decisions:
            decisions.append(NoneDecision(provider, "all-red ladder: staying on current account"))
        return _result(
            decisions, last_switch, last_rotation, ladders, unknown_ticks, last_harvest,
            harvested_resets, evaluations
        )

    if active.healthy and not started_in_ladder and config.harvest_enabled:
        cooldown_ready = (
            now - last_harvest.get(provider, float("-inf"))
            >= config.harvest_cooldown_seconds
        )
        provider_harvests = harvested_resets.setdefault(provider, {})
        harvestable = []
        for candidate in healthy:
            window = _harvest_window(
                candidate, snapshots_by_id[candidate.account_id], config, now
            )
            if (
                candidate.account_id != active.account_id
                and window is not None
                and provider_harvests.get(candidate.account_id) != window.resets_at
            ):
                harvestable.append((candidate, window))

        if cooldown_ready and harvestable:
            target, target_window = min(
                harvestable,
                key=lambda item: (
                    item[1].resets_at or float("inf"),
                    item[0].score or float("inf"),
                    item[0].account_id,
                ),
            )
            active_window = _harvest_window(
                active, snapshots_by_id[active.account_id], config, now
            )
            if (
                active_window is not None
                and active_window.resets_at is not None
                and active_window.resets_at <= (target_window.resets_at or float("inf"))
            ):
                provider_harvests[active.account_id] = active_window.resets_at
                decisions.append(
                    NoneDecision(provider, "active account is the harvest target")
                )
            else:
                assert target_window.resets_at is not None
                hours = (target_window.resets_at - now) / 3600.0
                left = 100.0 - target_window.used_percent
                reason = "harvest: weekly resets in %dh with %d%% left" % (
                    int(hours), int(left)
                )
                decisions.append(
                    SwitchDecision(
                        provider,
                        reason,
                        active.account_id,
                        target.account_id,
                    )
                )
                decisions.append(
                    NotifyDecision(
                        provider=provider,
                        reason=reason,
                        key="harvest:%s:%s" % (target.account_id, target_window.resets_at),
                        message=(
                            "%s harvesting weekly quota on %s: reset in %dh with %d%% left."
                            % (provider, target.account_id, int(hours), int(left))
                        ),
                    )
                )
                last_harvest[provider] = now
                provider_harvests[target.account_id] = target_window.resets_at
        else:
            decisions.append(NoneDecision(provider, "active account is below all thresholds"))
    elif active.healthy:
        decisions.append(NoneDecision(provider, "active account is below all thresholds"))
    else:
        decisions.append(NoneDecision(provider, "no known-good switch target"))
    return _result(
        decisions, last_switch, last_rotation, ladders, unknown_ticks, last_harvest,
        harvested_resets, evaluations
    )


def _score_key(account: AccountEvaluation) -> Tuple[float, str]:
    assert account.score is not None
    return (account.score, account.account_id)


def _raw_key(account: AccountEvaluation) -> Tuple[float, str]:
    assert account.max_raw_percent is not None
    return (account.max_raw_percent, account.account_id)


def _result(
    decisions: Sequence[Decision],
    last_switch: Mapping[str, float],
    last_rotation: Mapping[str, float],
    ladders: Mapping[str, bool],
    unknown_ticks: Mapping[str, int],
    last_harvest: Mapping[str, float],
    harvested_resets: Mapping[str, Mapping[str, float]],
    evaluations: Iterable[AccountEvaluation],
) -> PolicyResult:
    return PolicyResult(
        tuple(decisions),
        PolicyState(
            dict(last_switch),
            dict(last_rotation),
            dict(ladders),
            dict(unknown_ticks),
            dict(last_harvest),
            {provider: dict(resets) for provider, resets in harvested_resets.items()},
        ),
        tuple(evaluations),
    )
