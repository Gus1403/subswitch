"""Shared, credential-free account capacity helpers for launch selection."""
from __future__ import annotations

import math
import re
from datetime import datetime

FRESH = 1200.0


def model_key(value):
    """Collapse CLI and provider spellings to the scoped-quota family."""
    raw = str(value or '').strip().casefold().replace('_', '-').replace(' ', '-')
    raw = re.sub(r'\[[^\]]*\]$', '', raw)
    if raw.startswith('claude-'):
        raw = raw[len('claude-'):]
    family = raw.split('-', 1)[0]
    return family if family in ('fable', 'opus', 'sonnet', 'haiku') else raw


def number(value):
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (ValueError, TypeError):
        return None


def timestamp(value):
    result = number(value)
    if result is not None:
        return result
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return parsed.timestamp() if parsed.tzinfo is not None else None
    except (AttributeError, ValueError, TypeError, OverflowError):
        return None


def capacity(windows, observed, now, previous=None, model='Fable', freshness=FRESH,
             require_model_quota=True, harvest_horizon_seconds=3600.0):
    """Complete quota only. Reset expiry requires a NEW observation, never zeroing.

    The base launch formula remains the capacity floor.  A bounded reset-aware
    harvest bonus favors capacity that will expire within the caller's existing
    harvest horizon, while the bottleneck headroom keeps a nearly spent home
    from becoming a preferred destination.  Measured depletion remains a
    separate, bounded penalty so similar candidates still spread smoothly.
    """
    model = str(model or 'Fable')
    scoped_name = 'scoped:' + model_key(model)
    observed = number(observed)
    if observed is None or not 0 <= now - observed <= freshness:
        return None
    if not isinstance(windows, (list, tuple)) or not all(isinstance(w, dict) for w in windows):
        return None
    selected = {}
    for row in windows:
        name = str(row.get('name', '')).casefold()
        if name.startswith('scoped:'):
            name = 'scoped:' + model_key(name.split(':', 1)[1])
        if name not in ('fivehour', 'sevenday', scoped_name):
            continue
        pct = number(row.get('used_percent', row.get('pct')))
        reset = timestamp(row.get('resets_at', row.get('resetsAt')))
        if pct is None or not 0 <= pct < 100 or (pct > 0 and reset is None):
            return None
        if reset is not None and reset <= now:
            return None
        if name in selected:  # Conflicting/duplicate windows are not proof.
            return None
        selected[name] = (pct, reset)
    # The provider can omit the five-hour window entirely. Weekly remains the
    # mandatory universal reading; no five-hour percentage is fabricated in
    # the observation. Use weekly headroom for this scorer's missing term.
    if 'sevenday' not in selected:
        return None
    if require_model_quota and scoped_name not in selected and 'fivehour' in selected:
        return None
    names = tuple(name for name in ('fivehour', 'sevenday', scoped_name) if name in selected)
    weekly = 100 - selected['sevenday'][0]
    five = 100 - selected['fivehour'][0] if 'fivehour' in selected else weekly
    # An unreported model cap is unknown, not exhausted.  The shared caps are
    # still complete evidence, so use their bottleneck without inventing a
    # zero-sized scoped quota.
    scoped = 100 - selected[scoped_name][0] if scoped_name in selected else min(five, weekly)
    base = min(five, weekly, scoped) * (.60 * scoped + .25 * weekly + .15 * five) / 100
    horizon = number(harvest_horizon_seconds)
    if horizon is None or horizon <= 0:
        horizon = 3600.0
    headroom = min(five, weekly, scoped)
    # Each reset contributes only the capacity it would discard.  The most
    # urgent dimension is enough: using more would multiply one account's
    # correlated quota windows.  The 25-point guard is deliberately gradual,
    # not an eligibility threshold; low-headroom capacity is still eligible
    # but cannot win merely because it resets first.
    harvest = max([0.0] + [
        max(0., 1 - (reset - now) / horizon) * (100 - pct) / 100
        for pct, reset in selected.values() if reset is not None
    ])
    harvest_bonus = .75 * harvest * min(1., headroom / 25.)
    rate = 0.0
    if isinstance(previous, dict):
        before = number(previous.get('observedAt'))
        if before == observed:
            rate = max(0., number(previous.get('depletionPerHour')) or 0.)
        if before is not None and 30 <= observed - before <= 3600:
            for name in names:
                old = previous.get('dimensions', {}).get(name)
                pct, reset = selected[name]
                if isinstance(old, (list, tuple)) and len(old) == 2 and old[1] == reset and number(old[0]) is not None and pct >= number(old[0]):
                    rate = max(rate, (pct - number(old[0])) * 3600 / (observed - before))
    return {'weight': base * (1 + harvest_bonus) / (1 + min(1., rate / 20)),
            'headroom': headroom, 'depletionPerHour': rate,
            'harvestBonus': harvest_bonus, 'harvestHorizonSeconds': horizon,
            'observedAt': observed, 'dimensions': selected}


def usage_windows(usage):
    return [dict(usage[name], name=name) for name in ('fiveHour', 'sevenDay') if name in usage] + [
        dict(row, name='scoped:' + str(row.get('name', ''))) for row in usage.get('scoped', [])]
