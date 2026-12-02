"""Pure admission for Linux Codex reset credits. No provider or filesystem I/O."""

from dataclasses import dataclass
from typing import Optional, Sequence


@dataclass(frozen=True)
class Credit:
    id: str
    expires_at: Optional[float]
    reset_type: str


@dataclass(frozen=True)
class Candidate:
    home: str
    weekly_pct: float
    reset_at: Optional[float]
    allowed: Optional[bool]
    observed_at: float
    credits: Sequence[Credit]


def choose(candidates: Sequence[Candidate], now: float, *, active: str = "",
           all_managed_present: bool = True,
           starvation_pct: float = 99.0, starvation_reset_hours: float = 3.0,
           harvest_pct: float = 15.0, harvest_lead_minutes: float = 60.0,
           threshold_pct: float = 95.0, threshold_reset_hours: float = 24.0,
           request_margin_seconds: float = 300.0,
           freshness_seconds: float = 1200.0):
    """Return (home, credit, reason), or None. Unknown homes veto starvation."""
    fresh = bool(candidates) and all(
        0 <= now - row.observed_at <= freshness_seconds for row in candidates
    )
    starved = fresh and all_managed_present and all(
        row.allowed is False or row.weekly_pct >= starvation_pct
        for row in candidates
    )
    far_reset = starved and all(
        row.reset_at is not None and row.reset_at - now > starvation_reset_hours * 3600
        for row in candidates
    )
    credits = [
        (row, credit) for row in candidates for credit in row.credits
        if credit.reset_type == "codex_rate_limits"
        and (credit.expires_at is None or credit.expires_at > now + request_margin_seconds)
    ]
    if far_reset and credits:
        # A redeemed credit restarts that account's weekly window, so it also
        # throws away the account's own pending reset. Spend it on the account
        # whose own reset is farthest away; expiry only breaks ties (credits
        # about to expire unused are the harvest branch's job).
        row, credit = min(credits, key=lambda pair: (
            -(pair[0].reset_at or 0),
            pair[1].expires_at if pair[1].expires_at is not None else float("inf"),
            0 if pair[0].home == active else 1,
            pair[0].home,
        ))
        return row.home, credit, "starvation"
    harvest = [
        (row, credit) for row, credit in credits
        if 0 <= now - row.observed_at <= freshness_seconds
        and row.weekly_pct >= harvest_pct and credit.expires_at is not None
        and credit.expires_at - now <= harvest_lead_minutes * 60
    ]
    if harvest:
        row, credit = min(harvest, key=lambda pair: (pair[1].expires_at, pair[0].home))
        return row.home, credit, "expiry-harvest"
    # An account 5% from its weekly limit spends its own
    # credit, without waiting for every account to run out. Within a day of
    # its own reset the credit would buy less than a day, so it is kept.
    threshold = [
        (row, credit) for row, credit in credits
        if 0 <= now - row.observed_at <= freshness_seconds
        and (row.allowed is False or row.weekly_pct >= threshold_pct)
        and row.reset_at is not None
        and row.reset_at - now > threshold_reset_hours * 3600
    ]
    if threshold:
        row, credit = min(threshold, key=lambda pair: (
            -(pair[0].reset_at or 0),
            pair[1].expires_at if pair[1].expires_at is not None else float("inf"),
            pair[0].home,
        ))
        return row.home, credit, "threshold"
    return None
