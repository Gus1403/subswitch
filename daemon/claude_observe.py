"""Leaf Claude screen parsing and structured account observation.

The daemon keeps compatibility entry points where its callers patch module globals.
"""

import dataclasses
from datetime import datetime, timedelta
import functools
import re
from typing import Any, Callable, Dict, List, Optional, Sequence

from policy import ProviderSnapshot


DEFAULT_CLAUDE_WALL_SIGNATURES = (
    "You've hit your session limit · resets <time> (<TZ>)",
    "You've hit your usage limit · resets <time> (<TZ>)",
    "You've hit your weekly limit · resets <time> (<TZ>)",
    "You've hit your Fable <n> limit · resets <time> (<TZ>)",
    # An account with usage credits enabled renders its weekly wall as a
    # spend-limit banner with no helper line (live 2026-11-08, ~/.claude), and
    # may open a spend dialog under it. The banner carries its own reset, so it
    # is a complete wall (CLAUDE_WALL_SELF_HELPER_RE); the dialog is dismissed
    # only with Esc (wall-spend-dialog-dismiss), never answered.
    "You've hit your monthly spend limit · your weekly limit resets <time> (<TZ>)",
    # Claude Code 2.1.260 renders a SECOND, CLOCK-LESS wall family. `Eeo`
    # carries the Fable prefix at bundle offset 182498409 (constant-pool
    # occurrences 91741080 and 95633816) and appends the remedy arm at
    # 182499633 (pool 95634521):
    # `Run /usage-credits to continue or switch models with /model.`
    # The banner therefore CARRIES ITS OWN REMEDY, so unlike the
    # `hit your ... · resets` family it renders with or without the
    # `/usage-credits to finish ...` helper beneath it, and it names no reset
    # clock at all. The installed bundle emits only the `Fable` member today.
    # Other exact members remain supported when explicitly configured, but do
    # not expand the authoritative default wall surface without evidence.
    "You've reached your Fable limit. Run /usage-credits to continue or "
    "switch models with /model.",
    # Claude Code 2.1.270 rendered this successor in the installed capacity
    # canary. Its settings URL and query string are product copy, so retain
    # them literally rather than accepting a generic usage-credits phrase.
    "You've reached your Fable limit. Switch to another model, or manage "
    "usage credits at claude.ai/settings/usage?from=cc_cli_limit_message, "
    "to continue.",
)
# Product copy for the resume-size warning looks quota-related but is a choice
# dialog, not a provider wall. Keep this deny-list separate from authoritative
# wall templates so a future broad signature cannot latch it.
DEFAULT_CLAUDE_WALL_NEGATIVE_SIGNATURES = (
    "Resuming the full session will consume a substantial portion of your usage limits",
    "We recommend starting a new session instead",
)


CLAUDE_WALL_PREFIX_RE = re.compile(r"^\s*(?:└|╰|⎿|│|├)\s*")
CLAUDE_WALL_CAPTURE_LINES = 60


CLAUDE_TUI_TIP_RE = re.compile(
    r"^\s*⎿[ \u00a0]+Tip:.*$", re.IGNORECASE,
)
# Claude Code 2.1.260 bundle offsets 97129200 and 97129223 assemble
# this footer hint.  The TUI clips the known literal to the pane width with
# U+2026; accepting only a literal prefix keeps the family closed.
CLAUDE_TUI_FOCUS_HINT = (
    "tmux focus-events off · add 'set -g focus-events on' to ~/.tmux.conf "
    "and reattach for focus tracking"
)


def is_usage_limit_line(text: str) -> bool:
    line = _claude_wall_line(text)
    return any(
        _claude_wall_signature_re(signature).fullmatch(line)
        for signature in DEFAULT_CLAUDE_WALL_SIGNATURES
    )


def _claude_tui_tip_block_start(
    lines: Sequence[str], end_index: int,
) -> Optional[int]:
    """Return the start of one Tip plus at most three wrapped prose lines."""

    for start in range(end_index, max(-1, end_index - 4), -1):
        if not CLAUDE_TUI_TIP_RE.fullmatch(lines[start]):
            continue
        if all(
            re.match(r"^[ \u00a0]{4,}\S", item)
            for item in lines[start + 1:end_index + 1]
        ):
            return start
    return None


def _claude_tui_focus_hint(line: str) -> bool:
    """Recognize only the installed focus hint or a U+2026-clipped prefix."""

    value = line.strip()
    return value == CLAUDE_TUI_FOCUS_HINT or (
        value.endswith("…")
        and len(value) > len("tmux focus-events off")
        and CLAUDE_TUI_FOCUS_HINT.startswith(value[:-1])
    )


def _claude_tui_focus_hint_block_start(
    lines: Sequence[str], end_index: int,
) -> Optional[int]:
    """Bind the focus hint to its preceding Tip and optional TUI animation."""

    if not _claude_tui_focus_hint(lines[end_index]):
        return None
    tip_end = end_index - 1
    tip_start = _claude_tui_tip_block_start(lines, tip_end)
    if tip_start is None:
        return end_index
    start = tip_start
    if start > 0 and re.fullmatch(
        r"\*[^\S\n]+[^\n(]{1,80}(?:…|\.\.\.)[^\S\n]*\([^\n)]*\)[^\S\n]*",
        lines[start - 1],
    ):
        start -= 1
    return start


@functools.lru_cache(maxsize=512)
def _claude_wall_signature_re(signature: str) -> re.Pattern[str]:
    """Compile an operator-configured literal template without regex authority.

    A pure function of the signature text; cached because every capture line
    tested against every signature rebuilt it (22.6% of daemon CPU, py-spy
    2026-11-10).
    """

    def _word(word: str) -> str:
        pattern = re.escape(word)
        pattern = pattern.replace("'", "(?:'|’)")
        pattern = pattern.replace(
            re.escape("<time>"),
            # Weekly resets may include the captured month/day prefix.
            r"(?:(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) "
            r"(?:[1-9]|[12][0-9]|3[01]),\s*)?"
            r"(?:(?:[01]?\d|2[0-3]):[0-5][0-9]|"
            r"(?:1[0-2]|0?[1-9])(?::[0-5][0-9])?\s*(?:a\.?m\.?|p\.?m\.?))",
        )
        pattern = pattern.replace(
            re.escape("<TZ>"),
            r"(?:[A-Za-z0-9_+\-]+(?:/[A-Za-z0-9_+\-]+)+|UTC)",
        )
        pattern = pattern.replace(re.escape("<n>"), r"\d+")
        return pattern

    return re.compile(
        r"^%s$" % r"\s+".join(_word(word) for word in signature.split()),
        re.IGNORECASE,
    )


def _claude_wall_line(line: str) -> str:
    """Strip only Claude's documented tree prefix, never prose markers."""

    return CLAUDE_WALL_PREFIX_RE.sub("", line).strip()


def canonical_banner_text(text: Any) -> str:
    """Return the semantic identity shared by equivalent Claude banner text."""

    without_prefix = CLAUDE_WALL_PREFIX_RE.sub("", str(text or ""))
    apostrophes = without_prefix.replace("’", "'").replace("‘", "'")
    return " ".join(apostrophes.split()).lower()


def _parse_claude_reset_text(
    reset_text: str, now: float,
    clock_window_seconds: Optional[float] = None,
) -> Optional[float]:
    """Return only a genuinely parsed reset deadline (no safety default)."""

    try:
        from zoneinfo import ZoneInfo

        relative = re.search(
            r"\bresets?\s+in\s+(?:(?P<hours>\d+)\s*h(?:ours?)?)?"
            r"(?:\s*(?P<minutes>\d+)\s*(?:m(?:in(?:ute)?s?)?|minutes?))?\b",
            reset_text,
            re.IGNORECASE,
        )
        if relative and (relative.group("hours") or relative.group("minutes")):
            return now + int(relative.group("hours") or "0") * 3600 + int(
                relative.group("minutes") or "0"
            ) * 60

        clock = re.search(
            r"\bresets?\s+(?:(?P<when>tomorrow|next\s+"
            r"(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)|"
            r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
            r"jul(?:y)?|aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|"
            r"dec(?:ember)?)\s+\d{1,2}),?\s+)?(?:at\s+)?"
            r"(?:(?P<hour24>[01]?\d|2[0-3]):(?P<minute24>[0-5][0-9])|"
            r"(?P<hour12>1[0-2]|0?[1-9])(?::(?P<minute12>[0-5][0-9]))?\s*"
            r"(?P<ampm>a\.?m\.?|p\.?m\.?))\s*"
            r"\((?P<zone>UTC|[A-Za-z0-9_+\-]+(?:/[A-Za-z0-9_+\-]+)+)\)",
            reset_text,
            re.IGNORECASE,
        )
        if clock is None:
            return None
        if clock.group("hour24") is not None:
            hour = int(clock.group("hour24"))
            minute = int(clock.group("minute24"))
        else:
            hour = int(clock.group("hour12")) % 12
            if clock.group("ampm").replace(".", "").lower() == "pm":
                hour += 12
            minute = int(clock.group("minute12") or "0")
        zone = ZoneInfo(clock.group("zone"))
        current = datetime.fromtimestamp(now, zone)
        when = (clock.group("when") or "").lower()
        candidate_day = current.date()
        if when == "tomorrow":
            candidate_day += timedelta(days=1)
        elif when.startswith("next "):
            weekday = (
                "monday", "tuesday", "wednesday", "thursday",
                "friday", "saturday", "sunday",
            ).index(when.split()[-1])
            candidate_day += timedelta(
                days=((weekday - current.weekday()) % 7) or 7
            )
        elif when:
            parsed = datetime.strptime(when, "%b %d")
            candidate_day = candidate_day.replace(
                month=parsed.month, day=parsed.day
            )

        def local_instants(day: Any) -> List[float]:
            """Return every real instant for this local minute, including folds."""

            local = datetime(day.year, day.month, day.day, hour, minute)
            instants = set()
            for fold in (0, 1):
                instant = local.replace(tzinfo=zone, fold=fold).timestamp()
                round_trip = datetime.fromtimestamp(instant, zone)
                if round_trip.replace(tzinfo=None) == local:
                    instants.add(instant)
            if instants:
                return sorted(instants)

            # ZoneInfo permits imaginary local times. Advance to the first
            # actual minute instead of inventing a pre- or post-gap offset.
            probe = local
            for _minute in range(24 * 60):
                probe += timedelta(minutes=1)
                for fold in (0, 1):
                    instant = probe.replace(tzinfo=zone, fold=fold).timestamp()
                    round_trip = datetime.fromtimestamp(instant, zone)
                    if round_trip.replace(tzinfo=None) == probe:
                        return [instant]
            return []

        if not when and clock_window_seconds is not None:
            if float(clock_window_seconds) >= 24 * 60 * 60.0:
                # Usage/Fable are weekly-class limits. Their bare clock names
                # today's reset: future before that local minute, elapsed
                # after it. The 7-day value remains the plausibility cap.
                today = local_instants(candidate_day)
                future_today = [instant for instant in today if instant > now]
                if future_today:
                    return min(future_today)
                past_today = [instant for instant in today if instant <= now]
                return max(past_today) if past_today else None
            adjacent = [
                instant
                for day in (
                    candidate_day - timedelta(days=1),
                    candidate_day,
                    candidate_day + timedelta(days=1),
                )
                for instant in local_instants(day)
            ]
            future = sorted(instant for instant in adjacent if instant > now)
            if future and future[0] - now <= float(clock_window_seconds):
                return future[0]
            past = [instant for instant in adjacent if instant <= now]
            return max(past) if past else None

        candidate_days = [candidate_day]
        if not when:
            # An unqualified clock means the earliest future occurrence. On a
            # fall-back day that includes either fold today, then tomorrow.
            candidate_days.append(candidate_day + timedelta(days=1))
        elif (
            clock_window_seconds is not None
            and when != "tomorrow" and not when.startswith("next ")
        ):
            # A dated status banner can remain on screen after reset. Never
            # roll that elapsed occurrence into next year.
            instants = local_instants(candidate_day)
            # At New Year a recent Dec 31 banner belongs to the previous
            # year, even though this year's Dec 31 is still in the future.
            try:
                prior_year = candidate_day.replace(year=candidate_day.year - 1)
            except ValueError:
                prior_year = None
            if prior_year is not None:
                elapsed_prior = [instant for instant in local_instants(prior_year)
                                 if 0 <= now - instant <= float(clock_window_seconds)]
                if elapsed_prior:
                    return max(elapsed_prior)
            future = [instant for instant in instants if instant > now]
            if future:
                return min(future)
            elapsed = [instant for instant in instants
                       if 0 <= now - instant <= float(clock_window_seconds)]
            if elapsed:
                return max(elapsed)
            candidate_days = [candidate_day.replace(year=candidate_day.year + 1)]
        elif (
            when != "tomorrow" and not when.startswith("next ")
            and not any(instant > now for instant in local_instants(candidate_day))
        ):
            candidate_days = [candidate_day.replace(year=candidate_day.year + 1)]
        candidates = [
            instant for day in candidate_days for instant in local_instants(day)
            if instant > now
        ]
        return min(candidates) if candidates else None
    except (KeyError, ValueError, OverflowError, OSError):
        return None


@dataclasses.dataclass(frozen=True)
class ClaudeAccountState:
    """What structured state says about one home's account for one model.

    usable is None when no fresh structured evidence exists (the screen is
    then the only, fallback, signal). scope is "account", "model:<family>"
    or "login"; evidence names the source ("api", "token") or what was
    missing when it is unknown.
    """

    usable: Optional[bool]
    blocked_until: Optional[float]
    scope: str
    evidence: str
    observed_at: Optional[float] = None


def evaluate_claude_account_state(
    state: Dict[str, Any], snapshot: Optional[ProviderSnapshot],
    config: Dict[str, Any], home: str, now: float, model: str = "",
    *, home_login_dead: Callable[..., bool], fresh_slot_windows: Callable[..., Any],
    hit_account_id: Callable[..., Any], number: Callable[..., Any],
    model_key: Callable[..., Any],
) -> ClaudeAccountState:
    """Can this home's account serve a session (of this model) now, and until when?"""

    if home and home_login_dead(state, home):
        return ClaudeAccountState(False, None, "login", "token")
    windows = fresh_slot_windows(snapshot, config, home, now)
    if windows is None:
        return ClaudeAccountState(None, None, "", "no-fresh-usage-read")
    slot = hit_account_id(home, snapshot, config) if snapshot is not None else None
    observed = next((number(item.observed_at) for item in (snapshot.accounts if snapshot else ())
                     if item.account_id == slot), None)
    blocked = []
    for name in ("fivehour", "sevenday"):
        window = windows.get(name)
        if (window is not None and window.used_percent >= 100.0
                and number(window.resets_at) is not None and float(window.resets_at) > now):
            blocked.append(float(window.resets_at))
    if blocked:
        return ClaudeAccountState(False, max(blocked), "account", "api", observed)
    family = model_key(model) if model else ""
    scoped = windows.get("scoped:" + family) if family else None
    if (scoped is not None and scoped.used_percent >= 100.0
            and number(scoped.resets_at) is not None and float(scoped.resets_at) > now):
        return ClaudeAccountState(False, float(scoped.resets_at), "model:" + family, "api",
                                  observed)
    if "fivehour" not in windows and "sevenday" not in windows:
        return ClaudeAccountState(None, None, "", "no-account-window", observed)
    return ClaudeAccountState(True, None, "account", "api", observed)
