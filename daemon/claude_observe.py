"""Leaf Claude screen parsing and structured account observation.

The daemon keeps compatibility entry points where its callers patch module globals.
"""

import dataclasses
from datetime import datetime, timedelta
import functools
import os
from pathlib import Path
import shutil
from types import MappingProxyType
import re
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Sequence, Tuple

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


PANE_IDLE_PROMPT_RE = re.compile(r"^\s*[❯›]\s*$")
# Claude's live spinner cycles this whole glyph set, one glyph per frame, and
# its parenthetical may end with the interrupt hint. It always renders at
# column 0, so an indented `· prose` continuation is content, not a spinner.
# This is the one owner of the pattern: the backward TUI status walker and the
# generic busy matcher both read it, so no frame can be busy for one and idle
# for the other.
# The body a live frame renders is DELIBERATELY UNREAD. Claude combines an
# elapsed duration, a token or tool-use report, an arrow, a mode word and the
# interrupt hint freely, and it also renders bodies that carry no live token at
# all (`(compacting)`, `(ctrl+o to expand)`, `(…)`). Requiring one made
# `✻ Thinking… (compacting)` read as an IDLE pane and put a working session one
# step from being resumed onto another account -- the wrong failure. A
# parenthetical of ANYTHING is a body; the label alone carries the claim.
CLAUDE_SPINNER_BODY_PATTERN = r"\([^\n)]*\)"
# The label is bounded ONLY when it stands alone, because then it is the whole
# claim: at most 40 characters including its trailing `…`/`...` (so at most 39
# before it), or a `thinking` label with at most 39 characters on either side
# of the word. Long column-0 prose that merely trails off in `…` is transcript
# text, not a spinner. A PARENTHETICAL BODY LIFTS THE BOUND: with a body the
# label is no longer the whole claim, and a frame whose tool description runs
# long (`· Running the extremely long tool description here… (3s)`) is a live
# frame, not prose -- reading it as idle put a working pane one step from
# resume, the one direction that must never happen. Column-0 prose with a
# parenthetical already reads busy by design, so lifting the bound widens only
# that documented fail-safe residual.
CLAUDE_SPINNER_LABEL_MAX = 40
# The glyph is followed by whitespace and then the label's FIRST character, so
# the guard against a second space is a lookahead: consuming that character
# swallowed the `T` of `Thinking about it` and made a live frame read as idle.
_CLAUDE_SPINNER_LABEL = (
    r"(?![\s(])[^\n(]{0,%d}(?:…|\.\.\.)"
    r"|(?![\s(])[^\n(]{0,%d}\bthinking\b[^\n(]{0,%d}"
) % ((CLAUDE_SPINNER_LABEL_MAX - 1,) * 3)
# The bodied alternative: any label at all, as long as it carries a body.
_CLAUDE_SPINNER_BODIED_LABEL = r"(?![\s(])[^\n(]*"
CLAUDE_SPINNER_PATTERN = (
    # A frame is a glyph at column 0 and then EITHER a bounded label ending in
    # `…` (or a thinking label) with an optional parenthetical, OR any label
    # carrying one.  `✻` also opens a turn summary, which is finished work,
    # never a frame.  No live frame carries that line's `· done <clock>`, so
    # deny it here.
    r"[·✢✳∗✻✽✶*][^\S\n]+(?![^\n]*·[^\S\n]+done[^\S\n]+\d)"
    r"(?:"
    r"(?:" + _CLAUDE_SPINNER_LABEL + r")[^\S\n]*"
    r"(?:" + CLAUDE_SPINNER_BODY_PATTERN + r")?"
    r"|" + _CLAUDE_SPINNER_BODIED_LABEL
    + CLAUDE_SPINNER_BODY_PATTERN +
    r")[^\S\n]*"
)
PANE_BUSY_RE = re.compile(
    r"esc to interrupt|tokens\s*·\s*thought|"
    r"queued follow-up inputs|"
    r"^\s*[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏]|"
    r"(?:tool|command|task)\s+(?:is\s+)?running\b|"
    r"^(?:" + CLAUDE_SPINNER_PATTERN + r")$",
    re.IGNORECASE | re.MULTILINE,
)

CLAUDE_TUI_PROMPT_RE = re.compile(r"^[❯›](?:[ \u00a0].*)?$")
CLAUDE_TUI_QUEUED_MESSAGE_RE = re.compile(
    r"^\s*\d+\s+queued messages?\s*$", re.IGNORECASE,
)
CLAUDE_TUI_SEPARATOR_RE = re.compile(
    r"^─{8,}(?: [^─\r\n]+ ─+)?$"
)
CLAUDE_TUI_TURN_SUMMARY_RE = re.compile(
    r"^\s*✻\s+[^·]+?\s+for\s+[^·]+?\s+·\s+done\s+[^·]+?"
    r"(?:\s+·\s+.+)?\s*$",
    re.IGNORECASE,
)
# The turn-status line Claude renders when a turn FINISHED but background work
# has not. Bundle 199213840 carries `Waiting for`, followed by an optional bold
# background-agent count, an optional ` and` bridge, an optional dynamic
# workflow count and ` to finish` (literal pool occurrence 92832552). It is
# the clock-less sibling of the `· done <clock>` summary -- finished work, never
# a live frame -- so the walker skips it exactly like a turn summary.
_CLAUDE_TUI_WAITING_AGENTS = r"\d+ background agents?"
_CLAUDE_TUI_WAITING_WORKFLOWS = r"\d+ dynamic workflows?"
CLAUDE_TUI_WAITING_FOR_RE = re.compile(
    r"^\s*✻\s+Waiting for (?:%s(?: and %s)?|%s) to finish\s*$"
    % (
        _CLAUDE_TUI_WAITING_AGENTS,
        _CLAUDE_TUI_WAITING_WORKFLOWS,
        _CLAUDE_TUI_WAITING_WORKFLOWS,
    ),
    re.IGNORECASE,
)
CLAUDE_TUI_NEW_TASK_RE = re.compile(
    r"^\s+new task\? /clear to save [0-9.]+[kKmM]? tokens"
    r"(?: · ◎ /goal active \([^)]+\))?\s*$",
    re.IGNORECASE,
)
# The footer's first column is the model/product token: a word character in
# any script. Deny the product and status markers explicitly too, so the
# rule reads as what it is — an Ω-model stays chrome, `·rc` never does.
CLAUDE_TUI_FOOTER_RE = re.compile(
    r"^(?:  (?![●⎿❯›·✻✶✢✳∗✽])[^\W_].* \| ctx: .* \| .+|"
    # The installed statusline-command.sh omits the branch outside a Git
    # worktree. Match its numeric context grammar, not arbitrary draft prose.
    r"  (?![●⎿❯›·✻✶✢✳∗✽])[^\W_][^|\n]* \| ctx: "
    r"(?:\?|[0-9]+(?:\.[0-9]+)?[kKmM]?/[0-9]+(?:\.[0-9]+)?[kKmM]?)"
    r"(?: \([0-9]+%\))?[ \u00a0]*(?:/rc(?: failed)?)?|"
    # Installed Claude2.1.268, disposable Fable plan-mode wall capture0911.
    r"  ⏸ plan mode on \(shift\+tab to cycle\)(?: · ← for agents)?|"
    # Installed Claude2.1.270, owned Fable limit canary %2204.  This is the
    # exact native manual-mode badge; unknown manual-like status text remains
    # transcript content and cannot promote a wall.
    r"  ⏸ manual mode on(?: · (?:\? for shortcuts · )?← for agents)?|"
    r"  ⏵⏵ .+|\s*/rc\s*|\s*⧉[ \u00a0]+\S.*)$",
    re.IGNORECASE | re.UNICODE,
)
CLAUDE_TUI_LOWER_PRIORITY_FOOTER_RE = re.compile(
    r"^  ⚠ /low-priority to continue now at lower priority · uses your weekly limit$"
)
# ANY indented prompt glyph is quoted transcript content: the pane's live
# prompt renders at column zero, so `   ❯ …` and `      › …` are a turn's
# echoed text no matter how deeply the transcript indented it.
CLAUDE_TUI_CONTENT_PREFIX_RE = re.compile(
    r"^(?:\s*●|\s*⎿[ \u00a0]{2,}(?!Tip:)|[^\S\n]+[❯›])",
    re.IGNORECASE,
)
CLAUDE_TUI_UNKNOWN_STATUS_RE = re.compile(r"^\s*[✔✻]\s+")
# The agent panel renders BELOW the footer once the footer's `← for agents`
# badge (`for agents` at bundle offset 200374591) is expanded. Rows are
# two-space indented and led by the captured session glyphs: U+25CF for the
# main session and U+25EF for a background agent. This is chrome ONLY as
# the final block beneath a footer line -- transcript output can never render
# below the footer, which is why the panel is bound to one, not to its shape.
CLAUDE_TUI_AGENT_ROW_RE = re.compile(r"^  [●◯][ \u00a0]+\S.*$")
CLAUDE_TUI_AGENT_PANEL_MAX_ROWS = 16
CLAUDE_TUI_TOOL_OUTPUT_RE = re.compile(
    r"^(?:\s*⎿[ \u00a0]{2,}(?!Tip:)|\s{2,}(?:Ran|Read|Wrote|Edited|"
    r"Searched|Found|Updated|Created|Deleted|Used)\b)",
    re.IGNORECASE,
)
CLAUDE_TUI_SPINNER_RE = re.compile(
    r"^(?:" + CLAUDE_SPINNER_PATTERN + r")$", re.IGNORECASE,
)
# Claude Code 2.1.258 emits `Restart to update` at bundle offsets 71336628
# and 170513194. The local 2.1.260 bundle carries the same suffix at
# 92426719 and 190270003, alongside the closed `Restart to apply` form.
# Claude Code 2.1.260 renders `◎ /goal active (<elapsed>)` as a right-aligned
# status element (bundle 200351708, pool 91715624). Its leading ` · ` separator
# is emitted only when a left neighbour shares the same row, so against the
# right-aligned update notice the two elements collide into one physical line
# with NO separator at all -- exactly what pane %564 captured.
CLAUDE_TUI_GOAL_ACTIVE_CLAUSE = (
    r"(?:[ \u00a0]*◎[ \u00a0]*/goal active \([^)\n]*\))"
)
CLAUDE_TUI_UPDATE_RE = re.compile(
    r"^\s*[✓✔]\s+Update installed"
    r"(?:\s+via\s+[A-Za-z0-9][A-Za-z0-9._-]*)?"
    r"(?:\s+·\s+Restart to (?:apply|update))?"
    + CLAUDE_TUI_GOAL_ACTIVE_CLAUSE + r"?\s*$",
    re.IGNORECASE,
)
# Claude Code 2.1.274's updater can fail after a completed quota-rejected
# turn. The TUI clips this exact product notice at the pane width. It is
# current chrome only when the status walker binds it to the final editor and
# footer below; elsewhere the row remains transcript content.
CLAUDE_TUI_AUTO_UPDATE_FAILED_NOTICE = (
    "✘ Auto-update failed · Try claude doctor or npm i -g "
    "@anthropic-ai/claude-code"
)
CLAUDE_TUI_AUTO_UPDATE_FAILED_CLIP_MINIMUM = (
    "✘ Auto-update failed · Try claude doctor or npm "
)
# A right-aligned goal indicator can collide with the preceding update notice
# without its usual ` · ` separator.  Keep this as a complete, closed product
# row; it is recognized only in the final boxed-editor position below.
CLAUDE_TUI_UPDATE_GOAL_RE = re.compile(
    r"^\s*[✓✔]\s+Update installed"
    r"(?:\s+via\s+[A-Za-z0-9][A-Za-z0-9._-]*)?"
    r"(?:\s+·\s+Restart to (?:apply|update))?"
    + CLAUDE_TUI_GOAL_ACTIVE_CLAUSE + r"\s*$",
    re.IGNORECASE,
)
CLAUDE_TUI_RUNNING_SHELL_RE = re.compile(
    r"^\s*●\s+Running\s+\d+\s+shell\s+commands?…\s*$",
    re.IGNORECASE,
)
CLAUDE_TUI_RUNNING_SCHEDULED_RE = re.compile(
    r"^\s*✻\s+Running scheduled task \([^)]+\)\s*$", re.IGNORECASE,
)
# These are product-owned notices, bounded to strings observed in the live
# captures and in Claude Code's installed bundle. They are chrome only as a
# complete bullet block; a generic `●` remains assistant/tool transcript.
CLAUDE_TUI_GOAL_RATE_LIMITED_RE = re.compile(
    r"^● Goal paused · the request was rate limited · send a message to retry$",
    re.IGNORECASE,
)
CLAUDE_TUI_SYSTEM_NOTICE_RES = (
    re.compile(
        r"^● How is Claude doing this session\? \(optional\)\s+"
        r"1: Bad\s+2: Fine\s+3: Good\s+0: Dismiss$",
        re.IGNORECASE,
    ),
    re.compile(
        r'^● Goal check-in: background work (?:no longer|still) running$',
        re.IGNORECASE,
    ),
    CLAUDE_TUI_GOAL_RATE_LIMITED_RE,
    re.compile(
        r'^● Background command "[^"]+" '
        r'(?:completed|failed|stopped|stream ended)'
        r'(?: \(exit code \d+\))?$',
        re.IGNORECASE,
    ),
    # Claude Code 2.1.260's installed bundle formats these exact monitor
    # outcomes at byte offsets 184824586-184824764. Keep this list closed:
    # accepting a suffix would let assistant prose masquerade as TUI chrome.
    re.compile(
        r'^● Monitor "[^"]+" (?:stream ended|stopped|'
        r'ended without producing output(?: \(exit \d+\))?|'
        r'script failed(?: \(exit \d+\))?)$',
        re.IGNORECASE,
    ),
    # The 13 named reason arms plus default in Claude Code 2.1.260 occupy
    # 198332800-198337900; their constant-pool strings are at
    # 91956440-91959188.  The Artifact-prefixed renderings are closed below;
    # the four `Automatic replies` outputs deliberately remain unrecognized.
    re.compile(
        r"^● Artifact comment monitor for https://claude\.ai/code/artifact/"
        r"[0-9a-f-]+(?:\s+[0-9a-f-]+)* didn't resume: automatic replies are "
        r"turned off in this session\.$",
        re.IGNORECASE,
    ),
    re.compile(
        r"^● Artifact comment monitor for https://claude\.ai/code/artifact/"
        r"[0-9a-f-]+(?:\s+[0-9a-f-]+)* is still off — watching this Artifact "
        r"was stopped earlier in this session\. (?:Open this session and ask|Ask) "
        r"Claude to watch it again; automatic replies resume with the next publish "
        r"after that\.$",
        re.IGNORECASE,
    ),
    re.compile(
        r"^● Artifact comment monitor for https://claude\.ai/code/artifact/"
        r"[0-9a-f-]+(?:\s+[0-9a-f-]+)* didn't resume: this session was in the "
        r"background too long\. (?:Open this session and publish|Publish) the "
        r"Artifact again to turn automatic replies back on\.$",
        re.IGNORECASE,
    ),
    re.compile(
        r"^● Artifact comment monitor for https://claude\.ai/code/artifact/"
        r"[0-9a-f-]+(?:\s+[0-9a-f-]+)* didn't resume: comments aren't available "
        r"in this session\. (?:Open this session and publish|Publish) the Artifact "
        r"again to turn automatic replies back on\.$",
        re.IGNORECASE,
    ),
    re.compile(
        r"^● Artifact comment monitor for https://claude\.ai/code/artifact/"
        r"[0-9a-f-]+(?:\s+[0-9a-f-]+)* didn't resume: only a publisher's earlier "
        r"decision carries across a resume or a handoff, and this account can't "
        r"publish to that Artifact, so it cannot reply to its comments automatically "
        r"from here\.$",
        re.IGNORECASE,
    ),
    re.compile(
        r"^● Artifact comment monitor for https://claude\.ai/code/artifact/"
        r"[0-9a-f-]+(?:\s+[0-9a-f-]+)* didn't resume its automatic replies: this "
        r"session couldn't confirm that no other session of this conversation is "
        r"already replying for it\. If no other session is running, (?:open this "
        r"session and publish the Artifact again|publish the Artifact again here) "
        r"to turn them back on\.$",
        re.IGNORECASE,
    ),
    re.compile(
        r"^● Artifact comment monitor for https://claude\.ai/code/artifact/"
        r"[0-9a-f-]+(?:\s+[0-9a-f-]+)* didn't resume: it couldn't restart in this "
        r"session\. (?:Open this session and publish|Publish) the Artifact again to "
        r"turn automatic replies back on\.$",
        re.IGNORECASE,
    ),
    re.compile(
        r"^● Artifact comment monitor for https://claude\.ai/code/artifact/"
        r"[0-9a-f-]+(?:\s+[0-9a-f-]+)* didn't resume its automatic replies here: "
        r"this conversation is also open in .+?, which may already be replying to "
        r"this [Aa]rtifact's comments\. (?:"
        r"(?:Stop that agent(?: and close the other "
        r"\d+ sessions?)?|Stop it with `claude agents`(?: and close the other \d+ "
        r"sessions?)?|Close (?:that session|those sessions)), then publish the "
        r"[Aa]rtifact again here to (?:turn them back on|move the replies)\."
        r"|Close "
        r"(?:that session|those sessions) and resume again here to move the replies, "
        r"or keep using (?:it|them) there\."
        r")$",
        re.IGNORECASE,
    ),
    re.compile(
        r"^● Artifact comment monitor for https://claude\.ai/code/artifact/"
        r"[0-9a-f-]+(?:\s+[0-9a-f-]+)* didn't resume its automatic replies here: "
        r"they were last turned on from a background agent of this conversation, "
        r"which keeps them while it runs(?: \(see `claude agents`\))?\. If that "
        r"agent has ended, publish the [Aa]rtifact again here to turn them back on\.$",
        re.IGNORECASE,
    ),
    re.compile(
        r"^● Artifact comment monitor for https://claude\.ai/code/artifact/"
        r"[0-9a-f-]+(?:\s+[0-9a-f-]+)* didn't resume: this [Aa]rtifact is in "
        r"another of your organizations\. (?:Run /login and sign in|Sign in) to "
        r"that organization, then (?:open this session and publish it again|publish "
        r"it again here) to turn automatic replies back on\.$",
        re.IGNORECASE,
    ),
    re.compile(
        r"^● Artifact comment monitor for https://claude\.ai/code/artifact/"
        r"[0-9a-f-]+(?:\s+[0-9a-f-]+)* didn't resume: this session can watch at "
        r"most \d+ Artifacts at once\. (?:Open this session, ask|Ask) Claude to "
        r"stop watching one, then publish the Artifact again to turn automatic "
        r"replies back on\.$",
        re.IGNORECASE,
    ),
)
# This notice is an account-boundary failure, not ordinary transcript prose.
# It is deliberately kept out of ``CLAUDE_TUI_SYSTEM_NOTICE_RES``: skipping it
# as harmless chrome would re-promote a preceding wall as current and could
# authorize recovery against an account that has just changed.  The bounded
# block matcher below instead gives it a non-authorizing recognition reason.
CLAUDE_TUI_REMOTE_CONTROL_DISCONNECTED_RE = re.compile(
    r"^● Remote Control disconnected — signed-in claude\.ai account or "
    r"organization changed on this machine — run /remote-control to start a "
    r"session for the current account, or /login to switch back, then "
    r"/remote-control$",
    re.IGNORECASE,
)

CLAUDE_WALL_MODEL_KIND_RE = re.compile(
    # `hit your Fable 5 limit · resets ...` names the essential model with its
    # version; the clock-less `reached your Fable limit.` family (bundle
    # 182498409) names it without one. Both are the same per-model kind, so
    # the version is optional here and nowhere else.
    r"\bfable(?:\s+\d+(?:\.\d+)?)?\s+limit\b", re.IGNORECASE
)

CLAUDE_MONTHLY_SPEND_ADJUST_RE = re.compile(
    r"^\s*(?:❯\s*)?Adjust monthly spend limit:\s*\S+.*$", re.I,
)
CLAUDE_MONTHLY_SPEND_DIALOG_ROWS = (
    ("question", re.compile(
        r"^\s*What do you want to do\?(?:\s{2,}Usage credit balance:\s*\S+)?\s*$", re.I)),
    ("adjust", CLAUDE_MONTHLY_SPEND_ADJUST_RE),
    ("adjust-amount", re.compile(r"^\s*\$\d[\d,]*(?:\.\d{1,2})?\s*$")),
    ("wait", re.compile(r"^\s*(?:❯\s*)?Wait for limit to reset(?:\s{2,}Resets\s.+)?\s*$", re.I)),
    ("hint", re.compile(r"^\s*Press → to raise the limit, or Del to remove it\.\s*$", re.I)),
    ("load-error", re.compile(
        r"^\s*Couldn't load your current spend limit, so it can't be changed right now\."
        r"(?:\s+Try /rate-limit-options again later\.)?\s*$", re.I)),
    ("confirm", re.compile(r"^\s*Enter to confirm · Esc to cancel\s*$", re.I)),
)

CLAUDE_MONTHLY_SPEND_DIALOG_CHROME_RE = re.compile(
    r"^(?:▔{8,}|(?:\d+\s+)?Background (?:task )?updates? waiting while this panel is open)\s*$",
    re.I,
)

CLAUDE_ACTION_MODAL_LINES = {
    "usage-limit-dialog": frozenset(("what do you want to do?",)),
    "resume-picker": frozenset(("resume full session",)),
    "bypass-confirm": frozenset(("keep bypass permissions",)),
    "workspace-trust": frozenset((
        "do you trust the files in this folder?",
        "yes, i trust this folder",
    )),
}

_TERMINAL_SGR_RE = re.compile(r"\x1b\[[0-9;:]*m")

_TERMINAL_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")

_CLAUDE_PROMPT_SUGGESTION_RE = re.compile(
    r"(?P<prompt>(?:\x1b\[[0-9;:]*m)*❯[ \u00a0]?)\x1b\[2m[^\x1b]+\x1b\[(?:0|22)?m *")

class ClaudeWallMatch(NamedTuple):
    """One exact Claude product wall pair in terminal status position."""

    banner: str
    helper: str
    kind: str
    banner_index: int

class ClaudeTuiTail(NamedTuple):
    """The current Claude prompt and the transcript boundary above its chrome."""

    prompt_index: int
    prompt: str
    content_end: int

class ClaudeTuiStatusWalk(NamedTuple):
    """One backwards walk's current status and nearest wall classification."""

    content_index: Optional[int]
    prompt_index: Optional[int]
    prompt: str
    spinner_index: Optional[int]
    background_pending: bool
    submitted_prompt_indices: Tuple[int, ...]
    wall_match: Optional[ClaudeWallMatch]
    wall_is_current: bool
    wall_recognition_reason: Optional[str]

class ClaudeTuiFooterSpan(NamedTuple):
    """One final footer plus its optional expanded agent panel."""

    start: int
    end: int
    background_pending: bool

def _claude_tui_bullet_block_start(
    lines: Sequence[str], cursor: int,
) -> Optional[int]:
    """Find a nearby bullet leader for one bounded rendered notice block."""

    for index in range(cursor, max(-1, cursor - 8), -1):
        line = lines[index]
        if re.match(r"^\s*●\s+", line):
            return index
        if index != cursor and (
            not line.strip()
            or CLAUDE_TUI_PROMPT_RE.fullmatch(line)
            or CLAUDE_TUI_SEPARATOR_RE.fullmatch(line)
            or CLAUDE_TUI_TURN_SUMMARY_RE.fullmatch(line)
        ):
            break
    return None

def _claude_tui_system_notice_start(
    lines: Sequence[str], cursor: int,
    patterns: Sequence[re.Pattern] = CLAUDE_TUI_SYSTEM_NOTICE_RES,
) -> Optional[int]:
    """Return a complete product-notice leader ending at ``cursor``."""

    start = _claude_tui_bullet_block_start(lines, cursor)
    if start is None:
        return None
    normalized = " ".join(
        part.strip().replace("\u00a0", " ")
        for part in lines[start:cursor + 1]
        if part.strip()
    )
    return start if any(
        pattern.fullmatch(normalized)
        for pattern in patterns
    ) else None

def _claude_tui_remote_control_disconnected_start(
    lines: Sequence[str], cursor: int,
) -> Optional[int]:
    """Return the exact account-boundary notice ending at ``cursor``.

    A Remote Control disconnect follows a credential/account change. It is
    evidence that makes any earlier wall non-actionable, rather than cosmetic
    footer chrome. Limit recognition to the complete observed product string
    so an assistant's similarly worded prose remains an evidence miss.
    """

    start = _claude_tui_bullet_block_start(lines, cursor)
    if start is None:
        return None
    normalized = " ".join(
        part.strip().replace("\u00a0", " ")
        for part in lines[start:cursor + 1]
        if part.strip()
    )
    return start if CLAUDE_TUI_REMOTE_CONTROL_DISCONNECTED_RE.fullmatch(
        normalized
    ) else None

def _claude_tui_footer_span(
    lines: Sequence[str], end_index: int,
) -> Optional[ClaudeTuiFooterSpan]:
    """Classify the final footer/agent-panel range exactly once."""

    if end_index < 0:
        return None
    panel_start = end_index + 1
    if CLAUDE_TUI_AGENT_ROW_RE.fullmatch(lines[end_index]):
        panel_start = end_index
        while (
            panel_start > 0
            and CLAUDE_TUI_AGENT_ROW_RE.fullmatch(lines[panel_start - 1])
            and end_index - panel_start + 2 <= CLAUDE_TUI_AGENT_PANEL_MAX_ROWS
        ):
            panel_start -= 1
    cursor = panel_start - 1
    while cursor >= 0 and not lines[cursor].strip():
        cursor -= 1
    footer_count = 0
    while (
        cursor >= 0
        and footer_count < 4
        and (
            CLAUDE_TUI_FOOTER_RE.fullmatch(lines[cursor])
            or CLAUDE_TUI_LOWER_PRIORITY_FOOTER_RE.fullmatch(lines[cursor])
        )
    ):
        footer_count += 1
        cursor -= 1
    if footer_count == 0:
        return None
    return ClaudeTuiFooterSpan(
        cursor + 1,
        end_index,
        any(
            re.match(r"^  ◯[ \u00a0]+", lines[index])
            for index in range(panel_start, end_index + 1)
        ),
    )

def _claude_footer_has_lower_priority_wall(
    lines: Sequence[str], footer_span: Optional[ClaudeTuiFooterSpan],
) -> bool:
    """Whether final product chrome explicitly says this pane remains limited."""

    return bool(
        footer_span is not None
        and any(
            CLAUDE_TUI_LOWER_PRIORITY_FOOTER_RE.fullmatch(lines[index])
            for index in range(footer_span.start, footer_span.end + 1)
        )
        and any(
            CLAUDE_TUI_FOOTER_RE.fullmatch(lines[index])
            for index in range(footer_span.start, footer_span.end + 1)
        )
        and footer_span.start >= 2
        and CLAUDE_TUI_SEPARATOR_RE.fullmatch(lines[footer_span.start - 1])
        and CLAUDE_TUI_PROMPT_RE.fullmatch(lines[footer_span.start - 2])
    )

def _claude_wall_history_reason(
    lines: Sequence[str], wall: Optional[ClaudeWallMatch],
    content_index: Optional[int], spinner_index: Optional[int],
    footer_span: Optional[ClaudeTuiFooterSpan],
) -> Optional[str]:
    """Return one closed positive reason that a valid wall is history."""

    if (
        wall is None
        or content_index is None
        or (
            footer_span is not None
            and footer_span.start <= content_index <= footer_span.end
        )
    ):
        return None
    line = lines[content_index]
    # An unknown product/status rendering after a wall is neither proof of a
    # completed user turn nor trusted chrome.  Preserve it as a grammar miss.
    if CLAUDE_TUI_UNKNOWN_STATUS_RE.match(line):
        return None
    bullet_start = _claude_tui_bullet_block_start(lines, content_index)
    if bullet_start is None and any(
        CLAUDE_TUI_UNKNOWN_STATUS_RE.match(lines[index])
        for index in range(content_index, max(-1, content_index - 8), -1)
    ):
        return None
    if bullet_start is not None:
        line = lines[bullet_start]
    later_turns = [
        index for index in range(wall.banner_index + 1, content_index)
        if CLAUDE_TUI_PROMPT_RE.fullmatch(lines[index])
        and PANE_IDLE_PROMPT_RE.fullmatch(lines[index]) is None
    ]
    if CLAUDE_TUI_TOOL_OUTPUT_RE.match(line):
        return "history:tool-output"
    if re.match(r"^\s*●\s+", line):
        # Product-looking bullets outside the closed notice table are evidence
        # misses, not assistant prose.  Keep ordinary prose eligible for the
        # bounded completed-turn rule below.
        if re.match(
            r'^\s*●\s+(?:Monitor\b|Future product status\b|'
            r'Goal check-in:|Background command\b|Artifact comment monitor\b|'
            r'Automatic replies\b)', line, re.IGNORECASE,
        ):
            return None
        has_prose_continuation = bool(
            bullet_start is not None
            and bullet_start < content_index
        )
        preceding_tool_result = any(
            CLAUDE_TUI_TOOL_OUTPUT_RE.match(lines[index])
            for index in range(wall.banner_index + 1, bullet_start or content_index)
        )
        intervening_unknown = any(
            _claude_tui_row_class(lines[index]) == "unknown"
            for index in range(wall.banner_index + 1, bullet_start or content_index)
        )
        if has_prose_continuation and (
            not intervening_unknown
            and (len(later_turns) == 1 or preceding_tool_result)
        ):
            return "history:assistant-reply"
        # The default arm is deliberately unrecognized.  A new product `●`
        # line must enter the WARN/capture evidence loop, never silently become
        # assistant history.
        return None
    if later_turns:
        return "history:user-turn-output"
    if CLAUDE_TUI_UNKNOWN_STATUS_RE.match(line):
        return None
    return None

def _claude_completed_background_wall_history_reason(
    lines: Sequence[str], wall: Optional[ClaudeWallMatch],
    footer_span: Optional[ClaudeTuiFooterSpan],
) -> Optional[str]:
    """Return later closed transcript evidence after a completed-command wall.

    The completed-command rendering puts a valid wall inside command output,
    rather than at the ordinary final-status position.  It is current only
    until later substantive transcript output proves the session continued.
    Product notices and a completed summary remain chrome: a summary alone can
    describe the command that produced the wall.
    """

    if wall is None:
        return None
    history_reason = None
    cursor = wall.banner_index + 1
    while cursor < len(lines):
        if footer_span is not None and cursor >= footer_span.start:
            break
        line = lines[cursor]
        if (
            CLAUDE_TUI_PROMPT_RE.fullmatch(line)
            and PANE_IDLE_PROMPT_RE.fullmatch(line) is None
        ):
            # A prompt boxed by the final separator is an unsubmitted editor
            # draft, not evidence the monitor wall was resolved.
            if not (
                cursor + 1 < len(lines)
                and CLAUDE_TUI_SEPARATOR_RE.fullmatch(lines[cursor + 1])
            ):
                history_reason = "history:user-turn-output"
        elif CLAUDE_TUI_TOOL_OUTPUT_RE.match(line):
            history_reason = "history:tool-output"
        elif re.match(r"^\s*●\s+", line):
            block_end = cursor
            while (
                block_end + 1 < len(lines)
                and lines[block_end + 1].strip()
                and not re.match(r"^\s*●\s+", lines[block_end + 1])
                and CLAUDE_TUI_PROMPT_RE.fullmatch(lines[block_end + 1]) is None
                and CLAUDE_TUI_TURN_SUMMARY_RE.fullmatch(lines[block_end + 1]) is None
                and CLAUDE_TUI_WAITING_FOR_RE.fullmatch(lines[block_end + 1]) is None
                and CLAUDE_TUI_TIP_RE.fullmatch(lines[block_end + 1]) is None
                and CLAUDE_TUI_UPDATE_RE.fullmatch(lines[block_end + 1]) is None
                and CLAUDE_TUI_SEPARATOR_RE.fullmatch(lines[block_end + 1]) is None
            ):
                block_end += 1
            if _claude_tui_system_notice_start(lines, block_end) is None:
                history_reason = "history:assistant-reply"
            cursor = block_end
        cursor += 1
    return history_reason

def _claude_tui_prompt_continuation_rows(
    lines: Sequence[str], prompt_index: int,
) -> Tuple[str, ...]:
    """Return the bounded indented rows owned by one live prompt.

    The pane capture itself supplies the row budget.  A continuation must be
    adjacent to the column-zero prompt, remain indented with no blank row, and
    not be any independently recognized TUI content/chrome/modal/banner line.
    This is shared by status recognition and draft extraction so both operate
    on the same physical prompt block.
    """

    if not (0 <= prompt_index < len(lines)) or not CLAUDE_TUI_PROMPT_RE.fullmatch(
        lines[prompt_index]
    ):
        return ()
    rows = []
    for index in range(prompt_index + 1, len(lines)):
        line = lines[index]
        if _claude_tui_row_class(line) != "draft-continuation":
            break
        rows.append(line)
    return tuple(rows)

def _claude_tui_row_class(line: str) -> str:
    """Classify one physical row without losing continuation indentation.

    Product rows can acquire the editor's two-cell continuation indentation.
    Match those rows against both their physical and dedented renderings, but
    classify an indented prompt glyph as quoted transcript rather than a live
    prompt. This is the single row-family owner used by the prompt binder and
    the column-zero status walk.
    """

    physical = str(line)
    if not physical.strip():
        return "blank"
    indented = re.match(r"^[ \u00a0]+\S", physical) is not None
    semantic = physical.lstrip(" \u00a0") if indented else physical
    normalized = semantic.strip().casefold()

    if indented and semantic.startswith(("❯", "›")):
        return "quoted-prompt"
    if not indented and CLAUDE_TUI_PROMPT_RE.fullmatch(physical):
        return "prompt"

    def matches(pattern: Any) -> bool:
        return bool(pattern.fullmatch(physical) or pattern.fullmatch(semantic))

    if matches(CLAUDE_TUI_RUNNING_SHELL_RE):
        return "running-shell"
    if matches(CLAUDE_TUI_RUNNING_SCHEDULED_RE):
        return "running-scheduled"
    if matches(CLAUDE_TUI_WAITING_FOR_RE):
        return "background-wait"
    if matches(CLAUDE_TUI_SPINNER_RE):
        return "spinner"
    if _claude_wall_banner_match(semantic) is not None:
        return "wall-banner"
    if any(normalized in required for required in CLAUDE_ACTION_MODAL_LINES.values()):
        return "modal"
    if matches(CLAUDE_TUI_QUEUED_MESSAGE_RE):
        return "queued-message"
    # A wrapped draft row may start with an absolute path (/dir/...); a slash
    # command never has a second slash in its name.
    if semantic.startswith("/") and not (indented and re.match(r"/[^\s/]+/", semantic)):
        return "command"
    if matches(CLAUDE_TUI_TURN_SUMMARY_RE):
        return "turn-summary"
    if matches(CLAUDE_TUI_TIP_RE):
        return "tip"
    if matches(CLAUDE_TUI_UPDATE_RE):
        return "update"
    if matches(CLAUDE_TUI_NEW_TASK_RE):
        return "new-task"
    if matches(CLAUDE_TUI_SEPARATOR_RE):
        return "separator"
    if matches(CLAUDE_TUI_FOOTER_RE):
        return "footer"
    if any(pattern.fullmatch(semantic) for pattern in CLAUDE_TUI_SYSTEM_NOTICE_RES):
        return "system-notice"
    if CLAUDE_TUI_AGENT_ROW_RE.fullmatch(physical) or re.fullmatch(
        r"[●◯][ \u00a0]+\S.*", semantic,
    ):
        return "agent-row"
    if CLAUDE_TUI_TOOL_OUTPUT_RE.match(physical) or re.match(
        r"^(?:⎿[ \u00a0]{2,}(?!Tip:)|(?:Ran|Read|Wrote|Edited|Searched|"
        r"Found|Updated|Created|Deleted|Used)\b)",
        semantic, re.IGNORECASE,
    ):
        return "tool-output"
    if CLAUDE_TUI_CONTENT_PREFIX_RE.match(physical):
        return "content"
    if indented:
        return "draft-continuation"
    return "unknown"

def _claude_submitted_prompt_row(
    lines: Sequence[str], index: int, completed_frame_seen: bool,
) -> bool:
    """One completed user-turn rule shared by the status walk and replay check."""

    line = lines[index]
    return bool(
        completed_frame_seen
        and _claude_tui_row_class(line) == "prompt"
        and PANE_IDLE_PROMPT_RE.fullmatch(line) is None
        and not re.match(r"^❯\s*/", line)
        and not (index + 1 < len(lines)
                 and CLAUDE_TUI_SEPARATOR_RE.fullmatch(lines[index + 1]))
    )

def _claude_submitted_prompt_indices(lines: Sequence[str]) -> Tuple[int, ...]:
    """Apply the status walk's submitted-turn rule across rendered history."""

    completed_frame_seen = False
    submitted = []
    for index in range(len(lines) - 1, -1, -1):
        line = lines[index]
        row_class = _claude_tui_row_class(line)
        if row_class in ("turn-summary", "background-wait"):
            completed_frame_seen = True
        elif _claude_submitted_prompt_row(lines, index, completed_frame_seen):
            submitted.append(index)
    return tuple(submitted)

def walk_claude_tui_status(
    lines: Sequence[str],
    signatures: Sequence[str] = DEFAULT_CLAUDE_WALL_SIGNATURES,
    *, transcript: Optional[Dict[str, Any]] = None, legacy: Any,
) -> ClaudeTuiStatusWalk:
    """Walk backwards past non-turn chrome to the current status content."""

    cursor = len(lines) - 1
    prompt_index = None
    prompt = ""
    spinner_index = None
    background_pending = False
    goal_active = False

    # Footer chrome is valid only as the final block. Once anything other than
    # a footer (or surrounding blank space) is reached, footer-shaped text is
    # transcript content. The cap matches Claude's compact two-line footer
    # while allowing the model, permission, /rc, and session-tag lines.
    while cursor >= 0 and not lines[cursor].strip():
        cursor -= 1
    footer_span = _claude_tui_footer_span(lines, cursor)
    if footer_span is not None:
        # Every downstream classifier receives this same range, so display
        # chrome can never be reinterpreted as transcript content.
        background_pending = footer_span.background_pending
        cursor = footer_span.start - 1
    else:
        spend_dialog_start = legacy._claude_monthly_spend_dialog_start(lines[:cursor + 1])
        if spend_dialog_start is not None:
            cursor = spend_dialog_start - 1

    content_index = None
    completed_frame_seen = False
    submitted_prompt_indices: List[int] = []
    while cursor >= 0:
        line = lines[cursor]
        row_class = _claude_tui_row_class(line)
        if not line.strip():
            cursor -= 1
            continue
        # Standalone goal chrome occupies the row immediately above the final
        # boxed editor. It is background ownership, not assistant progress or
        # permission to act on a wall reported by a nested agent. Bind it to
        # the final footer so quoted goal text and editor drafts stay content.
        if (
            footer_span is not None
            and prompt_index == cursor + 2
            and footer_span.start == cursor + 4 + len(
                _claude_tui_prompt_continuation_rows(lines, prompt_index)
            )
            and CLAUDE_TUI_SEPARATOR_RE.fullmatch(lines[cursor + 1])
            and CLAUDE_TUI_SEPARATOR_RE.fullmatch(lines[footer_span.start - 1])
            and (
                re.fullmatch(CLAUDE_TUI_GOAL_ACTIVE_CLAUSE + r"[ \u00a0]*", line)
                or CLAUDE_TUI_UPDATE_GOAL_RE.fullmatch(line)
                or (
                    _claude_tui_auto_update_failed_notice(line)[1]
                    and _claude_tui_auto_update_failed_is_final_chrome(
                        lines, cursor, prompt_index, prompt, footer_span,
                    )
                )
            )
        ):
            goal_active = True
            background_pending = True
            content_index = cursor
            break
        # The right-aligned plain `new task` hint is footer chrome even
        # beside a wrapped bullet; it cannot become the bullet's last line.
        # When its closed optional goal clause is present in the final boxed
        # editor position, it has the same background-ownership meaning as a
        # standalone or update-joined goal row.  It must be noticed before
        # the ordinary hint skip; otherwise a real active goal looks idle.
        if row_class == "new-task":
            if (
                footer_span is not None
                and prompt_index == cursor + 2
                and PANE_IDLE_PROMPT_RE.fullmatch(prompt) is not None
                and footer_span.start == cursor + 4 + len(
                    _claude_tui_prompt_continuation_rows(lines, prompt_index)
                )
                and CLAUDE_TUI_SEPARATOR_RE.fullmatch(lines[cursor + 1])
                and CLAUDE_TUI_SEPARATOR_RE.fullmatch(
                    lines[footer_span.start - 1]
                )
                and re.search(
                    CLAUDE_TUI_GOAL_ACTIVE_CLAUSE + r"[ \u00a0]*$", line,
                )
            ):
                goal_active = True
                background_pending = True
                content_index = cursor
                break
            cursor -= 1
            continue
        focus_hint_start = _claude_tui_focus_hint_block_start(lines, cursor)
        if focus_hint_start is not None:
            # The focus hint owns the preceding animation/TIP block, but the
            # animation itself remains a live spinner.  Do not skip it while
            # peeling cosmetic chrome or a busy pane could look idle.
            spinner_rows = [
                index for index in range(focus_hint_start, cursor + 1)
                if _claude_tui_row_class(lines[index]) == "spinner"
            ]
            if spinner_rows:
                spinner_index = spinner_rows[-1]
            cursor = focus_hint_start - 1
            continue
        tip_start = _claude_tui_tip_block_start(lines, cursor)
        if tip_start is not None:
            cursor = tip_start - 1
            continue
        if row_class == "running-shell":
            spinner_index = cursor
            content_index = cursor
            break
        notice_start = _claude_tui_system_notice_start(lines, cursor)
        if notice_start is not None:
            cursor = notice_start - 1
            continue
        if re.match(r"^[ \u00a0]+\S", line):
            prompt_candidate = cursor
            while (
                prompt_candidate >= 0
                and re.match(r"^[ \u00a0]+\S", lines[prompt_candidate])
            ):
                prompt_candidate -= 1
            continuation_rows = _claude_tui_prompt_continuation_rows(
                lines, prompt_candidate,
            )
            if (
                prompt_candidate < cursor
                and prompt_candidate >= 0
                and prompt_candidate + len(continuation_rows) == cursor
            ):
                prompt_index = prompt_candidate
                prompt = lines[prompt_candidate] + "".join(
                    row.lstrip(" \u00a0") for row in continuation_rows
                )
                cursor = prompt_candidate - 1
                continue
        # Bind the exact updater to the final editor before a nearby survey
        # bullet can absorb its right-aligned indentation as transcript text.
        if (
            row_class == "update"
            and footer_span is not None
            and prompt_index == cursor + 2
            and PANE_IDLE_PROMPT_RE.fullmatch(prompt) is not None
            and footer_span.start == cursor + 4
            and CLAUDE_TUI_SEPARATOR_RE.fullmatch(lines[cursor + 1])
            and CLAUDE_TUI_SEPARATOR_RE.fullmatch(lines[footer_span.start - 1])
        ):
            cursor -= 1
            continue
        if _claude_tui_auto_update_failed_is_final_chrome(
            lines, cursor, prompt_index, prompt, footer_span,
        ):
            cursor -= 1
            continue
        # Transcript bullets and tool output win over all chrome-shaped text.
        if row_class in ("quoted-prompt", "content", "tool-output"):
            content_index = cursor
            break
        if re.match(r"^[ \u00a0]{2,}\S", line):
            bullet_start = _claude_tui_bullet_block_start(lines, cursor)
            if bullet_start is not None:
                content_index = cursor
                break
        if row_class == "prompt":
            if prompt_index is None:
                prompt_index = cursor
                prompt = line
            if _claude_submitted_prompt_row(lines, cursor, completed_frame_seen):
                submitted_prompt_indices.append(cursor)
            cursor -= 1
            continue
        if row_class == "background-wait":
            # This is chrome, not a spinner frame, so a wall immediately
            # behind it remains current. Its background work is nevertheless
            # in flight and must block every unattended resume/nudge gate.
            background_pending = True
            completed_frame_seen = True
            cursor -= 1
            continue
        if row_class == "spinner":
            spinner_index = cursor
            content_index = cursor
            break
        if row_class == "running-scheduled":
            if completed_frame_seen:
                cursor -= 1
                continue
            if not re.match(r"^[ \u00a0]+\S", line):
                spinner_index = cursor
                content_index = cursor
                break
        if row_class == "turn-summary":
            completed_frame_seen = True
            cursor -= 1
            continue
        if row_class in ("update", "separator"):
            cursor -= 1
            continue
        content_index = cursor
        break

    current_wall = (
        legacy._claude_wall_pair_before_helper(lines, content_index, signatures)
        if content_index is not None and spinner_index is None else None
    )
    if (
        current_wall is None
        and content_index is not None
        and spinner_index is None
    ):
        # The clock-less family renders its banner as the last content line
        # with no helper beneath it, so the current status IS the banner.
        current_wall = legacy._claude_self_contained_wall_at(
            lines, content_index, signatures,
        )
    nearest_wall = legacy._claude_nearest_wall_pair(lines, signatures)
    completed_background_wall = legacy._claude_completed_background_wall(lines, signatures)
    prompt_wall = current_wall or completed_background_wall or nearest_wall
    later_submitted_prompt = bool(
        prompt_wall is not None
        and any(
            index > prompt_wall.banner_index
            for index in submitted_prompt_indices
        )
    )
    if current_wall is not None and later_submitted_prompt:
        current_wall = None
    completed_background_history_reason = (
        _claude_completed_background_wall_history_reason(
            lines, completed_background_wall, footer_span,
        )
    )
    if (
        current_wall is None
        and completed_background_wall is not None
        and spinner_index is None
        and prompt_index is not None
        and completed_background_history_reason is None
        and not later_submitted_prompt
    ):
        # Background/status chrome can continue after this product-owned wall.
        # The wall remains current only while it is the last substantive output.
        # This is the closed 2.1.260 rendering captured on pane %716, not a
        # generic one-line wall allowance.
        current_wall = completed_background_wall
    if current_wall is None and _claude_footer_has_lower_priority_wall(
        lines, footer_span,
    ):
        # This is final physical Claude chrome, not a quoted transcript helper.
        # Reuse a monitor-result banner only while it is still current; a later
        # footer alone proves a live limit but carries no old reset/kind claim.
        if (
            completed_background_wall is not None
            and completed_background_history_reason is None
            and not later_submitted_prompt
        ):
            current_wall = completed_background_wall
        else:
            current_wall = ClaudeWallMatch(
                "Claude lower-priority limit active",
                "/low-priority to continue now at lower priority · uses your weekly limit",
                "session", -1,
            )
    wall_match = current_wall or nearest_wall or completed_background_wall
    account_boundary_notice = (
        wall_match is not None and content_index is not None
        and _claude_tui_remote_control_disconnected_start(lines, content_index) is not None
    )
    # A final goal badge is retained work ownership, not evidence that a
    # nearby quota surface is historical.  Its protected children/readiness
    # are checked independently before any same-PID handoff or nudge.  Do
    # retain the old history and live-work exclusions: neither a completed
    # turn nor a still-running goal may turn an earlier wall actionable.
    goal_wall_leader = (
        _claude_tui_bullet_block_start(lines, nearest_wall.banner_index - 1)
        if nearest_wall is not None and nearest_wall.banner_index > 0 else None
    )
    nested_agent_wall = bool(
        goal_wall_leader is not None
        and re.match(r'^\s*● Agent "[^\"]+" failed:', lines[goal_wall_leader])
    )
    goal_paused_rows = set()
    if goal_active and nearest_wall is not None:
        for end in range(nearest_wall.banner_index + 1, content_index or 0):
            start = _claude_tui_system_notice_start(
                lines, end, (CLAUDE_TUI_GOAL_RATE_LIMITED_RE,),
            )
            if start is not None and start > nearest_wall.banner_index:
                goal_paused_rows.update(range(start, end + 1))
    goal_wall_is_current = bool(
        goal_active
        and nearest_wall is not None
        and not nested_agent_wall
        and not (footer_span is not None and any(
            re.search(r"\b\d+ monitors?\b", line)
            for line in lines[footer_span.start:footer_span.end + 1]
        ))
        and spinner_index is None
        and PANE_IDLE_PROMPT_RE.fullmatch(prompt) is not None
        and footer_span is not None and not footer_span.background_pending
        and not later_submitted_prompt
        and _claude_wall_history_reason(
            lines, nearest_wall, content_index, spinner_index, footer_span,
        ) is None
        and all(
            lines[index].strip() == nearest_wall.helper.strip()
            or _claude_tui_row_class(lines[index]) in (
                "blank", "turn-summary", "update", "separator",
            )
            or index in goal_paused_rows
            for index in range(nearest_wall.banner_index + 1, content_index or 0)
        )
    )
    # A resumed goal may render new chrome after the wall. The exact session's
    # last synthetic model turn is stronger evidence than those passive rows,
    # provided the editor is empty and no tool/child is running. A later user
    # turn or real answer makes the same banner history again.
    transcript_wall_at = legacy.number((transcript or {}).get("wallAt"))
    if (
        goal_active and nearest_wall is not None and not nested_agent_wall
        and not (footer_span is not None and any(
            re.search(r"\b\d+ monitors?\b", line)
            for line in lines[footer_span.start:footer_span.end + 1]
        ))
        and transcript_wall_at is not None
        and (transcript or {}).get("wallModel") == "<synthetic>"
        and canonical_banner_text(str((transcript or {}).get("wallStatus") or ""))
            == canonical_banner_text(nearest_wall.banner)
        and not (transcript or {}).get("progress")
        and not (transcript or {}).get("postWallRealAssistantRecord")
        and not (transcript or {}).get("postWallUserRecord")
        and (legacy.number((transcript or {}).get("latestUserAt")) or 0) <= transcript_wall_at
        and spinner_index is None and PANE_IDLE_PROMPT_RE.fullmatch(prompt) is not None
        and footer_span is not None and not footer_span.background_pending
        and not later_submitted_prompt
        and not any(
            _claude_tui_row_class(line) in (
                "spinner", "background-wait", "running-scheduled", "tool-output",
            )
            for line in lines[nearest_wall.banner_index + 1:footer_span.start]
        )
    ):
        goal_wall_is_current = True
    if goal_active:
        # The pre-existing current-wall calculation does not know whether the
        # final goal badge has a live background row above it.  Re-evaluate it
        # through the goal-specific guard so a monitor/child keeps the pane
        # out of recovery, while an otherwise idle goal can retain its exact
        # quota wall for the separately guarded same-PID path.
        current_wall = nearest_wall if goal_wall_is_current else None
    if account_boundary_notice:
        current_wall = None
    recognition_reason = (
        "blocked:goal-active" if goal_active and wall_match is not None and not goal_wall_is_current else
        "blocked:remote-control-disconnected" if account_boundary_notice else
        "current" if current_wall is not None else
        completed_background_history_reason
        or ("history:user-turn-output" if later_submitted_prompt else None)
        or _claude_wall_history_reason(
            lines, wall_match, content_index, spinner_index, footer_span,
        )
    )
    return ClaudeTuiStatusWalk(
        content_index, prompt_index, prompt, spinner_index, background_pending,
        _claude_submitted_prompt_indices(lines), wall_match, current_wall is not None,
        recognition_reason,
    )

def _claude_tui_auto_update_failed_notice(
    line: str,
) -> Tuple[str, bool]:
    """Split the one closed updater row from its optional final goal badge."""

    notice = str(line or "").strip()
    goal = re.search(CLAUDE_TUI_GOAL_ACTIVE_CLAUSE + r"\s*$", notice)
    if goal is None:
        return notice, False
    return notice[:goal.start()].rstrip(), True

def _claude_tui_auto_update_failed_is_final_chrome(
    lines: Sequence[str], index: int, prompt_index: Optional[int], prompt: str,
    footer_span: Optional[ClaudeTuiFooterSpan], owned_draft: str = "",
) -> bool:
    """Recognize the updater failure only in its final native editor frame.

    The optional draft is supplied only by the action authorizer between its
    own text send and Enter. Its separate exact-payload predicate remains the
    authority to submit that draft.
    """

    notice, _goal_active = _claude_tui_auto_update_failed_notice(
        lines[index] if 0 <= index < len(lines) else ""
    )
    # Native rendering clips this one verified product notice at its current
    # pane width.  Accept only an ellipsized prefix of the complete literal,
    # after the shortest observed native prefix (`npm `); unknown/quoted text
    # is never normalized or stripped into chrome.
    native_notice = (
        notice == CLAUDE_TUI_AUTO_UPDATE_FAILED_NOTICE
        or (
            notice.endswith("…")
            and len(notice) > len(CLAUDE_TUI_AUTO_UPDATE_FAILED_CLIP_MINIMUM)
            and notice[:-1].startswith(CLAUDE_TUI_AUTO_UPDATE_FAILED_CLIP_MINIMUM)
            and notice[:-1] != CLAUDE_TUI_AUTO_UPDATE_FAILED_NOTICE
            and CLAUDE_TUI_AUTO_UPDATE_FAILED_NOTICE.startswith(notice[:-1])
        )
    )
    return bool(
        0 <= index < len(lines)
        and native_notice
        and footer_span is not None
        and prompt_index == index + 2
        and (
            PANE_IDLE_PROMPT_RE.fullmatch(prompt) is not None
            or bool(owned_draft) and re.fullmatch(
                r"\s*[❯›][ \u00a0]?" + re.escape(owned_draft) + r"\s*", prompt,
            ) is not None
        )
        and index + 1 < len(lines)
        and CLAUDE_TUI_SEPARATOR_RE.fullmatch(lines[index + 1])
        and footer_span.start == index + 4
        and footer_span.start - 1 < len(lines)
        and CLAUDE_TUI_SEPARATOR_RE.fullmatch(lines[footer_span.start - 1])
    )

def _claude_wall_banner_match(
    text: str,
    signatures: Sequence[str] = DEFAULT_CLAUDE_WALL_SIGNATURES,
) -> Optional[Tuple[str, str]]:
    """Find one exact product wall line in keepalive/control output."""

    for raw_line in str(text or "").splitlines():
        banner = _claude_wall_line(raw_line)
        if not banner:
            continue
        if not any(
            _claude_wall_signature_re(signature).fullmatch(banner)
            for signature in signatures
        ):
            continue
        lowered = banner.lower()
        # A model-scoped wall names the essential model; the pane is blocked
        # exactly as hard as any other wall, so it takes the same latch.
        kind = (
            "session" if "session limit" in lowered else
            "fable" if CLAUDE_WALL_MODEL_KIND_RE.search(lowered) else
            "usage"
        )
        return banner, kind
    return None

def _claude_monthly_spend_dialog_start(lines: Sequence[str]) -> Optional[int]:
    """Return where a complete, final monthly-spend dialog begins, else None.

    The dialog is overlay chrome under the current wall, never content: the
    status walk peels it so the banner above stays the current wall, and the
    wall mover dismisses it with Esc before moving the session.
    """

    cursor = len(lines) - 1
    while cursor >= 0 and not lines[cursor].strip():
        cursor -= 1
    seen: set = set()
    start = None
    index = cursor
    while index >= 0 and cursor - index <= 14:
        line = lines[index]
        if line.strip():
            name = next((key for key, pattern in CLAUDE_MONTHLY_SPEND_DIALOG_ROWS
                         if pattern.fullmatch(line)), None)
            if name == "adjust-amount" and not (
                index > 0 and CLAUDE_MONTHLY_SPEND_ADJUST_RE.fullmatch(lines[index - 1])
            ):
                break
            if name is None:
                if CLAUDE_MONTHLY_SPEND_DIALOG_CHROME_RE.fullmatch(line.strip()):
                    start = index
                    index -= 1
                    continue
                break
            if index == cursor and name != "confirm":
                return None
            seen.add(name)
            start = index
        index -= 1
    if not {"question", "adjust", "wait", "confirm"} <= seen:
        return None
    return start

def _claude_monthly_spend_dialog_token(capture: str) -> Tuple[str, ...]:
    """Exact dialog rows, for the action owner's pre/final capture comparison."""

    lines = capture.splitlines()[-CLAUDE_WALL_CAPTURE_LINES:]
    start = _claude_monthly_spend_dialog_start(lines)
    if start is None:
        return ()
    return tuple(line.rstrip() for line in lines[start:] if line.strip())

def claude_usage_limit_dialog_options(capture: str) -> Dict[str, str]:
    """Return the rendered numbers for Claude's safe dialog choices.

    Claude has changed both the number of choices and their order.  Numbers
    therefore remain presentation details: only the reviewed choice text is
    authority, and the two costly escape hatches are recorded but never used.
    """

    options: Dict[str, str] = {}
    rows = capture.splitlines()[-CLAUDE_WALL_CAPTURE_LINES:]
    for position, raw_line in enumerate(rows):
        line = _claude_wall_line(raw_line).casefold()
        match = re.match(r"^(?:❯\s*)?(\d+)\.\s+(.+?)\s*$", line)
        if match is None:
            continue
        number_text, choice = match.groups()
        # A narrow pane wraps a choice at exactly the column of its text.
        lead = re.match(r"^\s*(?:❯\s*)?\d+\.\s+", raw_line)
        for wrapped in rows[position + 1:position + 3] if lead else ():
            if not wrapped.strip() or len(wrapped) - len(wrapped.lstrip()) != lead.end():
                break
            choice += " " + wrapped.strip().casefold()
        if "stop and wait" in choice and "reset" in choice:
            options["stop"] = number_text
        elif "wait here" in choice and "continue automatically" in choice:
            options["wait"] = number_text
        elif choice.replace("’", "'") == "don't continue automatically":
            options["cancel-auto"] = number_text
        elif "lower priority" in choice:
            options["lower-priority"] = number_text
        elif "usage credits" in choice:
            options["usage-credits"] = number_text
    return options

def match_claude_usage_limit_dialog(
    capture: str,
    signatures: Sequence[str] = DEFAULT_CLAUDE_WALL_SIGNATURES,
    *, legacy: Any,
) -> Optional[ClaudeWallMatch]:
    """Recognize a current Claude choice dialog without changing its limit kind."""

    lines = capture.splitlines()[-CLAUDE_WALL_CAPTURE_LINES:]
    normalized = "\n".join(_claude_wall_line(line).casefold() for line in lines)
    options = claude_usage_limit_dialog_options(capture)
    complete_dialog = normalized.rstrip().endswith("enter to confirm · esc to cancel")
    # Claude also renders the modal with automatic waiting already enabled.
    # Its second choice disables waiting; it must never alias the safe wait
    # action. Only a final, complete modal grants this variant wall authority.
    wait_toggle_dialog = bool(
        all(options.get(key) for key in ("stop", "cancel-auto", "lower-priority", "usage-credits"))
        and complete_dialog
    )
    if not (
        "what do you want to do?" in normalized
        and complete_dialog
        and (options.get("wait") or wait_toggle_dialog)
    ):
        return None
    modal_anchor = max(
        (
            index for index, line in enumerate(lines)
            if _claude_wall_line(line).casefold() == "what do you want to do?"
        ),
        default=-1,
    )
    # The current banner can be separated from its modal by current status
    # chrome (spinner, separator, or helper).  Walk backward from that modal,
    # rather than forward from scrollback, and keep the nearest valid span.
    for end in range(modal_anchor, 0, -1):
        for index in range(end - 1, max(-1, end - 4), -1):
            banner_text = legacy._claude_wall_banner_span(lines, index, end)
            banner_match = _claude_wall_banner_match(banner_text or "", signatures)
            if banner_match is None:
                continue
            banner, banner_kind = banner_match
            if banner_kind in ("session", "usage", "fable"):
                return ClaudeWallMatch(
                    banner, "", legacy._claude_usage_limit_dialog_kind(banner_kind), index,
                )
    # Live 22-25 Nov 2026: Claude can open this menu with no banner at all. Its
    # own Stop/Wait choices name the limit; accept it only when nothing but the
    # modal's top rule sits between the last finished turn and the modal.
    if options.get("stop") and (options.get("wait") or wait_toggle_dialog):
        above = [line for line in lines[:modal_anchor] if line.strip()]
        rule = above[-1].strip() if above else ""
        if rule and set(rule) <= {"\u2594", "\u2500"}:
            return ClaudeWallMatch(
                "What do you want to do?", "",
                legacy._claude_usage_limit_dialog_kind("usage"), modal_anchor,
            )
    return None

def _claude_usage_limit_dialog_has_active_background(
    capture: str, dialog: Optional[ClaudeWallMatch],
) -> bool:
    """Bind a background wait to the current dialog, never scrollback.

    A current wait can sit either immediately before the matched banner or in
    the short current span from that banner to its modal anchor. The dialog
    matcher already binds that span to at most three rows, so neither check can
    borrow a waiting row from older transcript content.
    """

    if dialog is None:
        return False
    lines = capture.splitlines()[-CLAUDE_WALL_CAPTURE_LINES:]
    cursor = int(dialog.banner_index) - 1
    while cursor >= 0 and not lines[cursor].strip():
        cursor -= 1
    if (
        cursor >= 0
        and CLAUDE_TUI_WAITING_FOR_RE.fullmatch(lines[cursor])
    ):
        return True
    modal_anchor = next(
        (
            index for index in range(int(dialog.banner_index) + 1, len(lines))
            if _claude_wall_line(lines[index]).casefold() == "what do you want to do?"
        ),
        -1,
    )
    return bool(
        modal_anchor > int(dialog.banner_index)
        and any(
            CLAUDE_TUI_WAITING_FOR_RE.fullmatch(line)
            for line in lines[int(dialog.banner_index) + 1:modal_anchor]
        )
    )

class _ClaudeOwnedDraftPayload(str):
    """Logical draft text whose peer equality also pins physical row bytes."""

    def __new__(
        cls, value: str, physical_token: str, complete: bool,
    ) -> "_ClaudeOwnedDraftPayload":
        item = str.__new__(cls, value)
        item.physical_token = physical_token
        item.complete = complete
        return item

    def __eq__(self, other: object) -> bool:
        if isinstance(other, _ClaudeOwnedDraftPayload):
            return bool(
                str.__eq__(self, other)
                and self.physical_token == other.physical_token
                and self.complete == other.complete
            )
        return bool(self.complete and str.__eq__(self, other))

    def __ne__(self, other: object) -> bool:
        return not self.__eq__(other)

    __hash__ = None

def _claude_owned_draft_payload(capture: str, expected_text: str) -> str:
    """Extract one logical prompt payload without collapsing its text bytes.

    The only display normalization is removal of the prompt glyph's one
    separator cell and the indentation tmux adds to a wrapped continuation.
    A boundary contributes one soft space exactly when the expected payload
    has a space at that offset; otherwise it is a literal join. Every bound
    row is consumed, making matching linear and refusing trailing draft rows.
    Peer equality also compares the raw physical prompt block joined by a
    fixed separator, so authorization cannot accept a rewrapped final capture.
    """

    expected = str(expected_text)
    if not expected:
        return ""
    lines = capture.splitlines()[-min(8192, max(
        CLAUDE_WALL_CAPTURE_LINES, len(expected) // 16 + 20,
    )):]
    prompt_index = next(
        (
            index for index in range(len(lines) - 1, -1, -1)
            if CLAUDE_TUI_PROMPT_RE.fullmatch(lines[index])
        ),
        None,
    )
    if prompt_index is None:
        return ""
    first = lines[prompt_index][1:]
    if first.startswith((" ", "\u00a0")):
        first = first[1:]
    bound_rows = _claude_tui_prompt_continuation_rows(lines, prompt_index)
    physical_token = "\x1e".join((lines[prompt_index],) + bound_rows)
    logical = first
    for line in bound_rows:
        continuation = line.lstrip(" \u00a0")
        separator = (
            " " if len(logical) < len(expected) and expected[len(logical)] == " "
            else ""
        )
        logical += separator + continuation
    block_end = prompt_index + 1 + len(bound_rows)
    terminal_class = (
        _claude_tui_row_class(lines[block_end])
        if block_end < len(lines) and lines[block_end].strip()
        else "blank"
    )
    complete = terminal_class in {
        "blank", "turn-summary", "system-notice", "tip", "update",
        "new-task", "separator", "footer",
    }
    return _ClaudeOwnedDraftPayload(logical, physical_token, complete)

def _claude_owned_draft_matches(
    capture: str, expected_text: str, *, allow_placeholder: bool = False,
) -> bool:
    """Accept only the exact draft inserted by our immediately prior action.

    Claude wraps editor text across physical rows.  Join only the rows needed
    to reconstruct the expected one-line text, stopping before footer chrome;
    any extra draft content fails closed.
    """

    expected = str(expected_text)
    if not expected:
        return False
    # The styled capture distinguishes a real editor value from Claude's dim
    # suggestion. Keep the plain payload parser as the sole text matcher.
    prompt = next((line for line in reversed(capture.splitlines()) if "❯" in line), "")
    if re.search(r"\x1b\[2m", prompt.split("❯", 1)[-1]):
        return False
    plain = re.sub(r"\x1b\[[0-9;]*m", "", capture)
    payload = _claude_owned_draft_payload(plain, expected)
    if payload == expected:
        return True
    token = re.fullmatch(r"\[Pasted text(?: #\d+(?: \+(\d+) lines)?)?\]", str(payload)) \
        if allow_placeholder and getattr(payload, "complete", False) else None
    if token is None:
        return False
    if token.group(1) is None:
        # A bare token carries no content: ownership rests on the reservation.
        return True
    # Claude's "+M lines" is the pasted text's newline count (measured 2026-10-01:
    # 5 newlines -> "+5 lines", 12 -> "+12 lines"); another block's count is not ours.
    normalized = expected.replace("\r\n", "\n").replace("\r", "\n")
    return int(token.group(1)) in {normalized.count("\n"), normalized.rstrip("\n").count("\n")}

def _claude_capture_text(escaped: str, *, drop_suggestion: bool = False) -> str:
    """Plain text of a `capture-pane -e` capture, as `capture-pane` prints it.

    With drop_suggestion, the current editor row loses Claude's dim prompt
    suggestion, which is not text the user typed.
    """

    lines = escaped.split("\n")
    if drop_suggestion:
        for index in range(len(lines) - 1, -1, -1):
            text = _TERMINAL_SGR_RE.sub("", _TERMINAL_OSC_RE.sub("", lines[index]))
            if text.startswith("❯"):
                found = _CLAUDE_PROMPT_SUGGESTION_RE.fullmatch(lines[index])
                if found is not None:
                    lines[index] = found.group("prompt")
                break
    text = _TERMINAL_SGR_RE.sub("", _TERMINAL_OSC_RE.sub("", "\n".join(lines)))
    return "\n".join(line.rstrip(" ") for line in text.split("\n"))

def _claude_inplace_draft(capture: str) -> Optional[str]:
    """Read the boxed, unsent editor even when a wall footer follows it."""

    lines = capture.splitlines()[-CLAUDE_WALL_CAPTURE_LINES:]
    for index in range(len(lines) - 2, 0, -1):
        if (not CLAUDE_TUI_PROMPT_RE.fullmatch(lines[index]) or
                not CLAUDE_TUI_SEPARATOR_RE.fullmatch(lines[index - 1])):
            continue
        rows = _claude_tui_prompt_continuation_rows(lines, index)
        after = index + 1 + len(rows)
        if after >= len(lines) or not CLAUDE_TUI_SEPARATOR_RE.fullmatch(lines[after]):
            continue
        if rows:
            return None  # Exact soft wrap vs hard newline is not observable here.
        return lines[index][2:] if len(lines[index]) > 1 else ""
    return None


def _freeze_claude_scan_value(value: Any) -> Any:
    """Keep a scan's process facts independent of caller-owned dictionaries."""

    if isinstance(value, dict):
        return MappingProxyType({key: _freeze_claude_scan_value(item)
                                 for key, item in value.items()})
    if isinstance(value, list):
        return _FrozenClaudeScanList(tuple(_freeze_claude_scan_value(item) for item in value))
    if isinstance(value, set):
        return frozenset(_freeze_claude_scan_value(item) for item in value)
    if isinstance(value, tuple):
        return tuple(_freeze_claude_scan_value(item) for item in value)
    return value


def _thaw_claude_scan_value(value: Any) -> Any:
    if isinstance(value, MappingProxyType):
        return {key: _thaw_claude_scan_value(item) for key, item in value.items()}
    if isinstance(value, _FrozenClaudeScanList):
        return [_thaw_claude_scan_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_thaw_claude_scan_value(item) for item in value)
    if isinstance(value, frozenset):
        return {_thaw_claude_scan_value(item) for item in value}
    return value


@dataclasses.dataclass(frozen=True)
class _FrozenClaudeScanList:
    items: Tuple[Any, ...]

    def __iter__(self):
        return iter(self.items)


@dataclasses.dataclass(frozen=True)
class ClaudeScanPaneReceipt:
    fields: Tuple[str, ...]
    listed: bool
    info: Any = None
    capture: Optional[Tuple[int, str, str]] = None


@dataclasses.dataclass(frozen=True)
class ClaudeScanReceipt:
    listing: Tuple[int, str, str]
    inventory: Any
    panes: Tuple[ClaudeScanPaneReceipt, ...]


def observe_claude_pane_scan(
    inventory_source: Optional[Callable[[], Dict[str, Dict[str, Any]]]],
    config: Optional[Dict[str, Any]],
    *, legacy: Any,
) -> ClaudeScanReceipt:
    """Observe tmux and process facts without writing the daemon state."""

    # Resolve daemon entry points at invocation time so existing patches work.
    run_command = legacy.run_command
    tmux_argv_scan_claude_panes = legacy.tmux_argv_scan_claude_panes
    _resume_subject = legacy._resume_subject
    _resume_subject_matches = legacy._resume_subject_matches
    _pane_claude_info = legacy._pane_claude_info
    DEFAULT_CLAUDE_WRAPPER_PROGRAM = legacy.DEFAULT_CLAUDE_WRAPPER_PROGRAM
    _same_realpath = legacy._same_realpath
    _ordinary_bash_foreground_receipt_info = legacy._ordinary_bash_foreground_receipt_info
    tmux_argv_capture_pane = legacy.tmux_argv_capture_pane
    _claude_capture_without_suggestion = legacy._claude_capture_without_suggestion
    capture_lines = legacy.CLAUDE_WALL_CAPTURE_LINES

    listing = run_command(tmux_argv_scan_claude_panes(), timeout=10)
    code, stdout, _ = listing
    if code != 0:
        return ClaudeScanReceipt(listing, MappingProxyType({}), ())
    inventory = inventory_source() if inventory_source is not None else {}
    resume_subject = _resume_subject(config)
    seen = set()
    observations = []
    for line in stdout.splitlines():
        fields = line.split("\t")
        if len(fields) >= 10:
            (
                pane, pid, foreground, raw_history, session, window, cwd,
                window_id, tmux_session_id, pane_start,
            ) = fields[:10]
        else:
            (
                pane, pid, foreground, raw_history, session, window, cwd,
                window_id, pane_start,
            ) = (fields + [""] * 9)[:9]
            tmux_session_id = ""
        fields = (pane, pid, foreground, raw_history, session, window, cwd,
                  window_id, tmux_session_id, pane_start)
        if resume_subject and not _resume_subject_matches(
            {"pane": pane, "session": session}, resume_subject,
        ):
            observations.append(ClaudeScanPaneReceipt(fields, False))
            continue
        if not pane or not pid:
            observations.append(ClaudeScanPaneReceipt(fields, False))
            continue
        foreground_program = Path(foreground).name.lower()
        if foreground_program not in ("claude", "bash"):
            observations.append(ClaudeScanPaneReceipt(fields, False))
            continue
        info = None
        if foreground_program == "claude":
            if pane in seen:
                observations.append(ClaudeScanPaneReceipt(fields, False))
                continue
            seen.add(pane)
            info = _pane_claude_info(pid, inventory)
            if info is None:
                observations.append(ClaudeScanPaneReceipt(fields, True))
                continue
        else:
            wrapper_argv = (inventory.get(str(pid)) or {}).get("argv") or []
            wrapper_name = str(((config or {}).get("watcher") or {}).get(
                "wrapperProgram") or DEFAULT_CLAUDE_WRAPPER_PROGRAM)
            wrapper = wrapper_name if os.path.isabs(wrapper_name) else shutil.which(wrapper_name)
            script_phase = bool(wrapper and len(wrapper_argv) > 1
                                and _same_realpath(str(wrapper_argv[1]), Path(wrapper)))
            shell_phase = (
                Path(wrapper_name).name == DEFAULT_CLAUDE_WRAPPER_PROGRAM
                and wrapper_argv[1:] == ["--rcfile", str(Path.home() / ".config/forge/bashrc"), "-i"]
            )
            if script_phase or shell_phase:
                info = _pane_claude_info(pid, inventory)
            else:
                info = _ordinary_bash_foreground_receipt_info(
                    pid, pane, session, window_id, inventory, config,
                )
            if info is None:
                observations.append(ClaudeScanPaneReceipt(fields, False))
                continue
            if pane in seen:
                observations.append(ClaudeScanPaneReceipt(fields, False))
                continue
            seen.add(pane)
        if foreground_program == "bash" and str(info.get("claudePid") or "") == str(pid):
            observations.append(ClaudeScanPaneReceipt(fields, True))
            continue
        capture_code, capture, capture_stderr = run_command(
            tmux_argv_capture_pane(pane, -capture_lines), timeout=10,
        )
        if capture_code == 0:
            capture = _claude_capture_without_suggestion(
                pane, capture, capture_lines)
        observations.append(ClaudeScanPaneReceipt(
            fields, True, _freeze_claude_scan_value(info),
            (capture_code, capture, capture_stderr),
        ))
    return ClaudeScanReceipt(
        listing, _freeze_claude_scan_value(inventory), tuple(observations),
    )
