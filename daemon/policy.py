"""Pure subscription failover policy for subswitchd.

The module deliberately performs no I/O and reads no ambient time.  Callers
provide an observation, prior state, configuration, and ``now``; ``evaluate``
returns typed decisions plus a new state without mutating any input.

Window names are data, not policy.  A collector classifies each reported
window as either FIVE_HOUR or WEEKLY, so scoped model windows (for example,
"Fable") automatically receive the weekly threshold.
"""

from dataclasses import dataclass, field, replace
from enum import Enum
import math
import re
from typing import Iterable, List, Mapping, Optional, Sequence, Tuple


def claude_wall_kind(value: object) -> str:
    """Normalize the reviewed dialog wrappers to their provider quota scope."""
    kind = str(value or "").lower()
    return {
        "usage-limit-dialog": "session",
        "usage-limit-dialog-usage": "usage",
        "usage-limit-dialog-fable": "fable",
    }.get(kind, kind)


class WindowKind(str, Enum):
    """Threshold family for a provider usage window."""

    FIVE_HOUR = "five_hour"
    WEEKLY = "weekly"


def claude_observation_freshness_seconds(config: object) -> float:
    """Return direct usage-evidence freshness from the shared runtime shape.

    This deliberately keeps Python's established numeric treatment of bools:
    ``True`` and ``False`` are finite values before the existing lower/upper
    clamps.  Invalid and non-finite values use their documented defaults.
    """
    runtime = config if isinstance(config, Mapping) else {}
    probing = runtime.get("probing")
    probing = probing if isinstance(probing, Mapping) else {}

    def config_number(values: Mapping[object, object], key: str, default: float) -> float:
        try:
            value = float(values.get(key, default))
        except (TypeError, ValueError):
            return default
        return value if math.isfinite(value) else default

    direct = max(900.0, config_number(probing, "directMinIntervalSeconds", 900.0))
    minimum = direct + 300.0
    return max(
        minimum,
        config_number(probing, "observationFreshnessSeconds", minimum),
    )


@dataclass(frozen=True)
class Window:
    """One known usage window, expressed as a percentage from 0 upward."""

    name: str
    used_percent: float
    kind: WindowKind
    resets_at: Optional[float] = None


def usage_reset_evidence_complete(windows: Sequence[Window]) -> bool:
    """Whether Claude usage has enough reset evidence to be trusted.

    A zero-percent window without a deadline is an idle window whose reset
    clock has not started, not a data hole. Positive usage still requires its
    own reset deadline. This applies equally to five-hour, account-wide
    weekly, and model-scoped weekly windows.
    """

    return bool(windows) and all(
        window.used_percent == 0.0 or window.resets_at is not None
        for window in windows
    )


@dataclass(frozen=True)
class AccountSnapshot:
    """Usage observation for one account.

    ``observed_at`` is when the provider usage was fresh, not merely when the
    collector ran.  For cswap, callers should use ``now-usageAgeSeconds``.
    Any error, absent windows, or observation older than ``stale_max_seconds``
    makes the account UNKNOWN.  UNKNOWN accounts are never switch targets.
    ``probe_error`` records a failed current probe separately from ``error`` so
    a still-valid cached observation can remain policy input without presenting
    the telemetry path as healthy.

    """

    account_id: str
    windows: Tuple[Window, ...] = ()
    observed_at: Optional[float] = None
    error: Optional[str] = None
    probe_error: Optional[str] = None
    # Observation timestamp for positive, account-authenticated usage. Stale
    # cached records may carry it, but only evidence newer than an auth failure
    # proves that a previously rejected credential has recovered.
    probe_succeeded_at: Optional[float] = None
    # Request/reservation start for the successful Codex observation. It remains
    # the reset-boundary clock; latch causality uses ``probe_generation``.
    probe_started_at: Optional[float] = None
    # Durable per-home sequence captured at direct-read admission. A latch
    # write advances its generation, making wall-clock rollback irrelevant to
    # whether a response may clear the latch.
    probe_generation: Optional[int] = 0
    # The Codex WHAM endpoint's explicit capacity verdict. ``True`` is the
    # positive evidence required to clear a usage-limit latch; a successful
    # parse with ``allowed`` absent is not enough.
    probe_allowed: Optional[bool] = None
    # Whether this tick contains a current, successful provider observation.
    # Cached usage remains useful for scoring while telemetry is rate-limited,
    # but it is not evidence that can erase an earned unknown-telemetry streak.
    valid_observation: bool = True
    # A provider-rendered session/usage/weekly limit banner attributed to this
    # account is authoritative wall evidence.  It is account-scoped so a pane
    # running under an inactive home excludes only that home from selection.
    limit_observed: bool = False
    limit_resets_at: Optional[float] = None
    # The matched product banner's first observation is separate from the
    # account usage observation: only a matching API window observed strictly
    # later may supply a deadline for an otherwise unparseable banner.
    limit_observed_at: Optional[float] = None
    limit_kind: Optional[str] = None
    # Local credential evidence used only for Claude's confirmed-wall escape
    # hatch. It never makes unknown usage healthy and never authorizes an
    # ordinary telemetry-unknown or auth-failure switch.
    credential_usable: bool = False
    # Banner confidence has two tiers. One anchored final-line sighting may
    # escape only to fresh-known capacity; an unknown-usage last resort needs
    # either a second consecutive sighting or an adjacent parsed reset marker.
    limit_last_resort_confirmed: bool = False
    # Provider observations without enough reset evidence are not capacity
    # proof. A zero-percent idle window may omit its reset; positive windows
    # may not.
    reset_evidence_complete: bool = True
    # The Claude response explicitly omitted a five-hour window while giving
    # a complete weekly reading. A malformed present 5h window never sets this.
    five_hour_not_applicable: bool = False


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
    weekly_threshold: float = 90.0
    ladder_percent: float = 99.0
    cooldown_seconds: float = 300.0
    hysteresis: float = 0.05
    unknown_ticks: int = 3
    # Runtime construction derives provider freshness via
    # observation_freshness_seconds; the default matches the 900s direct
    # interval plus 300s grace.
    stale_max_seconds: float = 1200.0
    ladder_rotation_seconds: float = 900.0
    rideable_five_hour_pct: float = 75.0
    # Claude normally reports a 5h session window; a verified weekly-only
    # response may opt out per account. Codex reports only a weekly window.
    require_five_hour: bool = True
    # Session-pressure override. A 5h window at/over threshold means the active
    # account is minutes from serving NOTHING, so it must leave even when the
    # ordinary score comparison says otherwise.
    #
    # Why this exists: `score` is max(used/threshold) across ALL windows,
    # INCLUDING per-model scoped ones (e.g. scoped:Fable). A candidate whose
    # Fable window is spent therefore scores as badly as a fully-consumed
    # account, even though its 5h and account-wide weekly are wide open and it
    # would serve every other model fine. Measured 2026-07-26: the active
    # account sat at 97% 5h while five accounts had a 0% 5h, and the switch was
    # refused because the best candidate's Fable-inflated score left an
    # improvement of 0.032 — just under the 0.05 hysteresis. A scoped window
    # gates a MODEL, not an ACCOUNT, so it must never veto escaping a spent
    # session. This path ranks purely on 5h headroom and bypasses hysteresis.
    session_pressure_switch: bool = True
    session_pressure_margin: float = 20.0
    # Lane handoffs move Claude Code sessions, which are presently Fable
    # sessions. A scoped Fable window at this threshold therefore cannot be a
    # handoff destination. ``None`` keeps non-lane policy behavior unchanged.
    fable_exchange_threshold: Optional[float] = None
    # Summed scoped:Fable headroom the Claude fleet must retain before one
    # fleet-scoped availability incident opens.
    fable_reserve_floor_pct: float = 20.0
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
    # JSON-safe keys are ``provider|active-account-id``.  The provider-only
    # entry is retained as a legacy/status mirror, but never used once scoped
    # entries exist for that provider.
    unknown_active_ticks: Mapping[str, int] = field(default_factory=dict)
    # Pointer movement alone is not evidence. This baseline keeps the provider
    # total monotonic while a newly observed owner's scoped streak starts at 0.
    unknown_active_baselines: Mapping[str, int] = field(default_factory=dict)
    # The current owner of the provider's unknown-telemetry streak.  It makes
    # ownerless legacy counters safely discardable during upgrades/restarts.
    unknown_active_accounts: Mapping[str, str] = field(default_factory=dict)
    # Start of an active account's unknown episode on the policy wall clock.
    # This makes a missing observation actionable after a bounded interval
    # without treating a timestamp-less record as instantly stale.
    unknown_active_since: Mapping[str, float] = field(default_factory=dict)
    last_harvest_at: Mapping[str, float] = field(default_factory=dict)
    harvested_resets: Mapping[str, Mapping[str, float]] = field(default_factory=dict)
    # Confirmed credential failures are sticky until the account later returns
    # a valid probe.  This remains nested so it serializes as normal JSON.
    auth_dead_accounts: Mapping[str, Mapping[str, bool]] = field(default_factory=dict)
    # Timestamps of the failures that set each auth-dead latch.  A successful
    # probe must be strictly newer than this observation to clear the latch.
    auth_dead_at: Mapping[str, Mapping[str, float]] = field(default_factory=dict)
    # Per-account provider quota exhaustion. Values are JSON-shaped records:
    # {observedAt, resetAt (optional), reason="usage-limit"}.
    exhausted: Mapping[str, Mapping[str, object]] = field(default_factory=dict)
    # Claude product walls are retained by physical config home so ownership
    # survives pointer and slot-label changes.
    walled: Mapping[str, Mapping[str, object]] = field(default_factory=dict)
    # Emergency decisions may bypass cooldown once. If that switch does not
    # land, remember the source (plus the attempted target for diagnostics)
    # independently from ``last_switch_at``; the daemon intentionally rolls
    # that ordinary timestamp back on failure. The throttle belongs to the
    # source account, so changing targets cannot create an attempt storm.
    unlanded_switch_attempts: Mapping[str, Tuple[str, str, float]] = field(
        default_factory=dict
    )


@dataclass(frozen=True)
class AccountEvaluation:
    """Derived account health exposed for runtime status and watcher use."""

    account_id: str
    known: bool
    score: Optional[float]
    max_raw_percent: Optional[float]
    hard_limit: bool
    unknown_reason: Optional[str] = None
    five_hour_percent: Optional[float] = None
    universal_blocked: bool = False
    # Per-dimension usage, kept separate so target selection can express the
    # owner's tier rule: prefer an account with headroom on ALL THREE
    # (session / weekly / per-model), and only fall back to one that is merely
    # universally healthy. `max_raw_percent` cannot express that — it collapses
    # every window into one number.
    weekly_percent: Optional[float] = None
    scoped_percent: Optional[float] = None
    fable_percent: Optional[float] = None
    auth_dead: bool = False
    # Local control-plane exclusions are distinct from unavailable provider
    # telemetry.  An excluded active home must leave immediately; a telemetry
    # failure must retain the conservative unknown-telemetry behavior.
    ineligible_reason: Optional[str] = None

    @property
    def healthy(self) -> bool:
        return (
            self.known
            and self.score is not None
            and self.score < 1.0
            and not self.auth_dead
            and self.ineligible_reason is None
        )

    @property
    def red(self) -> bool:
        return self.known and self.score is not None and self.score >= 1.0

    @property
    def session_blocked(self) -> bool:
        """The 5h session window is fully spent — the account cannot serve ANY
        request right now, even models whose weekly/scoped window has headroom."""
        return self.five_hour_percent is not None and self.five_hour_percent >= 100.0

    @property
    def fully_blocked(self) -> bool:
        """A UNIVERSAL window (5h or account-wide weekly, not a per-model scoped
        window) is at 100% — the account can serve NOTHING. Distinct from a
        merely scope-blocked account (e.g. Fable at 100% but other models free)."""
        return self.session_blocked or self.universal_blocked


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


def evidence_is_fresh(
    observed_at: Optional[float], config: PolicyConfig, now: float
) -> bool:
    """Return whether provider evidence is recent enough to authorize policy.

    This is the one freshness boundary for latch reconciliation and switch
    target evidence. Keeping it shared prevents a stale snapshot from being
    rejected by one path and admitted by another.
    """

    if observed_at is None:
        return False
    return now - float(observed_at) <= config.stale_max_seconds


def has_fresh_usage_evidence(
    account: AccountSnapshot, config: PolicyConfig, now: float
) -> bool:
    """A target is known only when every reported window is freshly observed.

    Reset inference may safely classify an old window for the active account,
    but it is not a fresh provider observation and cannot authorize launching
    work on that home.
    """

    if (
        account.error is not None
        or not account.windows
        or not account.reset_evidence_complete
    ):
        return False
    for window in account.windows:
        window_observed_at = getattr(window, "observed_at", None)
        if window_observed_at is None:
            window_observed_at = account.observed_at
        if not evidence_is_fresh(window_observed_at, config, now):
            return False
    return True


def codex_latch_generation(latch: object) -> int:
    """Return a non-negative Codex latch generation, migrating legacy to zero."""

    if not isinstance(latch, Mapping):
        return 0
    value = latch.get("generation")
    if not isinstance(value, int) or isinstance(value, bool):
        return 0
    return max(0, value)


def next_codex_latch_generation(latch: object) -> int:
    """Advance the durable per-home latch sequence."""

    return codex_latch_generation(latch) + 1


def _codex_latch_already_owns_observation(
    latch: object, account: AccountSnapshot,
) -> bool:
    """Return whether this admitted observation already created ``latch``."""

    if not isinstance(latch, Mapping) or not _codex_latch_has_generation(latch):
        return False
    probe_generation = account.probe_generation
    return bool(
        isinstance(probe_generation, int)
        and not isinstance(probe_generation, bool)
        and probe_generation < codex_latch_generation(latch)
    )


def _codex_latch_has_generation(latch: Mapping[object, object]) -> bool:
    value = latch.get("generation")
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def codex_exhaustion_latch_clear_proven(
    latch: object,
    account: Optional[AccountSnapshot],
    config: PolicyConfig,
    now: float,
) -> bool:
    """Whether post-latch evidence proves one Codex home recovered.

    A read may clear only when it was admitted at or after the latch
    generation. At or after reset, it must also begin strictly after that
    expiry. This keeps an expired latch as control-path provenance until a
    post-reset read succeeds while still allowing expiry itself to unblock
    policy probing. A legacy latch without a generation is retained until the
    state writer stamps its generation, so pre-migration cached evidence can
    never authorize a launch.
    """

    if not isinstance(latch, Mapping):
        return False
    if (
        account is None
        or account.probe_allowed is not True
        or not has_fresh_usage_evidence(account, config, now)
    ):
        return False
    reset_at = latch.get("resetAt")
    if not _codex_latch_has_generation(latch):
        return False
    if (
        account.probe_generation is None
        or not isinstance(account.probe_generation, int)
        or isinstance(account.probe_generation, bool)
        or account.probe_generation < codex_latch_generation(latch)
    ):
        return False
    if (
        isinstance(reset_at, (int, float))
        and not isinstance(reset_at, bool)
        and now >= float(reset_at)
        and (
            account.probe_started_at is None
            or float(account.probe_started_at) <= float(reset_at)
        )
    ):
        return False
    return not any(
        window.used_percent >= 100.0 and not window.name.startswith("scoped:")
        for window in account.windows
    )


def codex_exhaustion_latch_active(
    latch: object,
    account: Optional[AccountSnapshot],
    config: PolicyConfig,
    now: float,
) -> bool:
    """Whether one Codex usage-limit latch still excludes policy probing."""

    if not isinstance(latch, Mapping):
        return False
    reset_at = latch.get("resetAt")
    if (
        isinstance(reset_at, (int, float))
        and not isinstance(reset_at, bool)
        and now >= float(reset_at)
    ):
        return False
    return not codex_exhaustion_latch_clear_proven(latch, account, config, now)


def codex_home_is_fresh_healthy(
    snapshot: ProviderSnapshot,
    evaluation: AccountEvaluation,
    state: PolicyState,
    config: PolicyConfig,
    now: float,
    actual_limit_fallback: bool = False,
) -> bool:
    """The single predicate authorizing a Codex process-boundary launch.

    Ordinary launches require the configured proactive thresholds.  A current,
    proven 100%-limit source may instead use a fresh, allowed, non-exhausted
    peer that remains able to serve, even when that peer is already in the
    proactive-pressure band.  The exception is deliberately supplied by the
    caller's proven-source context; it never turns a 95% pressure observation
    into ordinary launch health.
    """

    if snapshot.provider != "codex":
        return False
    observed = next(
        (
            account
            for account in snapshot.accounts
            if account.account_id == evaluation.account_id
        ),
        None,
    )
    provider_auth_dead = state.auth_dead_accounts.get("codex", {})
    if not isinstance(provider_auth_dead, Mapping):
        provider_auth_dead = {}
    ordinary_healthy = evaluation.healthy
    serviceable_fallback = bool(
        actual_limit_fallback
        and evaluation.known
        and not evaluation.fully_blocked
    )
    return bool(
        observed is not None
        and observed.probe_allowed is True
        and not observed.limit_observed
        and (ordinary_healthy or serviceable_fallback)
        and evaluation.account_id not in provider_auth_dead
        and not (
            isinstance(state.exhausted.get(evaluation.account_id), Mapping)
            and not codex_exhaustion_latch_clear_proven(
                state.exhausted.get(evaluation.account_id), observed, config, now
            )
        )
        and has_fresh_usage_evidence(observed, config, now)
    )


def codex_actual_limit_fallback(
    snapshot: ProviderSnapshot,
    config: PolicyConfig,
    now: float,
    source_account_id: Optional[str] = None,
    source_wall_proven: bool = False,
) -> bool:
    """Whether this Codex source has proved a real limit, not pressure.

    The optional source is an exact current watcher hit. A global active-home
    latch must never be borrowed by a different pane's source.
    """

    if source_account_id is not None and not source_wall_proven:
        return False
    source = source_account_id or snapshot.active_account_id
    observed = next(
        (
            account for account in snapshot.accounts
            if account.account_id == source
        ),
        None,
    )
    return bool(
        (source_wall_proven and observed is not None)
        or (source_account_id is None and snapshot.hard_limit_observed)
        or (
            observed is not None
            and has_fresh_usage_evidence(observed, config, now)
            and any(
                window.used_percent >= 100.0
                and not window.name.startswith("scoped:")
                and not (
                    window.resets_at is not None
                    and observed.observed_at is not None
                    and float(observed.observed_at) < window.resets_at <= now
                )
                for window in observed.windows
            )
        )
    )


def valid_account_observation(
    account: AccountSnapshot, config: PolicyConfig, now: float
) -> bool:
    """The one predicate that may clear unknown-account evidence."""

    return bool(
        account.limit_observed
        or (
            account.valid_observation
            and not account.error
            and not account.probe_error
            and has_fresh_usage_evidence(account, config, now)
        )
    )


def explicit_exclusion_reason(account: AccountSnapshot) -> Optional[str]:
    """Return a local control-plane exclusion, never a provider failure.

    The Codex collector represents duplicate homes as an account with no
    windows and ``error="duplicate of ..."``; the control path uses the
    ``control-excluded`` sentinel.  Those states are authoritative local
    routing decisions, unlike a 401/429/transport error, so an active account
    in either state must not accumulate unknown-telemetry ticks before moving.
    A consumer-reported responses-API 401 (``codex-auth-failure until ...``)
    is the same kind of bounded local exclusion, not a probe result.
    """

    error = (account.error or "").strip().lower()
    if (
        error == "control-excluded"
        or error.startswith("duplicate of ")
        or error.startswith("codex-auth-failure")
        or error in (
            "mode-not-0700",
            "credentials-mode-not-0600",
            "desktop-app-home",
        )
    ):
        return error
    return None


def evaluate_account(
    account: AccountSnapshot, config: PolicyConfig, now: float
) -> AccountEvaluation:
    """Classify one account without consulting any other account."""

    if account.error:
        return AccountEvaluation(
            account.account_id, False, None, None, False, "error: %s" % account.error
        )
    if not account.reset_evidence_complete:
        return AccountEvaluation(
            account.account_id,
            False,
            None,
            None,
            False,
            "missing reset time in usage observation",
        )
    if account.observed_at is None:
        return AccountEvaluation(
            account.account_id, False, None, None, False, "missing usage timestamp"
        )
    # Freshness is per window. A reset invalidates only that window's old
    # percentage and becomes a zero-usage observation at the reset timestamp;
    # it must not make a stale weekly/scoped observation look fresh. Collectors
    # currently provide one account timestamp, while richer/test snapshots may
    # attach ``observed_at`` to individual window-shaped values.
    window_states = []
    for window in account.windows:
        observed_at = getattr(window, "observed_at", None)
        if observed_at is None:
            observed_at = account.observed_at
        reset_since_observation = (
            window.resets_at is not None
            and observed_at < window.resets_at <= now
        )
        effective_window = (
            replace(window, used_percent=0.0)
            if reset_since_observation else window
        )
        effective_observed_at = (
            window.resets_at if reset_since_observation else observed_at
        )
        threshold = (
            config.five_hour_threshold
            if window.kind == WindowKind.FIVE_HOUR
            else config.weekly_threshold
        )
        window_states.append(
            (
                effective_window,
                max(0.0, now - effective_observed_at),
                effective_window.used_percent >= threshold,
            )
        )

    # A confirmed threshold breach is monotonic until newer positive evidence
    # replaces it: rate limiting or transport failure cannot make consumed
    # quota reappear. Target eligibility independently requires fresh source
    # evidence below, so retaining a stale breach for active-account safety can
    # never turn it into a switch destination.
    actionable_observation = any(
        actionable for _window, _age, actionable in window_states
    )
    actionable_universal = any(
        actionable and not window.name.startswith("scoped:")
        for window, _age, actionable in window_states
    )
    stale_non_actionable_ages = [
        age for _window, age, actionable in window_states
        if not evidence_is_fresh(now - age, config, now) and not actionable
    ]
    if stale_non_actionable_ages and not actionable_observation:
        age = max(stale_non_actionable_ages)
        return AccountEvaluation(
            account.account_id,
            False,
            None,
            None,
            False,
            "stale usage (%.0fs)" % age,
        )
    effective_windows = tuple(
        window for window, age, actionable in window_states
        if evidence_is_fresh(now - age, config, now) or actionable
    )
    if not effective_windows:
        return AccountEvaluation(
            account.account_id, False, None, None, False, "missing usage windows"
        )

    scores = []
    raw = []
    five_hour_percent: Optional[float] = None
    weekly_percent: Optional[float] = None
    scoped_percent: Optional[float] = None
    fable_percent: Optional[float] = None
    universal_blocked = False
    for window in effective_windows:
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
        if window.kind == WindowKind.FIVE_HOUR:
            five_hour_percent = (
                window.used_percent if five_hour_percent is None
                else max(five_hour_percent, window.used_percent)
            )
        if window.kind == WindowKind.WEEKLY:
            if window.name.startswith("scoped:"):
                scoped_percent = (
                    window.used_percent if scoped_percent is None
                    else max(scoped_percent, window.used_percent)
                )
                if window.name.removeprefix("scoped:").casefold() == "fable":
                    fable_percent = (
                        window.used_percent if fable_percent is None
                        else max(fable_percent, window.used_percent)
                    )
            else:
                weekly_percent = (
                    window.used_percent if weekly_percent is None
                    else max(weekly_percent, window.used_percent)
                )
        # A UNIVERSAL window at 100% blocks everything; a scoped per-model window
        # (name "scoped:...") at 100% only blocks that model.
        if window.used_percent >= 100.0 and not window.name.startswith("scoped:"):
            universal_blocked = True

    # Require 5h unless the provider response explicitly established that this
    # account is weekly-only; an unexplained missing window remains unknown.
    if (
        config.require_five_hour
        and five_hour_percent is None
        and not actionable_universal
    ):
        return AccountEvaluation(
            account.account_id, False, None, None, False, "missing 5h session window"
        )

    return AccountEvaluation(
        account.account_id,
        True,
        max(scores),
        max(raw),
        any(value >= 100.0 for value in raw),
        None,
        five_hour_percent,
        universal_blocked,
        weekly_percent,
        scoped_percent,
        fable_percent,
    )


def healthy_candidates(result: PolicyResult) -> Tuple[AccountEvaluation, ...]:
    """Return known sub-threshold accounts, ordered by score then id."""

    return tuple(
        sorted(
            (account for account in result.accounts if account.healthy),
            key=_score_key,
        )
    )


FABLE_WINDOW_NAME = "scoped:fable"
FABLE_BIN_PERCENT = 5.0


def fable_used_percent(account: AccountEvaluation) -> float:
    """Return Fable usage for ranking; absent means the model is uncapped."""

    return account.fable_percent if account.fable_percent is not None else 0.0


def fable_headroom_percent(account: AccountEvaluation) -> float:
    """Return percentage points of Fable this account can still serve."""

    return max(0.0, 100.0 - fable_used_percent(account))


def _fable_key(account: AccountEvaluation) -> float:
    """Ascending rank: the most Fable headroom sorts first in five-point bins."""

    return float(int(fable_used_percent(account) // FABLE_BIN_PERCENT))


def fable_reserve(result: "PolicyResult") -> Tuple[float, Tuple[str, ...]]:
    """Summed Fable headroom over accounts policy can still route to."""

    provider_auth_dead = result.next_state.auth_dead_accounts.get("claude", {})
    if not isinstance(provider_auth_dead, Mapping):
        provider_auth_dead = {}
    admissible = tuple(
        account
        for account in result.accounts
        if account.known
        and not account.fully_blocked
        and not account.auth_dead
        and account.account_id not in provider_auth_dead
        and account.account_id not in result.next_state.exhausted
    )
    return (
        sum(fable_headroom_percent(account) for account in admissible),
        tuple(account.account_id for account in admissible),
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
) -> Tuple[int, float, float, float, str]:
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
    return (
        tier,
        _fable_key(account),
        resets_at,
        account.score,
        account.account_id,
    )


def rank_healthy_accounts(
    snapshot: ProviderSnapshot, evaluations: Sequence[AccountEvaluation],
    config: PolicyConfig, now: float,
) -> Tuple[AccountEvaluation, ...]:
    """Return the policy's healthy accounts in the same rank order it uses."""

    by_id = {account.account_id: account for account in snapshot.accounts}
    return tuple(sorted(
        (account for account in evaluations if account.healthy),
        key=lambda account: _reset_score_key(account, by_id, config, now),
    ))


def select_codex_target(
    snapshot: ProviderSnapshot,
    evaluations: Sequence[AccountEvaluation],
    state: PolicyState,
    config: PolicyConfig,
    now: float,
    preferred: Optional[str] = None,
    include_active: bool = False,
    actual_limit_fallback: bool = False,
) -> Optional[AccountEvaluation]:
    """Return the only home authorized as a Codex pointer destination.

    Derived evaluations are intentionally insufficient: reset inference can
    make an old 100% observation look healthy after its reset time passes.
    Pointer authorization therefore joins the derived health classification
    back to the raw account snapshot and requires fresh usage evidence. Every
    runtime path that may write or retain a pointer target calls this selector.
    """

    if snapshot.provider != "codex":
        return None
    snapshots_by_id = {
        account.account_id: account for account in snapshot.accounts
    }
    candidates = [
        account
        for account in evaluations
        if (
            (include_active or account.account_id != snapshot.active_account_id)
            and codex_home_is_fresh_healthy(
                snapshot, account, state, config, now,
                actual_limit_fallback=actual_limit_fallback,
            )
        )
    ]
    if preferred is not None:
        for account in candidates:
            if account.account_id == preferred:
                return account
    # A real wall needs the most remaining serviceable capacity first.  The
    # ordinary reset-aware rank is only a tie-breaker: a reset one minute
    # sooner must not make 1% remaining outrank 5% remaining.
    def _target_key(account: AccountEvaluation) -> object:
        reset_key = _reset_score_key(account, snapshots_by_id, config, now)
        if actual_limit_fallback:
            return (
                max((value for value in (account.five_hour_percent, account.weekly_percent)
                     if value is not None), default=float("inf")),
                reset_key,
            )
        return reset_key

    return min(
        candidates,
        key=_target_key,
        default=None,
    )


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
    episode_now: Optional[float] = None,
) -> PolicyResult:
    """Evaluate one provider observation and return decisions plus next state.

    A switch timestamp is recorded when a switch is *decided*.  If execution
    fails, the runtime should retain the old timestamp so the next tick can
    retry (notably cswap's retryable credential-lock timeout).
    """
    # The daemon evaluates completed observations at the lock-acquisition
    # wall time. Keep episode and cooldown clocks anchored to tick start.
    decision_now = now if episode_now is None else episode_now

    # Self-configuring 5h requirement: only distrust a missing 5h window when the
    # provider actually reports one (Claude does; Codex reports weekly only). This
    # makes the invariant automatic — no config key or migration can leave an
    # upgraded Codex install with every account wrongly UNKNOWN.
    provider_reports_five_hour = any(
        window.kind == WindowKind.FIVE_HOUR
        for account in snapshot.accounts
        for window in account.windows
    )
    effective_config = (
        config if provider_reports_five_hour
        else replace(config, require_five_hour=False)
    )
    provider = snapshot.provider

    snapshots_by_id = {account.account_id: account for account in snapshot.accounts}

    stored_exhausted = state.exhausted if isinstance(state.exhausted, Mapping) else {}
    exhausted = {
        str(account_id): dict(latch)
        for account_id, latch in stored_exhausted.items()
        if isinstance(account_id, str) and isinstance(latch, Mapping)
    }
    stored_walled = state.walled if isinstance(state.walled, Mapping) else {}
    walled = {
        str(home): dict(latch)
        for home, latch in stored_walled.items()
        if isinstance(home, str)
        and isinstance(latch, Mapping)
        and not (
            isinstance(latch.get("resetAt"), (int, float))
            and now >= float(latch["resetAt"])
        )
    }
    # Physical-home wall latches are the durable routing authority. Rebuild
    # the account exclusion even when an older/partially-written state lost
    # its derived `exhausted` mirror, so no rotation can select a home whose
    # current session already proved the Fable cap (or another provider wall).
    for latch in walled.values():
        account_id = str(latch.get("accountId") or "")
        if not account_id:
            continue
        exclusion = {
            "observedAt": latch.get("observedAt", now),
            "reason": "provider-wall",
            "lastResortConfirmed": bool(latch.get("lastResortConfirmed")),
            "wallKind": latch.get("wallKind"),
        }
        if isinstance(latch.get("resetAt"), (int, float)):
            exclusion["resetAt"] = float(latch["resetAt"])
        exhausted[account_id] = exclusion
    # Provider wall evidence is account-scoped and applies to both providers.
    # Codex reset expiry unblocks probing but the latch remains as a tombstone
    # until fresh post-expiry headroom proves control admission safe. Claude
    # provider-wall expiry retains its separate historical contract.
    for account_id, latch in list(exhausted.items()):
        reset_at = latch.get("resetAt")
        if provider == "codex" and codex_exhaustion_latch_clear_proven(
            latch, snapshots_by_id.get(account_id), effective_config, now
        ):
            exhausted.pop(account_id, None)
        elif (
            provider != "codex"
            and latch.get("reason") == "provider-wall"
            and isinstance(reset_at, (int, float))
            and now >= float(reset_at)
        ):
            exhausted.pop(account_id, None)

    for observed in snapshot.accounts:
        fresh_universal_blocks = []
        if provider == "codex":
            for window in observed.windows:
                window_observed_at = getattr(window, "observed_at", None)
                if window_observed_at is None:
                    window_observed_at = observed.observed_at
                if (
                    window.used_percent >= 100.0
                    and not window.name.startswith("scoped:")
                    and observed.error is None
                    and window_observed_at is not None
                    and evidence_is_fresh(window_observed_at, config, now)
                    and not (
                        window.resets_at is not None
                        and float(window_observed_at) < window.resets_at <= now
                    )
                ):
                    fresh_universal_blocks.append((window, window_observed_at))
            banner = (
                snapshot.hard_limit_observed
                and observed.account_id == snapshot.active_account_id
            )
            confirmed = bool(fresh_universal_blocks) or banner
            if confirmed:
                observed_at = now if banner else max(
                    float(item[1]) for item in fresh_universal_blocks
                )
                latch = exhausted.get(observed.account_id)
                if banner or not _codex_latch_already_owns_observation(
                    latch, observed
                ):
                    reset_candidates = [
                        float(window.resets_at)
                        for window in observed.windows
                        if window.resets_at is not None
                        and not window.name.startswith("scoped:")
                    ]
                    replacement = {
                        "observedAt": observed_at,
                        "reason": "usage-limit",
                        "generation": next_codex_latch_generation(latch),
                    }
                    if reset_candidates:
                        replacement["resetAt"] = min(reset_candidates)
                    exhausted[observed.account_id] = replacement
        provider_banner = snapshot.hard_limit_observed and (
            observed.account_id == snapshot.active_account_id
        )
        confirmed_wall = observed.limit_observed or provider_banner
        if confirmed_wall and provider == "claude":
            observed_at = (
                float(observed.limit_observed_at)
                if observed.limit_observed
                and isinstance(observed.limit_observed_at, (int, float))
                else now
            )
            replacement = {
                "observedAt": observed_at,
                "reason": "provider-wall",
                "lastResortConfirmed": bool(
                    observed.limit_last_resort_confirmed
                ),
            }
            if observed.limit_resets_at is not None:
                replacement["resetAt"] = float(observed.limit_resets_at)
            else:
                expected_name = {
                    "session": "fivehour",
                    "usage": "sevenday",
                    "fable": "scoped:fable",
                }.get(claude_wall_kind(observed.limit_kind))
                matching_resets = [
                    float(window.resets_at)
                    for window in observed.windows
                    if expected_name is not None
                    and window.name.lower() == expected_name
                    and window.resets_at is not None
                    and isinstance(observed.observed_at, (int, float))
                    and isinstance(observed.limit_observed_at, (int, float))
                    and float(observed.observed_at)
                    > float(observed.limit_observed_at)
                ]
                if matching_resets:
                    replacement["resetAt"] = min(matching_resets)
            existing_latch = exhausted.get(observed.account_id)
            prior_at = (
                float(existing_latch.get("observedAt"))
                if isinstance(existing_latch, Mapping)
                and isinstance(existing_latch.get("observedAt"), (int, float))
                else float("-inf")
            )
            if observed_at >= prior_at:
                exhausted[observed.account_id] = replacement
    if (
        snapshot.hard_limit_observed
        and snapshot.active_account_id
        and snapshot.active_account_id not in snapshots_by_id
    ):
        existing_latch = exhausted.get(snapshot.active_account_id)
        replacement = {
            "observedAt": now,
            "reason": "provider-wall" if provider == "claude" else "usage-limit",
        }
        if provider == "codex":
            replacement["generation"] = next_codex_latch_generation(existing_latch)
        exhausted[snapshot.active_account_id] = replacement

    def _confirmed_auth_failure(error: Optional[str]) -> bool:
        """Return true only for an explicit provider/auth failure marker.

        In particular, ``transport: certificate revoked`` is a transport
        failure, not evidence that the account credential is revoked.  Current
        collectors emit ``auth-401`` for an explicit direct HTTP 401.  A 403
        is transport/edge uncertainty, not evidence that a credential is
        invalid, and must never latch a home dead.
        """
        if not error:
            return False
        lowered = error.lower().strip()
        return bool(
            lowered in ("credentials-empty", "auth-401")
            or "invalid_grant" in lowered
            or re.match(r"^auth:http_status=401\b", lowered)
            or re.match(r"^http(?:\s+(?:status|error))?[\s:/-]+401\b", lowered)
        )

    # A successful usage probe clears a prior auth latch.  Failed/absent probes
    # deliberately do not: cached usage and a 429/transport result do not prove
    # the credential started working again.
    auth_dead_accounts = {
        name: dict(accounts)
        for name, accounts in state.auth_dead_accounts.items()
        if isinstance(accounts, Mapping)
    }
    auth_dead_at = {
        name: {
            account_id: float(observed_at)
            for account_id, observed_at in accounts.items()
            if isinstance(observed_at, (int, float))
        }
        for name, accounts in state.auth_dead_at.items()
        if isinstance(accounts, Mapping)
    }
    provider_auth_dead = auth_dead_accounts.setdefault(provider, {})
    provider_auth_dead_at = auth_dead_at.setdefault(provider, {})
    for observed in snapshot.accounts:
        if _confirmed_auth_failure(observed.probe_error):
            provider_auth_dead[observed.account_id] = True
            provider_auth_dead_at[observed.account_id] = decision_now
        elif (
            observed.probe_succeeded_at is not None
            and observed.probe_succeeded_at > provider_auth_dead_at.get(
                observed.account_id, float("-inf")
            )
        ):
            provider_auth_dead.pop(observed.account_id, None)
            provider_auth_dead_at.pop(observed.account_id, None)
    if not provider_auth_dead:
        auth_dead_accounts.pop(provider, None)
    if not provider_auth_dead_at:
        auth_dead_at.pop(provider, None)

    raw_evaluations = tuple(
        replace(
            evaluate_account(
                account,
                replace(effective_config, require_five_hour=False)
                if account.five_hour_not_applicable else effective_config,
                now,
            ),
            auth_dead=bool(provider_auth_dead.get(account.account_id, False)),
            ineligible_reason=explicit_exclusion_reason(account),
        )
        for account in snapshot.accounts
    )
    evaluations = tuple(
        replace(
            account,
            known=True,
            score=float("inf"),
            max_raw_percent=100.0,
            hard_limit=True,
            unknown_reason="latched usage limit",
            five_hour_percent=None,
            universal_blocked=True,
            weekly_percent=100.0,
            scoped_percent=None,
            fable_percent=None,
        )
        if account.account_id in exhausted else account
        for account in raw_evaluations
    )
    by_id = {account.account_id: account for account in evaluations}
    active = by_id.get(snapshot.active_account_id)

    last_switch = dict(state.last_switch_at)
    last_rotation = dict(state.last_ladder_rotation_at)
    ladders = dict(state.ladder_active)
    unknown_ticks = dict(state.unknown_active_ticks)
    unknown_baselines = dict(state.unknown_active_baselines)
    unknown_accounts = dict(state.unknown_active_accounts)
    unknown_since = {
        key: float(value)
        for key, value in state.unknown_active_since.items()
        if isinstance(key, str) and isinstance(value, (int, float))
    }
    unlanded_attempts = dict(state.unlanded_switch_attempts)
    last_harvest = dict(state.last_harvest_at)
    harvested_resets = {
        name: dict(resets) for name, resets in state.harvested_resets.items()
    }
    was_ladder = bool(ladders.get(provider, False))
    started_in_ladder = was_ladder
    decisions = []  # type: List[Decision]

    def _unknown_key(account_id: str) -> str:
        return "%s|%s" % (provider, account_id)

    current_active = snapshot.active_account_id
    previous_active = unknown_accounts.get(provider)
    prior_attempt = unlanded_attempts.get(provider)
    valid_prior_attempt = (
        isinstance(prior_attempt, (list, tuple))
        and len(prior_attempt) == 3
    )
    if not valid_prior_attempt or (
        current_active and current_active != prior_attempt[0]
    ):
        # A landed switch (or any other non-empty identity change) ends this
        # source's retry run. An identity-less collector tick proves nothing and
        # must preserve the throttle. Invalid legacy state is safe to discard.
        unlanded_attempts.pop(provider, None)
    if current_active and previous_active != current_active:
        current_observation = snapshots_by_id.get(current_active)
        if current_observation is not None and valid_account_observation(
            current_observation, effective_config, now
        ):
            unknown_ticks[provider] = 0
            unknown_ticks[_unknown_key(current_active)] = 0
            unknown_baselines[provider] = 0
            unknown_since.pop(_unknown_key(current_active), None)
        else:
            unknown_baselines[provider] = int(unknown_ticks.get(provider, 0))
            unknown_ticks.setdefault(_unknown_key(current_active), 0)
            unknown_since.setdefault(_unknown_key(current_active), decision_now)
        unknown_accounts[provider] = current_active

    def _unknown_streak(account_id: str) -> int:
        key = _unknown_key(account_id)
        if key in unknown_ticks:
            return unknown_ticks[key]
        return 0

    def _set_unknown_streak(account_id: str, streak: int) -> None:
        key = _unknown_key(account_id)
        unknown_ticks[key] = streak
        if streak == 0:
            unknown_ticks[provider] = 0
            unknown_baselines[provider] = 0
            unknown_since.pop(key, None)
        else:
            if streak == 1:
                # Landing resets the counters. A later unknown episode must
                # not inherit an earlier source account's absence deadline.
                unknown_since[key] = decision_now
            else:
                unknown_since.setdefault(key, decision_now)
            unknown_ticks[provider] = max(
                int(unknown_ticks.get(provider, 0)),
                int(unknown_baselines.get(provider, 0)) + streak,
            )

    def _auth_dead(account: AccountEvaluation) -> bool:
        return account.auth_dead

    def _eligible_target(account: AccountEvaluation) -> bool:
        observed = snapshots_by_id.get(account.account_id)
        return (
            account.account_id != snapshot.active_account_id
            and not _auth_dead(account)
            and account.ineligible_reason is None
            and account.account_id not in exhausted
            and observed is not None
            and (
                provider != "codex"
                or has_fresh_usage_evidence(observed, effective_config, now)
            )
        )

    candidate_evaluations = [
        account for account in evaluations
        if account.account_id != snapshot.active_account_id
    ]
    all_candidates_auth_dead = bool(candidate_evaluations) and all(
        _auth_dead(account) for account in candidate_evaluations
    )
    known = [account for account in evaluations if account.known]
    healthy = sorted(
        (
            account for account in known
            if account.healthy
            and not _auth_dead(account)
            and account.account_id not in exhausted
        ),
        key=lambda account: _reset_score_key(account, snapshots_by_id, config, now),
    )
    alternatives = [
        account
        for account in healthy
        if _eligible_target(account)
    ]
    codex_target = (
        select_codex_target(
            snapshot,
            evaluations,
            replace(
                state,
                exhausted=exhausted,
                auth_dead_accounts=auth_dead_accounts,
            ),
            effective_config,
            now,
            actual_limit_fallback=codex_actual_limit_fallback(
                snapshot, effective_config, now,
            ),
        )
        if provider == "codex"
        else None
    )

    # Both variants deliberately admit only a fresh, score-healthy target.
    # Ineligibility is a routing correction, not permission to blind-launch a
    # red or unknown account just because the current pointer is unusable.
    immediate_healthy_target = (
        codex_target if provider == "codex"
        else (alternatives[0] if alternatives else None)
    )

    def _probe_label(error: str) -> str:
        lowered = error.lower()
        if _confirmed_auth_failure(error):
            if "401" in lowered:
                return "401"
            if "403" in lowered:
                return "403"
            if "relogin_required" in lowered:
                return "relogin_required"
            return "revoked"
        if "429" in lowered:
            return "429"
        if any(word in lowered for word in (
            "transport", "network", "timed out", "timeout", "urlopen", "dns",
            "connection", "socket", "expecting value", "json", "decode",
        )):
            return "transport"
        if error.startswith("usageStatus="):
            return error.split("=", 1)[1]
        return error

    def _unknown_stay_reason(
        error: str, streak: int, cached: Optional[AccountEvaluation]
    ) -> str:
        usage = []
        if cached is not None and cached.known:
            if cached.five_hour_percent is not None:
                usage.append("5h=%.0f%%" % cached.five_hour_percent)
            if cached.weekly_percent is not None:
                usage.append("weekly=%.0f%%" % cached.weekly_percent)
            if cached.scoped_percent is not None:
                usage.append("scoped=%.0f%%" % cached.scoped_percent)
        suffix = "cached usage %s" % ", ".join(usage) if usage else "no cached usage"
        return "stay: usage unknown (%s) tick %d/%d, %s" % (
            _probe_label(error), streak, config.unknown_ticks, suffix,
        )

    def _escape_target(
        allow_last_resort: bool = False,
    ) -> Optional[AccountEvaluation]:
        """Best account to flee to when the active MUST leave.

        Codex is fail-closed and accepts only a fresh healthy home. Other
        providers preserve the existing fallback priority: healthy, then
        red-but-serviceable, then session-blocked when every option is dead.
        """
        if provider == "codex":
            # A consumer-confirmed Codex limit may launch only on fresh,
            # below-threshold evidence. Unknown or red fallbacks are a blind
            # launch; the control command reports fleet exhaustion instead.
            return codex_target
        if alternatives:
            return alternatives[0]
        serviceable_red = sorted(
            (a for a in known
             if _eligible_target(a) and not a.fully_blocked),
            key=_raw_key,
        )
        if serviceable_red:
            return serviceable_red[0]
        other = sorted(
            (a for a in known if _eligible_target(a)),
            key=_raw_key,
        )
        if other:
            return other[0]
        if allow_last_resort and provider == "claude":
            last_resort = sorted(
                (
                    account for account in evaluations
                    if account.account_id != snapshot.active_account_id
                    and not account.known
                    and account.account_id not in provider_auth_dead
                    and account.account_id not in exhausted
                    and snapshots_by_id[account.account_id].credential_usable
                    and not snapshots_by_id[account.account_id].limit_observed
                ),
                key=lambda account: account.account_id,
            )
            if last_resort:
                return last_resort[0]
        return None

    def _finish(
        pending_decisions: Sequence[Decision],
        pending_last_switch: Mapping[str, float],
        pending_last_rotation: Mapping[str, float],
        pending_ladders: Mapping[str, bool],
        pending_unknown_ticks: Mapping[str, int],
        pending_last_harvest: Mapping[str, float],
        pending_harvested_resets: Mapping[str, Mapping[str, float]],
        pending_evaluations: Iterable[AccountEvaluation],
        pending_unknown_accounts: Mapping[str, str],
        pending_auth_dead_accounts: Mapping[str, Mapping[str, bool]],
        pending_auth_dead_at: Mapping[str, Mapping[str, float]],
    ) -> PolicyResult:
        """Throttle repeated attempts after an emergency switch did not land."""
        final_decisions = list(pending_decisions)
        final_last_switch = dict(pending_last_switch)
        final_last_rotation = dict(pending_last_rotation)
        final_unknown_ticks = dict(pending_unknown_ticks)
        final_unknown_baselines = dict(unknown_baselines)
        final_last_harvest = dict(pending_last_harvest)
        final_harvested_resets = {
            name: dict(resets) for name, resets in pending_harvested_resets.items()
        }
        if provider == "codex":
            for proposed in (
                decision
                for decision in final_decisions
                if isinstance(decision, SwitchDecision)
            ):
                authorized = select_codex_target(
                    snapshot,
                    tuple(pending_evaluations),
                    replace(
                        state,
                        exhausted=exhausted,
                        auth_dead_accounts=pending_auth_dead_accounts,
                    ),
                    effective_config,
                    now,
                    preferred=proposed.to_account_id,
                    actual_limit_fallback=codex_actual_limit_fallback(
                        snapshot, effective_config, now,
                    ),
                )
                if (
                    authorized is None
                    or authorized.account_id != proposed.to_account_id
                ):
                    final_decisions = [
                        NoneDecision(provider, "no-fresh-healthy-home")
                    ]
                    final_last_switch = dict(state.last_switch_at)
                    final_last_rotation = dict(state.last_ladder_rotation_at)
                    final_last_harvest = dict(state.last_harvest_at)
                    final_harvested_resets = {
                        name: dict(resets)
                        for name, resets in state.harvested_resets.items()
                    }
                    break
        switches = [
            decision for decision in final_decisions
            if isinstance(decision, SwitchDecision)
        ]
        if switches:
            switch = switches[0]
            prior = unlanded_attempts.get(provider)
            same_unlanded_source = bool(
                isinstance(prior, (list, tuple))
                and len(prior) == 3
                and prior[0] == switch.from_account_id
            )
            if same_unlanded_source:
                remaining = config.cooldown_seconds - (decision_now - float(prior[2]))
                if remaining > 0:
                    seconds = max(1, int(remaining + 0.999))
                    final_decisions = [
                        NoneDecision(
                            provider,
                            "retry after unlanded switch, next in %ds" % seconds,
                        )
                    ]
                    # This decision did not become an attempt, so undo every
                    # switch-related clock the selected branch stamped.
                    final_last_switch = dict(state.last_switch_at)
                    final_last_rotation = dict(state.last_ladder_rotation_at)
                    active_observation = snapshots_by_id.get(current_active)
                    if (
                        active is None
                        or not active.known
                        or (
                            active_observation is not None
                            and bool(active_observation.probe_error)
                        )
                    ):
                        # The auth-failover branch resets its streak when it
                        # emits. A throttled retry was not emitted, so retain
                        # the earned streak instead of making it start over.
                        final_unknown_ticks = dict(state.unknown_active_ticks)
                        final_unknown_baselines = dict(state.unknown_active_baselines)
                    final_last_harvest = dict(state.last_harvest_at)
                    final_harvested_resets = {
                        name: dict(resets)
                        for name, resets in state.harvested_resets.items()
                    }
                else:
                    retry = replace(
                        switch,
                        reason="retry after unlanded switch; " + switch.reason,
                        bypass_cooldown=False,
                    )
                    final_decisions[final_decisions.index(switch)] = retry
                    unlanded_attempts[provider] = (
                        retry.from_account_id,
                        retry.to_account_id,
                        decision_now,
                    )
            else:
                unlanded_attempts[provider] = (
                    switch.from_account_id,
                    switch.to_account_id,
                    decision_now,
                )

        # A switch decision is not evidence that the pointer moved. The runtime
        # clears this source-owned streak only after execute_switch proves the
        # landing. When no switch is emitted, the one shared observation
        # predicate may clear it here.
        if not switches:
            active_observation = snapshots_by_id.get(current_active)
            if active_observation is not None and valid_account_observation(
                active_observation, effective_config, now
            ):
                final_unknown_ticks[provider] = 0
                final_unknown_ticks[_unknown_key(current_active)] = 0
                final_unknown_baselines[provider] = 0
                unknown_since.pop(_unknown_key(current_active), None)

        return _result(
            final_decisions,
            final_last_switch,
            final_last_rotation,
            pending_ladders,
            final_unknown_ticks,
            final_unknown_baselines,
            final_last_harvest,
            final_harvested_resets,
            pending_evaluations,
            pending_unknown_accounts,
            pending_auth_dead_accounts,
            pending_auth_dead_at,
            unlanded_attempts,
            exhausted,
            walled,
            unknown_since,
        )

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

    # Confirmed credential invalidity is routing truth, not ambiguous usage.
    # Leave the active home in this same tick and bypass the normal unknown
    # streak/cooldown. Claude may use its credential-valid non-walled last
    # resort; Codex remains fresh-healthy-only through its target selector.
    active_auth_dead = bool(
        current_active and current_active in provider_auth_dead
    )
    if active_auth_dead:
        auth_target = _escape_target(allow_last_resort=True)
        if auth_target is None:
            decisions.append(NoneDecision(provider, "no-admissible-home"))
            return _finish(
                decisions, last_switch, last_rotation, ladders, unknown_ticks,
                last_harvest, harvested_resets, evaluations, unknown_accounts,
                auth_dead_accounts, auth_dead_at,
            )
        failure = "auth failure"
        active_observation = snapshots_by_id.get(current_active)
        if active_observation is not None:
            failure = active_observation.probe_error or active_observation.error or failure
        decisions.append(
            SwitchDecision(
                provider,
                "confirmed auth failure (%s); same-tick failover"
                % _probe_label(failure),
                current_active,
                auth_target.account_id,
                True,
            )
        )
        last_switch[provider] = decision_now
        return _finish(
            decisions, last_switch, last_rotation, ladders, unknown_ticks,
            last_harvest, harvested_resets, evaluations, unknown_accounts,
            auth_dead_accounts, auth_dead_at,
        )

    active_observation = snapshots_by_id.get(snapshot.active_account_id)
    tier_b_wall = bool(
        active_observation is not None
        and active_observation.limit_last_resort_confirmed
    )
    fresh_healthy = [
        account for account in alternatives
        if valid_account_observation(
            snapshots_by_id[account.account_id], effective_config, now
        )
    ]
    observed_target = None
    if snapshot.hard_limit_observed:
        observed_target = (
            _escape_target(allow_last_resort=True)
            if provider == "codex" or tier_b_wall else
            (fresh_healthy[0] if fresh_healthy else None)
        )
    if observed_target is not None:
        if active is None or not active.known:
            _set_unknown_streak(
                snapshot.active_account_id,
                _unknown_streak(snapshot.active_account_id) + 1,
            )
        reason = (
            "confirmed-wall target=last-resort"
            if not observed_target.known else
            "hard limit: observed usage-limit error"
        )
        decisions.append(
            SwitchDecision(
                provider,
                reason,
                snapshot.active_account_id,
                observed_target.account_id,
                True,
            )
        )
        last_switch[provider] = decision_now
        return _finish(
            decisions, last_switch, last_rotation, ladders, unknown_ticks, last_harvest,
            harvested_resets, evaluations, unknown_accounts, auth_dead_accounts, auth_dead_at
        )
    if snapshot.hard_limit_observed and provider == "codex":
        decisions.append(
            NoneDecision(provider, "fail-closed: no fresh healthy target")
        )
        return _finish(
            decisions, last_switch, last_rotation, ladders, unknown_ticks, last_harvest,
            harvested_resets, evaluations, unknown_accounts, auth_dead_accounts, auth_dead_at
        )

    if active is None:
        # A non-empty active ID absent from the collector is a broken pointer,
        # not unknown telemetry.  If a healthy account is available, repair it
        # in this tick.  An empty identity remains deliberately conservative:
        # there is no source pointer to replace.
        if current_active and immediate_healthy_target is not None:
            _set_unknown_streak(
                current_active,
                _unknown_streak(current_active) + 1,
            )
            decisions.append(
                SwitchDecision(
                    provider,
                    "invalid active account; switching to healthy account",
                    current_active,
                    immediate_healthy_target.account_id,
                    True,
                )
            )
            last_switch[provider] = decision_now
            return _finish(
                decisions, last_switch, last_rotation, ladders, unknown_ticks,
                last_harvest, harvested_resets, evaluations, unknown_accounts,
                auth_dead_accounts, auth_dead_at,
            )
        # An empty collector result has no identity to assign.  Keep the last
        # owner intact and extend its streak; an ownerless legacy counter stays
        # ownerless rather than becoming attributed to an empty account id.
        owner = unknown_accounts.get(provider)
        if owner:
            streak = _unknown_streak(owner) + 1
            _set_unknown_streak(owner, streak)
        else:
            streak = unknown_ticks.get(provider, 0)
        confirmed_auth_failure = bool(
            current_active and current_active in provider_auth_dead
        )
        auth_failure_ready = streak >= config.unknown_ticks and confirmed_auth_failure
        escape = _escape_target() if auth_failure_ready else None
        if escape is not None and not escape.fully_blocked:
            failure_at = provider_auth_dead_at.get(current_active, decision_now)
            reason = "confirmed auth failure after %d unknown ticks" % streak
            decisions.append(
                SwitchDecision(
                    provider,
                    reason,
                    current_active,
                    escape.account_id,
                    True,
                )
            )
            decisions.append(
                NotifyDecision(
                    provider=provider,
                    reason=reason,
                    key="unknown-failover:%s" % current_active,
                    message=(
                        "Active %s account %s is absent after a confirmed auth "
                        "failure at %.0f and %d unknown ticks; failing over to %s."
                        % (provider, current_active, failure_at, streak, escape.account_id)
                    ),
                )
            )
            last_switch[provider] = decision_now
            return _finish(
                decisions, last_switch, last_rotation, ladders, unknown_ticks,
                last_harvest, harvested_resets, evaluations, unknown_accounts,
                auth_dead_accounts, auth_dead_at,
            )
        reason = "stay: active account absent tick %d/%d, no confirmed auth failure" % (
            streak, config.unknown_ticks,
        )
        if not known:
            reason += "; no usable switch target"
        decisions.append(NoneDecision(provider, reason))
        return _finish(
            decisions, last_switch, last_rotation, ladders, unknown_ticks, last_harvest,
            harvested_resets, evaluations, unknown_accounts, auth_dead_accounts, auth_dead_at
        )

    active_snapshot = snapshots_by_id[active.account_id]
    if active.ineligible_reason is not None:
        if immediate_healthy_target is None:
            decisions.append(NoneDecision(provider, "no-admissible-home"))
        else:
            decisions.append(
                SwitchDecision(
                    provider,
                    "active account excluded (%s); switching to healthy account"
                    % active.ineligible_reason,
                    active.account_id,
                    immediate_healthy_target.account_id,
                    True,
                )
            )
            last_switch[provider] = decision_now
        return _finish(
            decisions, last_switch, last_rotation, ladders, unknown_ticks,
            last_harvest, harvested_resets, evaluations, unknown_accounts,
            auth_dead_accounts, auth_dead_at,
        )
    current_probe_error = active_snapshot.probe_error
    unknown_stay_reason: Optional[str] = None

    def _cached_threshold_breach() -> bool:
        """Whether the latest cached usage is still pressure evidence.

        A 429 is a failed *new* read, not a retraction of an earlier complete
        usage observation.  Errors without windows remain unknown; only a
        cache shaped like a real observation may trigger this escape hatch.
        """
        if (
            active_snapshot.observed_at is None
            or not active_snapshot.reset_evidence_complete
        ):
            return False
        return any(
            window.used_percent >= (
                effective_config.five_hour_threshold
                if window.kind == WindowKind.FIVE_HOUR
                else effective_config.weekly_threshold
            )
            for window in active_snapshot.windows
            if window.resets_at is None or window.resets_at > now
        )

    def _unknown_decay_ready(streak: int) -> bool:
        if streak < effective_config.unknown_ticks:
            return False
        observed_at = active_snapshot.observed_at
        unknown_for = max(
            0.0,
            decision_now - unknown_since.get(_unknown_key(active.account_id), decision_now),
            decision_now - float(observed_at)
            if isinstance(observed_at, (int, float)) else 0.0,
        )
        return _cached_threshold_breach() or unknown_for >= (
            effective_config.stale_max_seconds * effective_config.unknown_ticks
        )

    if (
        active.known
        and not current_probe_error
        and active.account_id not in provider_auth_dead
    ):
        # A known cached value older than a confirmed auth failure remains
        # useful usage data, but is not recovery evidence. Preserve its streak
        # until a newer positive observation clears the latch above.
        # A cached-known value is not necessarily a current observation.  The
        # shared predicate in _finish decides whether it may clear evidence.
        pass
    else:
        streak = _unknown_streak(active.account_id) + 1
        _set_unknown_streak(active.account_id, streak)
        probe_error = current_probe_error or active.unknown_reason or "active usage unknown"
        auth_failure_ready = (
            streak >= config.unknown_ticks
            and active.account_id in provider_auth_dead
        )
        escape = _escape_target() if auth_failure_ready else None
        if escape is not None and escape.fully_blocked:
            escape = None
        if escape is not None:
            decisions.append(
                SwitchDecision(
                    provider,
                    "confirmed auth failure (%s) after %d unknown ticks"
                    % (_probe_label(current_probe_error or "auth failure"), streak),
                    active.account_id,
                    escape.account_id,
                    True,
                )
            )
            decisions.append(
                NotifyDecision(
                    provider=provider,
                    reason="confirmed auth failure (%s) after %d unknown ticks"
                    % (_probe_label(current_probe_error or "auth failure"), streak),
                    key="unknown-failover:%s" % active.account_id,
                    message="Active %s account %s has a confirmed auth failure (%s) "
                    "after %d unknown ticks; failing over to %s."
                    % (
                        provider, active.account_id,
                        _probe_label(current_probe_error or "auth failure"),
                        streak, escape.account_id,
                    ),
                )
            )
            last_switch[provider] = decision_now
            # Keep this active identity's evidence until the switch actually
            # lands.  The runtime restores timing after a failed executor
            # attempt, and the next eligible tick must be able to retry.
            return _finish(
                decisions, last_switch, last_rotation, ladders, unknown_ticks, last_harvest,
                harvested_resets, evaluations, unknown_accounts, auth_dead_accounts, auth_dead_at
            )
        if auth_failure_ready and all_candidates_auth_dead:
            decisions.append(
                NoneDecision(provider, "no eligible target (all candidates auth-dead)")
            )
            return _finish(
                decisions, last_switch, last_rotation, ladders, unknown_ticks, last_harvest,
                harvested_resets, evaluations, unknown_accounts, auth_dead_accounts, auth_dead_at
            )
        if _unknown_decay_ready(streak):
            target = _escape_target()
            if target is not None and target.fully_blocked:
                target = None
            if target is not None:
                decisions.append(
                    SwitchDecision(
                        provider,
                        "unknown telemetry decay after %d ticks; normal target %s"
                        % (streak, target.account_id),
                        active.account_id,
                        target.account_id,
                        True,
                    )
                )
                last_switch[provider] = decision_now
                return _finish(
                    decisions, last_switch, last_rotation, ladders, unknown_ticks,
                    last_harvest, harvested_resets, evaluations, unknown_accounts,
                    auth_dead_accounts, auth_dead_at,
                )
            # The transition has been evaluated.  Cap its counter so status
            # never reports an unbounded N/3 while no safe target exists.
            _set_unknown_streak(active.account_id, effective_config.unknown_ticks)
            unknown_ticks[provider] = min(
                int(unknown_ticks.get(provider, effective_config.unknown_ticks)),
                int(unknown_baselines.get(provider, 0))
                + effective_config.unknown_ticks,
            )
            decisions.append(
                NoneDecision(provider, "unknown telemetry decay: no eligible target")
            )
            return _finish(
                decisions, last_switch, last_rotation, ladders, unknown_ticks,
                last_harvest, harvested_resets, evaluations, unknown_accounts,
                auth_dead_accounts, auth_dead_at,
            )
        # The elapsed-time branch may deliberately wait longer than the tick
        # count. Keep that status bounded at N/N while waiting; another failed
        # poll is not new capacity evidence and must not produce N/3 forever.
        if streak > effective_config.unknown_ticks:
            _set_unknown_streak(active.account_id, effective_config.unknown_ticks)
            unknown_ticks[provider] = min(
                int(unknown_ticks.get(provider, effective_config.unknown_ticks)),
                int(unknown_baselines.get(provider, 0))
                + effective_config.unknown_ticks,
            )
            streak = effective_config.unknown_ticks
        unknown_stay_reason = _unknown_stay_reason(probe_error, streak, active)
        # Existing known-limit and threshold escapes remain immediate. Decay
        # adds a deadline for unreadable usage; it does not delay known walls.
        if not active.known:
            decisions.append(NoneDecision(provider, unknown_stay_reason))
            return _finish(
                decisions, last_switch, last_rotation, ladders, unknown_ticks, last_harvest,
                harvested_resets, evaluations, unknown_accounts, auth_dead_accounts, auth_dead_at
            )

    # A window at 100% blocks the active account now — leave immediately to the
    # best usable account (serviceable red counts), never wait out the ladder
    # interval, and never move to a session-blocked target unless all are dead.
    # `hard_limit` is any(window >= 100) INCLUDING scoped per-model windows, so
    # an account with Fable at exactly 100 was force-evicted here — cooldown
    # bypassed — while the pressure path was simultaneously switching back TO it
    # (a scoped window gates a model, not an account). The two paths disagreed
    # and produced one credential swap per poll, forever. Forced eviction must
    # use the UNIVERSAL predicate: an account that serves NOTHING. A scope-only
    # 100 is handled by the per-model pressure path, with its tier rules.
    confirmed_fresh_wall = bool(
        valid_account_observation(active_snapshot, effective_config, now)
        and any(
            window.used_percent >= 100.0
            and not window.name.startswith("scoped:")
            for window in active_snapshot.windows
        )
    )
    active_latch = exhausted.get(active.account_id)
    tier_a_latched_wall = bool(
        provider == "claude"
        and isinstance(active_latch, Mapping)
        and active_latch.get("reason") == "provider-wall"
        and not active_latch.get("lastResortConfirmed")
    )
    tier_b_latched_wall = bool(
        provider == "claude"
        and isinstance(active_latch, Mapping)
        and active_latch.get("reason") == "provider-wall"
        and active_latch.get("lastResortConfirmed")
    )
    forced_target = None
    if active.fully_blocked:
        if tier_a_latched_wall:
            forced_target = fresh_healthy[0] if fresh_healthy else None
        else:
            forced_target = _escape_target(
                allow_last_resort=(confirmed_fresh_wall or tier_b_latched_wall)
            )
    # Only take the immediate escape to a target that is a REAL improvement.
    # Fleeing one 100%-blocked account for another equally-maxed one just
    # ping-pongs every tick — defer that to the paced all-red ladder instead.
    if (
        forced_target is not None
        and not (forced_target.fully_blocked and not active.fully_blocked)
        and not (forced_target.hard_limit and active.hard_limit)
    ):
        decisions.append(
            SwitchDecision(
                provider,
                (
                    "confirmed-wall target=last-resort"
                    if not forced_target.known else
                    "hard limit: window reached 100%"
                ),
                active.account_id,
                forced_target.account_id,
                True,
            )
        )
        decisions.append(
            NotifyDecision(
                provider=provider,
                reason="hard limit reached",
                key="switch:%s:%s" % (active.account_id, forced_target.account_id),
                message="%s hit a hard limit on %s; switched to %s."
                % (provider, active.account_id, forced_target.account_id),
                bypass_dedupe=True,
            )
        )
        last_switch[provider] = decision_now
        return _finish(
            decisions, last_switch, last_rotation, ladders, unknown_ticks, last_harvest,
            harvested_resets, evaluations, unknown_accounts, auth_dead_accounts, auth_dead_at
        )

    all_claude_accounts_walled = (
        bool(snapshot.accounts)
        and provider == "claude"
        and all(
            isinstance(exhausted.get(account.account_id), Mapping)
            and exhausted[account.account_id].get("reason") == "provider-wall"
            for account in snapshot.accounts
        )
    )
    if all_claude_accounts_walled:
        decisions.append(
            NoneDecision(
                provider,
                "all configured Claude homes are walled; no rotation",
            )
        )
        return _finish(
            decisions,
            last_switch,
            last_rotation,
            ladders,
            unknown_ticks,
            last_harvest,
            harvested_resets,
            evaluations,
            unknown_accounts,
            auth_dead_accounts,
            auth_dead_at,
        )

    if tier_a_latched_wall:
        decisions.append(
            NoneDecision(provider, "Tier-A provider wall: no fresh healthy target")
        )
        return _finish(
            decisions, last_switch, last_rotation, ladders, unknown_ticks,
            last_harvest, harvested_resets, evaluations, unknown_accounts,
            auth_dead_accounts, auth_dead_at,
        )

    # A cached-healthy credential with a confirmed auth latch is not a usable
    # escape.  Keep the explicit diagnosis instead of entering a ladder that
    # has no eligible rung.
    if all_candidates_auth_dead:
        decisions.append(NoneDecision(provider, "no eligible target (all candidates auth-dead)"))
        return _finish(
            decisions, last_switch, last_rotation, ladders, unknown_ticks, last_harvest,
            harvested_resets, evaluations, unknown_accounts, auth_dead_accounts, auth_dead_at
        )

    # --- threshold pressure ---------------------------------------------------
    # A UNIVERSAL window (5h session or account-wide weekly) at/over threshold
    # means this account is about to serve nothing. Leaving is not a preference
    # to be weighed against hysteresis or a cooldown — it is the whole point.
    #
    # Cooldown is deliberately BYPASSED here, matching hard_limit. The cooldown
    # exists to stop flapping; flapping is prevented instead by requiring the
    # target to have real headroom (pressure_margin), so it can never ping-pong
    # between two similarly-loaded accounts. Waiting out a 300s cooldown at 95%
    # is exactly how a session reaches 100%.
    #
    # Candidates come from `known`, NOT `alternatives`: `alternatives` keeps only
    # score-healthy accounts, and a spent per-model window (scoped:Fable) alone
    # is enough to push an otherwise-wide-open account out of that set.
    pressure: Optional[Tuple[str, float, float]] = None
    if config.session_pressure_switch:
        if (
            active.five_hour_percent is not None
            and active.five_hour_percent >= config.five_hour_threshold
        ):
            pressure = ("session", active.five_hour_percent, config.five_hour_threshold)
        elif (
            active.weekly_percent is not None
            and active.weekly_percent >= config.weekly_threshold
        ):
            pressure = ("weekly", active.weekly_percent, config.weekly_threshold)
        elif (
            active.scoped_percent is not None
            and active.scoped_percent >= config.weekly_threshold
        ):
            # A per-model window gates a MODEL, not the account, so it is the
            # weakest trigger — but the owner still wants to move off it when a
            # better account exists (tier 1 below).
            pressure = ("per-model", active.scoped_percent, config.weekly_threshold)

    if pressure is not None:
        kind, level, limit = pressure

        # Does the PROVIDER report this dimension at all? A missing window is
        # only benign when no account reports it (Codex has no 5h concept). If
        # peers report it, a single account missing it is a DATA HOLE, and
        # treating a hole as headroom is how unknown becomes "spare capacity" —
        # the mistake `_raw_key` already refuses to make.
        fleet_reports_five = any(a.five_hour_percent is not None for a in known)
        fleet_reports_weekly = any(a.weekly_percent is not None for a in known)

        def _under(value: Optional[float], threshold: float, reported: bool = False) -> bool:
            """Strictly below threshold.

            STRICT (<) is deliberate: at equality the account is itself at the
            pressure point, so treating it as headroom let two accounts both at
            95% swap A->B->A every poll, bypassing cooldown (Sol review #8).

            None means the provider does not REPORT that window (Codex has no 5h
            concept), which must not disqualify a candidate — requiring a
            non-None 5h made weekly pressure unreachable for Codex entirely
            (Sol review #9). But when peers DO report it, a missing value is a
            data hole, not headroom — `reported` distinguishes the two.
            """
            if value is None:
                return not reported
            return value < threshold

        def _universally_healthy(account: AccountEvaluation) -> bool:
            # Each dimension is compared against ITS OWN threshold; comparing 5h
            # against the weekly threshold mis-ranks candidates whenever the two
            # differ (Sol review #10).
            return _under(
                account.five_hour_percent, config.five_hour_threshold, fleet_reports_five
            ) and _under(
                account.weekly_percent, config.weekly_threshold, fleet_reports_weekly
            )

        def _dimension(account: AccountEvaluation) -> Optional[float]:
            if kind == "session":
                return account.five_hour_percent
            if kind == "weekly":
                return account.weekly_percent
            return account.scoped_percent

        def _eligible(account: AccountEvaluation) -> bool:
            if not _eligible_target(account):
                return False
            if account.fully_blocked:
                return False
            # A candidate must be healthy on BOTH universal dimensions. Checking
            # only the pressured one let {5h:95,weekly:0} switch to
            # {5h:0,weekly:99} — a worse account, which pressured straight back
            # next poll (a two-account flap).
            if not _universally_healthy(account):
                return False

            value = _dimension(account)

            if kind == "per-model":
                # The WEAKEST trigger must not cause the LARGEST downgrade.
                # Moving for a per-model cap costs the whole account, so refuse a
                # target worse on either universal dimension: trading a
                # session-fresh, weekly-fresh account for one at 94/94 buys the
                # model back and loses everything else within minutes.
                #
                # This guard runs BEFORE the `value is None` shortcut. Returning
                # early on a missing scoped window skipped it entirely, which
                # reopened the exact downgrade it was written to prevent.
                def _not_worse(target: Optional[float], current: Optional[float]) -> bool:
                    if target is None or current is None:
                        return True
                    return target <= current

                if not (
                    _not_worse(account.five_hour_percent, active.five_hour_percent)
                    and _not_worse(account.weekly_percent, active.weekly_percent)
                ):
                    return False
                if value is None:
                    return True  # no cap on this model at all — ideal target
                return value < level

            if value is None:
                # A universal dimension the provider does not report for this
                # candidate is a data hole, not headroom.
                return False
            if kind == "session":
                # A session can RESET and drop to 0 at any moment, so two similar
                # sessions really could ping-pong. Prefer a genuinely fresh
                # session (margin)...
                if value <= level - config.session_pressure_margin:
                    return True
                # ...but never let the margin trap us ON a spent session: an
                # active at 95% with a peer at 76% used to stay put, because 76
                # missed the 20-point bar and the ordinary hysteresis path then
                # refused a 0.011 improvement. A materially better session still
                # qualifies; the smaller bar cannot flap, since anything within
                # 5 points is refused.
                return value <= level - 5.0
            # Weekly windows only move upward between resets, so they cannot
            # oscillate: leaving A at 95% for B at 91% means B climbs to 95% and
            # we move on, never back to A. Requiring the 20-point session margin
            # here blocked legitimate escapes, since weekly usage clusters in the
            # 60-90 band. Strictly better, and strictly under its own threshold
            # (checked in _universally_healthy), is the right bar.
            return value < level

        eligible = [account for account in known if _eligible(account)]

        if config.fable_exchange_threshold is not None:
            fable_eligible = [
                account for account in eligible
                if account.scoped_percent is None
                or account.scoped_percent < config.fable_exchange_threshold
            ]
            if not fable_eligible:
                decisions.append(NoneDecision(
                    provider,
                    "threshold pressure: no Fable-headroom target; staying on current account",
                ))
                return _finish(
                    decisions, last_switch, last_rotation, ladders, unknown_ticks,
                    last_harvest, harvested_resets, evaluations, unknown_accounts,
                    auth_dead_accounts, auth_dead_at,
                )
            # A lane handoff must buy the largest Fable runway first. Reset-aware
            # scoring remains the deterministic tie-breaker between equally
            # capable Fable targets.
            ordered = sorted(
                fable_eligible,
                key=lambda account: (
                    -fable_headroom_percent(account),
                    _reset_score_key(account, snapshots_by_id, config, now),
                ),
            )
        else:
            # OWNER RULE: prefer an account with headroom on ALL THREE dimensions
            # (session, weekly, per-model). Only when none exists do we accept one
            # that is merely universally healthy — a spent per-model window is a
            # real cost, but never a reason to stay on a dying account.
            tier_one = [
                a for a in eligible
                if a.scoped_percent is None or _under(a.scoped_percent, config.weekly_threshold)
            ]
            tier_two = [a for a in eligible if a not in tier_one]
            # Within a tier the existing reset-aware ranking decides (soonest weekly
            # reset first = use-it-or-lose-it; never land on a mostly-spent 5h).
            ordered = sorted(tier_one, key=lambda a: _reset_score_key(a, snapshots_by_id, config, now)) \
                + sorted(tier_two, key=lambda a: _reset_score_key(a, snapshots_by_id, config, now))

        # A per-model window is the WEAKEST trigger: it gates a model, not the
        # account. Moving for it is only worth anything if a target actually has
        # that model's quota — otherwise we would trade a serviceable account
        # for an equally model-dead one and gain nothing but churn (this
        # regressed the all-red ladder, which must keep choosing the account
        # with the most SESSION headroom). Universal pressure always proceeds:
        # there, leaving is mandatory whatever the alternatives look like.
        if kind == "per-model" and not (
            fable_eligible if config.fable_exchange_threshold is not None else tier_one
        ):
            ordered = []

        if ordered:
            target = ordered[0]
            tier = (
                "fable-headroom" if config.fable_exchange_threshold is not None
                else "tier1(all-dimensions-healthy)" if target in tier_one
                else "tier2(per-model spent)"
            )
            decisions.append(
                SwitchDecision(
                    provider,
                    "threshold pressure: active %s %.0f%% >= %.0f%%; target %s [%s]"
                    % (kind, level, limit, target.account_id, tier),
                    active.account_id,
                    target.account_id,
                    bypass_cooldown=True,
                )
            )
            decisions.append(
                NotifyDecision(
                    provider=provider,
                    reason="threshold pressure switch",
                    key="pressure:%s:%s" % (active.account_id, target.account_id),
                    message="%s switched %s → %s (%s %.0f%% spent)."
                    % (provider, active.account_id, target.account_id, kind, level),
                    bypass_dedupe=True,
                )
            )
            last_switch[provider] = decision_now
            return _finish(
                decisions, last_switch, last_rotation, ladders, unknown_ticks, last_harvest,
                harvested_resets, evaluations, unknown_accounts, auth_dead_accounts, auth_dead_at
            )
        # Nothing eligible: fall through to the normal red/ladder handling rather
        # than returning, so an all-red fleet still rotates.

    if active.red and alternatives:
        # Prefer the reset-aware first choice (alternatives[0]); but if it only
        # marginally beats the active (below hysteresis) while a different
        # alternative offers a large improvement, take that one instead — so a
        # dramatically better target is never skipped for a marginal sort winner.
        reset_first = alternatives[0]
        best_headroom = min(alternatives, key=lambda a: (a.score, a.account_id))
        cooldown_ready = decision_now - last_switch.get(provider, float("-inf")) >= config.cooldown_seconds
        if active.score - reset_first.score >= config.hysteresis:  # type: ignore[operator]
            target = reset_first
        else:
            target = best_headroom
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
            last_switch[provider] = decision_now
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
        return _finish(
            decisions, last_switch, last_rotation, ladders, unknown_ticks, last_harvest,
            harvested_resets, evaluations, unknown_accounts, auth_dead_accounts, auth_dead_at
        )

    # All-red means there are known accounts, but none has score < 1. UNKNOWN
    # accounts do not count as headroom and are never selected.
    all_red = active.red and bool(known) and not healthy
    if all_red:
        if all_candidates_auth_dead:
            decisions.append(
                NoneDecision(provider, "no eligible target (all candidates auth-dead)")
            )
            return _finish(
                decisions, last_switch, last_rotation, ladders, unknown_ticks,
                last_harvest, harvested_resets, evaluations, unknown_accounts,
                auth_dead_accounts, auth_dead_at,
            )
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

        if provider == "codex" and codex_target is None:
            decisions.append(NoneDecision(provider, "no-fresh-healthy-home"))
            return _finish(
                decisions, last_switch, last_rotation, ladders, unknown_ticks,
                last_harvest, harvested_resets, evaluations, unknown_accounts,
                auth_dead_accounts, auth_dead_at,
            )

        other_known = sorted(
            (account for account in known if _eligible_target(account)),
            key=_raw_key,
        )
        def _pressure_evicts(account: AccountEvaluation) -> bool:
            """Would universal threshold pressure move us straight back off?

            The ladder and the pressure block ranked accounts differently, so
            the ladder handed pressure a target pressure refuses to sit on:
            measured 2026-07-28, `2 -> 3` (ladder, slot 3 has the freshest
            session) followed one tick later by `3 -> 1` (pressure, slot 3's
            weekly is at 95%), forever. A ladder target must be one the rest of
            the policy will tolerate.
            """
            if not config.session_pressure_switch:
                # Pressure is switched off, so there is no eviction to pre-empt.
                # Filtering anyway would refuse a decisively better target on
                # the strength of a subsystem the operator disabled.
                return False
            for value, limit in (
                (account.five_hour_percent, config.five_hour_threshold),
                (account.weekly_percent, config.weekly_threshold),
            ):
                if value is not None and value >= limit:
                    return True
            return False

        # A still-serviceable active is never traded for a session-dead account:
        # only offer non-blocked others (unless the active itself is blocked, in
        # which case rotating among blocked accounts is the least-bad option).
        usable_others = [
            account for account in other_known
            if not account.fully_blocked or active.fully_blocked
        ]
        # Prefer targets pressure will not immediately evict; fall back to the
        # full set only when every alternative is pressured (then there is no
        # bounce to avoid — pressure will find no eligible target either).
        usable_others = [
            account for account in usable_others if not _pressure_evicts(account)
        ] or usable_others
        rotation_due = (
            active.max_raw_percent is not None
            and active.max_raw_percent >= config.ladder_percent
        ) or snapshot.hard_limit_observed or active.hard_limit
        # An active that can serve NOTHING is an evacuation, not a rotation, and
        # the interval must not pin us there. Raising the interval from 60s to
        # 900s turned a one-minute stall into a fifteen-minute one for
        # {five=10, weekly=100} beside a peer that can still serve non-Fable
        # work — pressure rejects that peer at the 95% threshold, so the ladder
        # is the only exit. Bypass only when a peer can actually serve, so an
        # all-blocked fleet still cannot storm.
        must_evacuate = active.fully_blocked and any(
            not account.fully_blocked for account in usable_others
        )
        interval_ready = must_evacuate or (
            decision_now - last_rotation.get(provider, float("-inf"))
            >= config.ladder_rotation_seconds
        )

        # Only rotate to a target that is better than the active by a MARGIN
        # (`_ladder_key`, not `_raw_key`) — never ping-pong between two
        # near-equally-maxed accounts. Comparing raw percentages here let the
        # active's own ride (~1%/min of 5h) create the improvement that
        # justified leaving it, a self-fuelling rotation with no fixed point.
        # An observed usage-limit still forces us off regardless of margin.
        better_others = [
            account for account in usable_others
            if snapshot.hard_limit_observed or _ladder_key(account) < _ladder_key(active)
        ]
        if rotation_due and interval_ready and better_others:
            target = better_others[0]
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
            last_switch[provider] = decision_now
            last_rotation[provider] = decision_now
        elif not rotation_due and other_known and interval_ready:
            # Enter (or keep) the ladder on the most serviceable account (lowest
            # _raw_key ranks non-session-blocked first). min over ALL known
            # includes the active, so a serviceable active stays put instead of
            # being traded for a session-dead one. Candidates pressure would
            # immediately evict are excluded for the same reason as above.
            entry_pool = [
                account for account in known
                if account.account_id == active.account_id
                or (_eligible_target(account) and not _pressure_evicts(account))
            ] or list(known)
            best = min(entry_pool, key=_raw_key)
            # Moving disrupts process/account continuity, so it needs a real margin —
            # `_raw_key` alone let one point of self-inflicted session usage
            # justify entering the ladder somewhere else every single poll.
            if (
                best.account_id != active.account_id
                and _ladder_key(best) < _ladder_key(active)
                and (not best.fully_blocked or active.fully_blocked)
            ):
                decisions.append(
                    SwitchDecision(
                        provider,
                        "all-red ladder riding lowest max-raw account",
                        active.account_id,
                        best.account_id,
                        True,
                    )
                )
                last_switch[provider] = decision_now
                # ONE invariant for the whole ladder: it moves at most once per
                # `ladder_rotation_seconds`, whichever branch fires. Only the
                # rotation branch stamped this, so an entry move could land one
                # tick after a rotation and immediately re-pick — two pointer
                # rotations 60s apart.
                last_rotation[provider] = decision_now

        if not decisions:
            decisions.append(NoneDecision(provider, "all-red ladder: staying on current account"))
        return _finish(
            decisions, last_switch, last_rotation, ladders, unknown_ticks, last_harvest,
                harvested_resets, evaluations, unknown_accounts, auth_dead_accounts, auth_dead_at
        )

    if unknown_stay_reason is not None:
        decisions.append(NoneDecision(provider, unknown_stay_reason))
    elif active.healthy and not started_in_ladder and config.harvest_enabled:
        cooldown_ready = (
            decision_now - last_harvest.get(provider, float("-inf"))
            >= config.harvest_cooldown_seconds
        )
        provider_harvests = harvested_resets.setdefault(provider, {})
        harvestable = []
        for candidate in healthy:
            window = _harvest_window(
                candidate, snapshots_by_id[candidate.account_id], config, now
            )
            if (
                _eligible_target(candidate)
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
                last_harvest[provider] = decision_now
                provider_harvests[target.account_id] = target_window.resets_at
        else:
            decisions.append(NoneDecision(provider, "active account is below all thresholds"))
    elif all_candidates_auth_dead and (
        snapshot.hard_limit_observed or active.red or active.fully_blocked
    ):
        decisions.append(NoneDecision(provider, "no eligible target (all candidates auth-dead)"))
    elif active.healthy:
        decisions.append(NoneDecision(provider, "active account is below all thresholds"))
    else:
        decisions.append(NoneDecision(provider, "no known-good switch target"))
    return _finish(
        decisions, last_switch, last_rotation, ladders, unknown_ticks, last_harvest,
        harvested_resets, evaluations, unknown_accounts, auth_dead_accounts, auth_dead_at
    )


def _score_key(account: AccountEvaluation) -> Tuple[float, str]:
    assert account.score is not None
    return (account.score, account.account_id)


def _raw_key(
    account: AccountEvaluation,
) -> Tuple[int, float, float, int, float, str]:
    """Ladder ranking — which red account to ride / rotate to.

    A 5h-session-blocked account can't serve ANY request, so it sorts strictly
    last (tier 1). Among accounts that can still serve, prefer the one with the
    most immediate session headroom (lowest 5h), then the lowest overall usage,
    then the most Fable headroom, then a stable id. This stops the ladder from
    parking on a session-dead account while a usable one is available.
    """
    assert account.max_raw_percent is not None
    # Unknown 5h state must not be treated as spare capacity — rank it after
    # every account with measured session headroom (but not as "blocked").
    five_hour = (
        account.five_hour_percent if account.five_hour_percent is not None else float("inf")
    )
    # Rank on UNIVERSAL usage. `hard_limit`/`max_raw_percent` fold in scoped
    # per-model windows, which ranked an account that is fresh on every
    # universal dimension but has one spent model (5h 0 / weekly 10 / Fable 100)
    # BEHIND one that is nearly dead for everything (99 / 99). The first can
    # serve every non-Fable request; the second can barely serve anything. A
    # spent model is still a cost, so it breaks ties — it just no longer
    # outweighs the account's real capacity.
    universal = [
        value
        for value in (account.five_hour_percent, account.weekly_percent)
        if value is not None
    ]
    max_universal = max(universal) if universal else (account.max_raw_percent or 0.0)
    scoped_spent = (
        1 if (account.scoped_percent is not None and account.scoped_percent >= 100.0) else 0
    )
    return (
        1 if account.fully_blocked else 0,     # a universal window at 100%: serves nothing → last
        five_hour,
        max_universal,
        scoped_spent,                          # tie-break only: a dead model is a cost, not a veto
        # Among equally serviceable reds, Fable headroom beats the arbitrary
        # account id. Capacity terms stay above it, so it never admits a home.
        _fable_key(account),
        account.account_id,
    )


LADDER_BIN_PERCENT = 5.0

def _ladder_key(account: AccountEvaluation) -> Tuple[int, float, float, int]:
    """`_raw_key` quantised, for deciding whether to ROTATE off the active.

    Ordering candidates by raw percent is fine; deciding to *move* on it is not.
    Riding an account raises its own 5h usage by ~1%/minute, which instantly
    ranks it below every idle peer — so "strictly better target exists" is true
    again on the very next poll, forever. Measured 2026-07-28: a closed cycle
    1 → 4 → 6 → 1 rotating every 62s, each hop changing the active pointer.

    Binning to `LADDER_BIN_PERCENT` means the act of riding cannot manufacture
    the improvement that justifies leaving: a peer must be a genuine bin better.
    Fable is deliberately absent here. It breaks ties when choosing a target,
    but must not manufacture a reason to leave an otherwise serviceable active
    account.
    The account id is deliberately NOT part of this key — as a tie-break it made
    every equal-usage peer "better" than an account with a higher id, which is
    the same self-fuelling rotation wearing a different hat.
    """
    raw = _raw_key(account)
    blocked, five_hour, max_universal, scoped_spent = raw[0], raw[1], raw[2], raw[3]

    def _bin(value: float) -> float:
        if value == float("inf"):
            return value
        return float(int(value // LADDER_BIN_PERCENT))

    return (blocked, _bin(five_hour), _bin(max_universal), scoped_spent)


def _result(
    decisions: Sequence[Decision],
    last_switch: Mapping[str, float],
    last_rotation: Mapping[str, float],
    ladders: Mapping[str, bool],
    unknown_ticks: Mapping[str, int],
    unknown_baselines: Mapping[str, int],
    last_harvest: Mapping[str, float],
    harvested_resets: Mapping[str, Mapping[str, float]],
    evaluations: Iterable[AccountEvaluation],
    unknown_accounts: Mapping[str, str],
    auth_dead_accounts: Mapping[str, Mapping[str, bool]],
    auth_dead_at: Mapping[str, Mapping[str, float]],
    unlanded_attempts: Mapping[str, Tuple[str, str, float]],
    exhausted: Mapping[str, Mapping[str, object]],
    walled: Mapping[str, Mapping[str, object]],
    unknown_since: Mapping[str, float],
) -> PolicyResult:
    return PolicyResult(
        tuple(decisions),
        PolicyState(
            last_switch_at=dict(last_switch),
            last_ladder_rotation_at=dict(last_rotation),
            ladder_active=dict(ladders),
            unknown_active_ticks=dict(unknown_ticks),
            unknown_active_baselines=dict(unknown_baselines),
            unknown_active_accounts=dict(unknown_accounts),
            unknown_active_since=dict(unknown_since),
            last_harvest_at=dict(last_harvest),
            harvested_resets={provider: dict(resets) for provider, resets in harvested_resets.items()},
            auth_dead_accounts={provider: dict(accounts) for provider, accounts in auth_dead_accounts.items()},
            auth_dead_at={provider: dict(accounts) for provider, accounts in auth_dead_at.items()},
            exhausted={
                account_id: dict(latch) for account_id, latch in exhausted.items()
            },
            walled={home: dict(latch) for home, latch in walled.items()},
            unlanded_switch_attempts=dict(unlanded_attempts),
        ),
        tuple(evaluations),
    )
