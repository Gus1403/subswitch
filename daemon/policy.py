"""Pure subscription failover policy for subswitchd.

The module deliberately performs no I/O and reads no ambient time.  Callers
provide an observation, prior state, configuration, and ``now``; ``evaluate``
returns typed decisions plus a new state without mutating any input.

Window names are data, not policy.  A collector classifies each reported
window as either FIVE_HOUR or WEEKLY, so scoped model windows (for example,
"Fable") automatically receive the weekly threshold.
"""

import hashlib
import uuid
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any, Iterable, List, Mapping, Optional, Sequence, Tuple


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

    five_hour_threshold: float = 95.0
    weekly_threshold: float = 95.0
    ladder_percent: float = 99.0
    cooldown_seconds: float = 300.0
    hysteresis: float = 0.05
    unknown_ticks: int = 3
    stale_max_seconds: float = 900.0
    ladder_rotation_seconds: float = 900.0
    rideable_five_hour_pct: float = 75.0
    # Claude always reports a 5h session window; a missing one there is a data
    # hole to distrust. Codex reports only a weekly window, so it opts out.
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
    # Anti-blindness: how many consecutive UNKNOWN ticks on the ACTIVE account
    # before fleeing. 1 = leave on the first blind tick (fail-safe). The generic
    # `unknown_ticks` (3) still governs other unknown paths.
    blind_active_switch: bool = True
    blind_active_ticks: int = 1
    # LAST-RESORT accounts, by account id. An account listed here is the owner's
    # own — signed into a phone or a desktop app — so the fleet must spend every
    # other account's quota before touching it, and must step off it as soon as
    # another healthy one exists.
    #
    # Unrelated to `redeem_reserve`, which counts reset CREDITS to keep in hand.
    #
    # Reserve outranks the use-it-or-lose-it reset ordering ON PURPOSE, and that
    # is the cost of the feature: a reserved account can let weekly quota expire
    # unharvested. Within each group the reset-soonest ordering is untouched, so
    # every other optimisation still applies to the accounts that are in play.
    # Reserve NEVER means forbidden: when no other account is healthy, a reserved
    # one is selected exactly as before — see `_reserve_rank`.
    reserve_accounts: Tuple[str, ...] = ()
    reserve_exit_enabled: bool = True
    harvest_enabled: bool = True
    harvest_window_seconds: float = 86400.0
    harvest_min_weekly_left_pct: float = 40.0
    harvest_max_five_hour_pct: float = 50.0
    harvest_cooldown_seconds: float = 10800.0
    # Reset-credit redemption. Defaults OFF (notify-only) — turning it on is the
    # user's explicit opt-in to spend a finite resource autonomously. Thresholds
    # follow the Sol design review: starvation is a HIGH bar (true unavailability,
    # never ambiguous-unknown), and expiry-harvest executes near the last safe
    # moment so more usage accrues first.
    redeem_enabled: bool = False
    redeem_starvation: bool = True
    redeem_expiry_harvest: bool = True
    redeem_reserve: int = 0
    redeem_starvation_breach_reserve: bool = True
    redeem_starvation_pct: float = 99.0
    redeem_harvest_min_weekly_pct: float = 15.0
    redeem_expiry_notify_seconds: float = 86400.0     # 24h: notify horizon
    redeem_expiry_safety_lead_seconds: float = 3600.0  # 1h: execute window before expiry
    redeem_request_margin_seconds: float = 300.0       # require expires_at > now + margin
    redeem_cooldown_seconds: float = 3600.0


@dataclass(frozen=True)
class PolicyState:
    """Persistable policy state shared across provider evaluations."""

    last_switch_at: Mapping[str, float] = field(default_factory=dict)
    last_ladder_rotation_at: Mapping[str, float] = field(default_factory=dict)
    ladder_active: Mapping[str, bool] = field(default_factory=dict)
    unknown_active_ticks: Mapping[str, int] = field(default_factory=dict)
    last_harvest_at: Mapping[str, float] = field(default_factory=dict)
    harvested_resets: Mapping[str, Mapping[str, float]] = field(default_factory=dict)
    last_redeem_at: Mapping[str, float] = field(default_factory=dict)
    redeemed_credits: Mapping[str, float] = field(default_factory=dict)
    redeem_backoff: Mapping[str, float] = field(default_factory=dict)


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

    @property
    def healthy(self) -> bool:
        return self.known and self.score is not None and self.score < 1.0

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
class RedeemDecision(Decision):
    """Request redemption of one reset credit on an account.

    ``idempotency_key`` is deterministic from ``credit_id`` so a retry of the
    same logical redeem reuses it and the server de-dupes (credits are
    single-use). The runtime performs the HTTP consume.
    """

    account_id: str
    credit_id: str
    idempotency_key: str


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
    five_hour_percent: Optional[float] = None
    weekly_percent: Optional[float] = None
    scoped_percent: Optional[float] = None
    universal_blocked = False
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
            else:
                weekly_percent = (
                    window.used_percent if weekly_percent is None
                    else max(weekly_percent, window.used_percent)
                )
        # A UNIVERSAL window at 100% blocks everything; a scoped per-model window
        # (name "scoped:...") at 100% only blocks that model.
        if window.used_percent >= 100.0 and not window.name.startswith("scoped:"):
            universal_blocked = True

    # For providers that always report a 5h session window (Claude), its absence
    # means we can't tell a session-blocked account from a healthy one, so a
    # weekly-only snapshot is UNKNOWN. Providers WITHOUT a 5h concept (Codex only
    # reports a weekly window) set require_five_hour=False and are unaffected.
    if config.require_five_hour and five_hour_percent is None:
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


def _reserve_rank(account_id: str, config: PolicyConfig) -> int:
    """0 for an ordinary account, 1 for a last-resort one.

    Kept as its own function so every ranking path shares one definition of
    "reserved" and none can drift.
    """
    return 1 if account_id in config.reserve_accounts else 0


def _reset_score_key(
    account: AccountEvaluation,
    snapshots: Mapping[str, AccountSnapshot],
    config: PolicyConfig,
    now: float,
) -> Tuple[int, int, float, float, str]:
    """Prefer rideable accounts whose weekly quota is about to reset.

    Two tiers: an account whose 5h window is mostly spent (>= rideable
    cutoff) is not worth switching TO even if its weekly resets soonest —
    it would go red again within minutes. Such accounts rank behind every
    rideable one, still ordered by reset then score.

    Reserve outranks BOTH: a last-resort account is only reached once every
    ordinary one has been considered, and it is still ORDERED normally among its
    peers, so it stays selectable when nothing else is healthy.

    Reserve deliberately sits AHEAD of `tier`. An earlier version put it after,
    reasoning that a reserved account which can serve beats an ordinary one that
    cannot — but that premise is false. `tier` flips at `rideable_five_hour_pct`
    (75%) while the health cutoff is 95%, so a tier-1 account is healthy by
    construction with up to 20 points of session headroom left; it serves fine.
    Ordering tier first therefore read "prefer the owner's own account over any
    ordinary one past 75% 5h", which is the exact opposite of the intent, and it
    also produced a guaranteed double switch: ranking picked the reserve, then
    the reserve-exit trigger moved off it one cooldown later.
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
        _reserve_rank(account.account_id, config),
        tier,
        resets_at,
        account.score,
        account.account_id,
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


def _window_of(snapshot: AccountSnapshot, kind: "WindowKind") -> Optional[Window]:
    for window in snapshot.windows:
        if window.kind == kind:
            return window
    return None


# Only reset types whose reset behaviour is observed/understood may be redeemed
# automatically. 0.144.6 recognizes exactly "codex_rate_limits" (Weekly + 5h);
# any other/unknown type stays notify-only until validated (Sol review).
REDEEMABLE_RESET_TYPES = frozenset({"codex_rate_limits"})


def _idempotency_key(credit_id: str) -> str:
    """Deterministic UUID from a credit id.

    Crash-safe by construction: a retry of the same logical redeem (same credit)
    always yields the same request id, so the server de-dupes it — no need to
    persist a random UUID before the POST to avoid a double-spend.
    """
    digest = hashlib.sha256(("subswitch-redeem:" + credit_id).encode("utf-8")).digest()
    return str(uuid.UUID(bytes=digest[:16]))


def evaluate_credits(
    snapshot: ProviderSnapshot,
    config: PolicyConfig,
    state: PolicyState,
    now: float,
) -> Tuple[Tuple[Decision, ...], PolicyState]:
    """Decide whether to redeem ONE reset credit this tick (pure).

    Two triggers, at most one redeem per tick:
      A. Starvation — EVERY account is truly unavailable (weekly at/over the
         high starvation bar), with no ambiguous-unknown account that might
         still be healthy. The credit type in play resets both weekly and 5h,
         so a maxed 5h is NOT a reason to exclude an account. Selection follows
         Sol's ordering: a credit that would otherwise expire first, then
         earliest expiry, then furthest natural recovery, then the active
         account, then id.
      B. Expiry-harvest — a credit will expire before its account's natural
         reset (use-it-or-lose-it) and the account has used enough quota to
         make the reset worth it. It is NOTIFIED early but only EXECUTED within
         a safety lead of expiry, so more usage accrues first.

    When ``redeem_enabled`` is False (default) every decision is surfaced as a
    notification instead of a redemption. Only allowlisted reset types and
    unexpired credits are ever eligible.
    """
    provider = snapshot.provider
    last_redeem = dict(state.last_redeem_at)
    redeemed = dict(state.redeemed_credits)

    backoff = dict(state.redeem_backoff)
    present_ids = {c.credit_id for a in snapshot.accounts for c in a.reset_credits}
    redeemed = {cid: t for cid, t in redeemed.items() if cid in present_ids}
    backoff = {cid: t for cid, t in backoff.items() if cid in present_ids}
    unchanged = replace(
        state, last_redeem_at=last_redeem, redeemed_credits=redeemed, redeem_backoff=backoff
    )

    def eligible(account: AccountSnapshot) -> Tuple[ResetCredit, ...]:
        return tuple(
            c for c in account.reset_credits
            if c.credit_id not in redeemed
            and backoff.get(c.credit_id, 0.0) <= now
            and c.reset_type in REDEEMABLE_RESET_TYPES
            and (c.expires_at is None
                 or c.expires_at > now + config.redeem_request_margin_seconds)
        )

    infos = [
        (a, _window_of(a, WindowKind.WEEKLY), _window_of(a, WindowKind.FIVE_HOUR), eligible(a))
        for a in snapshot.accounts
    ]

    def cooldown_ok(account_id: str) -> bool:
        return now - last_redeem.get(account_id, float("-inf")) >= config.redeem_cooldown_seconds

    def expires_before_natural(credit: ResetCredit, weekly: Optional[Window]) -> bool:
        # A credit that will be LOST before its account's own weekly reset — the
        # only credits that carry use-it-or-lose-it urgency. Independent of the
        # notification horizon (that only decides WHEN to warn/execute).
        if credit.expires_at is None:
            return False
        return weekly is None or weekly.resets_at is None or credit.expires_at < weekly.resets_at

    def within_notify(credit: ResetCredit) -> bool:
        return credit.expires_at is not None and (
            credit.expires_at - now <= config.redeem_expiry_notify_seconds
        )

    chosen: Optional[Tuple[AccountSnapshot, ResetCredit, str]] = None

    # --- Trigger A: hard starvation --------------------------------------------
    if config.redeem_starvation:
        # Require EVERY account to be a fresh, error-free, weekly observation at
        # or above the bar. A single errored/unknown account might still be
        # healthy, so it blocks starvation rather than being ignored.
        # Any account that is not a fresh, error-free, windowed observation
        # blocks starvation — a stale/errored account might actually be healthy,
        # and spending a finite credit on a false "everyone is dead" is costly.
        blocking = any(
            w is None
            or a.error is not None
            or a.observed_at is None
            or (now - a.observed_at) > config.stale_max_seconds
            for (a, w, _, _) in infos
        )
        starved = (
            bool(infos)
            and not blocking
            and all(w.used_percent >= config.redeem_starvation_pct for (_, w, _, _) in infos)
        )
        if starved:
            pairs = [
                (a, w, c)
                for (a, w, _, cs) in infos if cooldown_ok(a.account_id)
                for c in cs
            ]
            if pairs:
                def _star_key(item):
                    a, w, c = item
                    natural = w.resets_at if (w and w.resets_at is not None) else float("inf")
                    return (
                        0 if expires_before_natural(c, w) else 1,     # save doomed credits first
                        c.expires_at if c.expires_at is not None else float("inf"),
                        -natural,                                     # furthest natural recovery
                        0 if a.account_id == snapshot.active_account_id else 1,
                        c.credit_id,
                    )
                candidate = min(pairs, key=_star_key)
                # Reserve is computed AFTER the candidate is (hypothetically)
                # consumed, and a doomed credit never counts toward it.
                remaining_non_doomed = sum(
                    1 for (_, w2, _, cs) in infos for c2 in cs
                    if not expires_before_natural(c2, w2)
                    and not (c2.credit_id == candidate[2].credit_id)
                )
                reserve_ok = (
                    config.redeem_starvation_breach_reserve
                    or remaining_non_doomed >= config.redeem_reserve
                )
                if reserve_ok:
                    a, w, c = candidate
                    chosen = (a, c, "starvation: all accounts weekly-exhausted; restoring %s" % a.account_id)

    # --- Trigger B: expiry-harvest ---------------------------------------------
    if chosen is None and config.redeem_expiry_harvest:
        doomed = [
            (a, w, c)
            for (a, w, _, cs) in infos
            if w is not None and cooldown_ok(a.account_id)
            and w.used_percent >= config.redeem_harvest_min_weekly_pct
            for c in cs if expires_before_natural(c, w) and within_notify(c)
        ]
        if doomed:
            executable = [
                (a, w, c) for (a, w, c) in doomed
                if c.expires_at is not None
                and c.expires_at - now <= config.redeem_expiry_safety_lead_seconds
            ]
            if executable:
                a, w, c = min(executable, key=lambda t: (t[2].expires_at, t[0].account_id))
                chosen = (a, c, "expiry-harvest: credit expiring now with %d%% weekly used"
                          % int(w.used_percent))
            else:
                # Not yet the safe moment — notify so nothing is lost silently.
                a, w, c = min(doomed, key=lambda t: (t[2].expires_at or float("inf"), t[0].account_id))
                notice = NotifyDecision(
                    provider,
                    "reset credit on %s expires soon; will redeem near expiry" % a.account_id,
                    key="redeem-pending:%s:%s" % (a.account_id, c.credit_id),
                    message="subswitch: a reset credit on %s expires soon and will be "
                    "redeemed near its expiry (%d%% weekly used)." % (a.account_id, int(w.used_percent)),
                )
                return (notice,), unchanged

    if chosen is None:
        return tuple(), unchanged

    account, credit, reason = chosen
    dedupe_key = "redeem:%s:%s" % (account.account_id, credit.credit_id)
    if config.redeem_enabled:
        # State is NOT mutated on emit: the executor records the spend only on a
        # terminal HTTP outcome, so a timeout/5xx re-emits the SAME (deterministic
        # UUID) next tick and the server de-dupes. Marking here would strand a
        # Historical context removed
        decision = RedeemDecision(
            provider, reason, account.account_id, credit.credit_id,
            _idempotency_key(credit.credit_id),
        )
        return (decision,), unchanged
    notice = NotifyDecision(
        provider,
        "auto-redeem is OFF; " + reason,
        key=dedupe_key,
        message="subswitch WOULD redeem a reset credit on %s (%s). Enable redeem to act."
        % (account.account_id, reason),
    )
    return (notice,), unchanged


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
    evaluations = tuple(
        evaluate_account(account, effective_config, now) for account in snapshot.accounts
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

    def _escape_target() -> Optional[AccountEvaluation]:
        """Best account to flee to when the active MUST leave.

        Priority: a healthy account, then a red-but-serviceable one (5h not
        spent — can still serve *something*), and only as a last resort a
        session-blocked one (every option is dead). This guarantees the
        fallthrough paths never strand the user, and never pick a useless
        target while a serviceable one exists.

        Reserve ranks first WITHIN each tier, never across them. Measured on the
        owner's fleet: the account he was about to reserve was the single most
        frequent switch target on the machine, reached by usage-unknown failover
        5.5x more often than by quota pressure — because during a DNS burst the
        other homes sit in collector backoff while whichever one last succeeded
        stays readable. Escaping blindly onto the reserve, then stepping off it
        one cooldown later, is a round trip that repeats for as long as the
        network flaps. Tier order is untouched, so this still never strands: it
        only breaks ties the old key left to account id.
        """
        def _escape_key(account: AccountEvaluation) -> Tuple[Any, ...]:
            return (_reserve_rank(account.account_id, config),) + tuple(_raw_key(account))

        if alternatives:
            return alternatives[0]
        serviceable_red = sorted(
            (a for a in known
             if a.account_id != snapshot.active_account_id and not a.fully_blocked),
            key=_escape_key,
        )
        if serviceable_red:
            return serviceable_red[0]
        other = sorted(
            (a for a in known if a.account_id != snapshot.active_account_id),
            key=_escape_key,
        )
        return other[0] if other else None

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

    # An observed usage-limit message is authoritative even when the active
    # telemetry still looks fine — flee to the best serviceable account (not
    # only a strictly-healthy one), so a red-but-serviceable alternative is
    # still honored instead of the signal being dropped.
    observed_target = _escape_target() if snapshot.hard_limit_observed else None
    if observed_target is not None:
        if active is not None and active.known:
            unknown_ticks[provider] = 0
        else:
            unknown_ticks[provider] = unknown_ticks.get(provider, 0) + 1
        decisions.append(
            SwitchDecision(
                provider,
                "hard limit: observed usage-limit error",
                snapshot.active_account_id,
                observed_target.account_id,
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
        # The active account missing from the snapshot ENTIRELY is at least as
        # blind as one whose usage is stale, so the same fail-safe applies: with
        # a serviceable account available, leave at once rather than waiting out
        # `unknown_ticks` while usage keeps climbing unseen.
        blind_now = config.blind_active_switch and streak >= config.blind_active_ticks
        # Same damping as the stale-active path: a blind flee obeys the ordinary
        # Historical context removed
        # The FIRST tick of a blind episode escapes immediately; only REPEATS
        # wait for the cooldown. Gating every failover on the cooldown stopped
        # the storm but also trapped a genuinely dead active account for up to
        # 300s whenever an unrelated switch had just happened. Streak == 1 means
        # Historical context removed
        # urgent; streak > 1 means moving did not help, so slow down.
        # Escalating damping: each further blind tick widens the required gap, so
        # Historical context removed
        # instead of ping-ponging every cooldown forever (measured: 72 switches
        # in 6 hours). A flat cooldown bounded the RATE but never terminated.
        # A known reading resets the streak, so normal responsiveness returns
        # the moment measurement recovers.
        # Escalation must TERMINATE, not plateau. Capping the multiplier bounded
        # the RATE to one swap per 30 min but never stopped: measured 12 switches
        # over 6h of continuous blindness, and it would have run forever. Past
        # Historical context removed
        # merely moves the blindness onto whichever account becomes active — so
        # stop entirely. A known reading resets the streak and full
        # responsiveness returns at once.
        damping_step = min(max(streak, 1), BLIND_DAMPING_MAX_STEPS)
        required_gap = config.cooldown_seconds * damping_step
        blind_ready = (
            streak <= BLIND_DAMPING_MAX_STEPS
            and now - last_switch.get(provider, float("-inf")) >= required_gap
        )
        # The cooldown gates EVERY unknown-failover, not just the early blind
        # one. Once the streak passes `unknown_ticks` it keeps growing, so
        # without this the daemon switched on every single tick for as long as
        # the blindness lasted — swapping credentials under live sessions once a
        # minute. Bounded to one move per cooldown; if it is still blind after
        # Historical context removed
        escape = (
            _escape_target()
            if (blind_ready and (blind_now or streak >= config.unknown_ticks))
            else None
        )
        if escape is not None and escape.fully_blocked:
            # NEVER flee onto an account that serves nothing, whatever the
            # streak. `_escape_target` has a last-resort tier that returns one
            # so the generic paths never strand the user; for blindness that
            # trade is always wrong.
            escape = None
        elif (
            blind_now
            and streak < config.unknown_ticks
            and escape is not None
            and escape.red
        ):
            # A target that serves nothing is not an escape — fall back to the
            # ordinary streak behaviour rather than moving somewhere useless.
            escape = None
        if escape is not None:
            decisions.append(
                SwitchDecision(
                    provider,
                    "active account absent for %d consecutive cycles" % streak,
                    snapshot.active_account_id,
                    escape.account_id,
                    True,
                )
            )
            decisions.append(
                NotifyDecision(
                    provider=provider,
                    reason="active account absent; usable account available",
                    key="unknown-failover:%s" % snapshot.active_account_id,
                    message="Active %s account %s is absent from usage data; failing over to %s."
                    % (provider, snapshot.active_account_id, escape.account_id),
                )
            )
            last_switch[provider] = now
        else:
            reason = "active account is absent from candidate snapshot"
            if not known:
                reason += "; no usable switch target"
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
        # Historical context removed
        #
        # Historical context removed
        # Historical context removed
        # account updated fine, so the daemon never saw 95%, the user hit 100%,
        # and rotation only came from this streak counter minutes too late.
        #
        # Waiting `unknown_ticks` cycles is fail-OPEN: it gambles that a blind
        # account is fine. With several accounts available, a needless switch
        # costs almost nothing while staying blind costs everything — so blind
        # on the active account now means LEAVE, immediately.
        #
        # The point of doing it here rather than fixing each cause: this catches
        # blindness whatever produced it — expired token, 429, network, keychain,
        # or a cause not yet encountered. Every blindness bug found this week was
        # one nobody predicted.
        blind_now = config.blind_active_switch and streak >= config.blind_active_ticks
        # DAMPING — without this the fail-safe becomes a switch storm.
        #
        # The measurement path for the ACTIVE account is unique to it (only the
        # active slot consults the live credential). So when that path breaks,
        # WHICHEVER account is active goes blind — flee, the new active goes
        # blind, flee back, forever, swapping credentials under running sessions
        # every tick. Fleeing blindness must therefore obey the ordinary
        # cooldown: one move per cooldown bounds the churn, and if the next
        # account is blind too the problem is the measurement path, not the
        # account — no amount of switching fixes that.
        # The FIRST tick of a blind episode escapes immediately; only REPEATS
        # wait for the cooldown. Gating every failover on the cooldown stopped
        # the storm but also trapped a genuinely dead active account for up to
        # 300s whenever an unrelated switch had just happened. Streak == 1 means
        # Historical context removed
        # urgent; streak > 1 means moving did not help, so slow down.
        # Escalating damping: each further blind tick widens the required gap, so
        # Historical context removed
        # instead of ping-ponging every cooldown forever (measured: 72 switches
        # in 6 hours). A flat cooldown bounded the RATE but never terminated.
        # A known reading resets the streak, so normal responsiveness returns
        # the moment measurement recovers.
        # Escalation must TERMINATE, not plateau. Capping the multiplier bounded
        # the RATE to one swap per 30 min but never stopped: measured 12 switches
        # over 6h of continuous blindness, and it would have run forever. Past
        # Historical context removed
        # merely moves the blindness onto whichever account becomes active — so
        # stop entirely. A known reading resets the streak and full
        # responsiveness returns at once.
        damping_step = min(max(streak, 1), BLIND_DAMPING_MAX_STEPS)
        required_gap = config.cooldown_seconds * damping_step
        blind_ready = (
            streak <= BLIND_DAMPING_MAX_STEPS
            and now - last_switch.get(provider, float("-inf")) >= required_gap
        )
        # The cooldown gates EVERY unknown-failover, not just the early blind
        # one. Once the streak passes `unknown_ticks` it keeps growing, so
        # without this the daemon switched on every single tick for as long as
        # the blindness lasted — swapping credentials under live sessions once a
        # minute. Bounded to one move per cooldown; if it is still blind after
        # Historical context removed
        escape = (
            _escape_target()
            if (blind_ready and (blind_now or streak >= config.unknown_ticks))
            else None
        )
        # `_escape_target` has a last-resort tier that returns a fully-blocked
        # account so the generic paths never strand the user. That is the wrong
        # trade for an EARLY blind flee: the active account is merely unmeasured
        # and may be perfectly healthy, while a fully-blocked target definitely
        # serves nothing. Only accept a serviceable escape here; if none exists,
        # fall back to the ordinary streak behaviour.
        if escape is not None and escape.fully_blocked:
            # NEVER flee onto an account that serves nothing, whatever the
            # streak. `_escape_target` has a last-resort tier that returns one
            # so the generic paths never strand the user; for blindness that
            # trade is always wrong.
            escape = None
        elif (
            blind_now
            and streak < config.unknown_ticks
            and escape is not None
            and escape.red
        ):
            escape = None
        if escape is not None:
            decisions.append(
                SwitchDecision(
                    provider,
                    "active usage unknown for %d consecutive cycles" % streak,
                    active.account_id,
                    escape.account_id,
                    True,
                )
            )
            decisions.append(
                NotifyDecision(
                    provider=provider,
                    reason="active usage unknown; usable account available",
                    key="unknown-failover:%s" % active.account_id,
                    message="Active %s account %s has unknown usage; failing over to %s."
                    % (provider, active.account_id, escape.account_id),
                )
            )
            last_switch[provider] = now
        else:
            reason = active.unknown_reason or "active usage unknown"
            if not known:
                reason += "; no usable switch target"
            else:
                reason += "; failover streak %d/%d" % (streak, config.unknown_ticks)
            decisions.append(NoneDecision(provider, reason))
        return _result(
            decisions, last_switch, last_rotation, ladders, unknown_ticks, last_harvest,
            harvested_resets, evaluations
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
    forced_target = _escape_target() if active.fully_blocked else None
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
                "hard limit: window reached 100%",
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
        last_switch[provider] = now
        return _result(
            decisions, last_switch, last_rotation, ladders, unknown_ticks, last_harvest,
            harvested_resets, evaluations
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
            if account.account_id == snapshot.active_account_id:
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
        if kind == "per-model" and not tier_one:
            ordered = []

        if ordered:
            target = ordered[0]
            tier = "tier1(all-dimensions-healthy)" if target in tier_one else "tier2(per-model spent)"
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
            last_switch[provider] = now
            return _result(
                decisions, last_switch, last_rotation, ladders, unknown_ticks, last_harvest,
                harvested_resets, evaluations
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
        cooldown_ready = now - last_switch.get(provider, float("-inf")) >= config.cooldown_seconds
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

        other_known = sorted(
            (account for account in known if account.account_id != active.account_id),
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
            now - last_rotation.get(provider, float("-inf"))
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
            last_switch[provider] = now
            last_rotation[provider] = now
        elif not rotation_due and other_known and interval_ready:
            # Enter (or keep) the ladder on the most serviceable account (lowest
            # _raw_key ranks non-session-blocked first). min over ALL known
            # includes the active, so a serviceable active stays put instead of
            # being traded for a session-dead one. Candidates pressure would
            # immediately evict are excluded for the same reason as above.
            entry_pool = [
                account for account in known
                if account.account_id == active.account_id or not _pressure_evicts(account)
            ] or list(known)
            best = min(entry_pool, key=_raw_key)
            # Moving costs a keychain rewrite, so it needs a real margin —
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
                last_switch[provider] = now
                # ONE invariant for the whole ladder: it moves at most once per
                # `ladder_rotation_seconds`, whichever branch fires. Only the
                # rotation branch stamped this, so an entry move could land one
                # tick after a rotation and immediately re-pick — two keychain
                # rewrites 60s apart.
                last_rotation[provider] = now

        if not decisions:
            decisions.append(NoneDecision(provider, "all-red ladder: staying on current account"))
        return _result(
            decisions, last_switch, last_rotation, ladders, unknown_ticks, last_harvest,
            harvested_resets, evaluations
        )

    # LEAVE THE RESERVE — the only proactive trigger besides harvesting that acts
    # while the active account is still healthy.
    #
    # Ranking alone decides where a switch GOES; it never starts one. Without
    # this, a reserved account that is already active keeps serving until it goes
    # red at 95%, which is the exact opposite of holding it back. Sorted order
    # already puts ordinary accounts first, but the target is re-filtered here so
    # this path cannot depend on that ordering staying true.
    #
    # It cannot oscillate: once the switch lands, the active account is no longer
    # reserved, so the condition is false on the following tick. The standard
    # switch cooldown still applies, so an alternative that flaps healthy/unhealthy
    # cannot drive rapid churn either.
    if (
        active.healthy
        and not started_in_ladder
        and config.reserve_exit_enabled
        and _reserve_rank(active.account_id, config) == 1
    ):
        ordinary = [
            candidate for candidate in alternatives
            if _reserve_rank(candidate.account_id, config) == 0
        ]
        # No ordinary account healthy → the reserve is the right place to be.
        # Reserve never means forbidden.
        if ordinary and (
            now - last_switch.get(provider, float("-inf")) >= config.cooldown_seconds
        ):
            target = ordinary[0]
            reason = "leaving reserved account: %s is healthy" % target.account_id
            decisions.append(
                SwitchDecision(provider, reason, active.account_id, target.account_id)
            )
            # Every other proactive switch notifies. Without this the owner's own
            # account is swapped out from under him with nothing but a log line,
            # and he sees the arrivals (failover notices) but never the exits.
            decisions.append(
                NotifyDecision(
                    provider=provider,
                    reason=reason,
                    key="reserve-exit:%s" % target.account_id,
                    message=(
                        "%s stepping off reserved account %s onto %s."
                        % (provider, active.account_id, target.account_id)
                    ),
                )
            )
            last_switch[provider] = now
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
                # Harvesting INTO a reserved account is just spending it early
                # under a different name — the one thing the reserve exists to
                # prevent. Its expiring quota is knowingly left on the table.
                and _reserve_rank(candidate.account_id, config) == 0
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
                # A reserved active must never claim harvest-target status: doing
                # so parks the fleet on the owner's account FOR HARVESTING and
                # suppresses the ordinary account's legitimate harvest — the same
                # "spend it early under another name" the candidate filter blocks.
                and _reserve_rank(active.account_id, config) == 0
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


def _raw_key(account: AccountEvaluation) -> Tuple[int, float, float, int, str]:
    """Ladder ranking — which red account to ride / rotate to.

    A 5h-session-blocked account can't serve ANY request, so it sorts strictly
    last (tier 1). Among accounts that can still serve, prefer the one with the
    most immediate session headroom (lowest 5h), then the lowest overall usage,
    then a stable id. This stops the ladder from parking on a session-dead
    account while a usable one is available.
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
        account.account_id,
    )


LADDER_BIN_PERCENT = 5.0

# How many escalating steps a blind failover takes before it gives up entirely.
BLIND_DAMPING_MAX_STEPS = 6


def _ladder_key(account: AccountEvaluation) -> Tuple[int, float, float, int]:
    """`_raw_key` quantised, for deciding whether to ROTATE off the active.

    Ordering candidates by raw percent is fine; deciding to *move* on it is not.
    Riding an account raises its own 5h usage by ~1%/minute, which instantly
    ranks it below every idle peer — so "strictly better target exists" is true
    again on the very next poll, forever. Measured 2026-07-28: a closed cycle
    1 → 4 → 6 → 1 rotating every 62s, each hop rewriting the keychain.

    Binning to `LADDER_BIN_PERCENT` means the act of riding cannot manufacture
    the improvement that justifies leaving: a peer must be a genuine bin better.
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
