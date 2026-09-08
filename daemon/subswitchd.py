#!/usr/bin/python3
"""subswitch usage poller, policy runner, and Codex session watcher."""

import argparse
import base64
import copy
import contextlib
import dataclasses
import fcntl
import glob
import hashlib
import hmac
import http.client
import itertools
import json
import math
import os
import re
import signal
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, NamedTuple, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from policy import (
    AccountEvaluation,
    AccountSnapshot,
    Decision,
    NoneDecision,
    NotifyDecision,
    PolicyConfig,
    PolicyResult,
    PolicyState,
    ProviderSnapshot,
    SwitchDecision,
    Window,
    WindowKind,
    codex_exhaustion_latch_active,
    codex_exhaustion_latch_clear_proven,
    codex_home_is_fresh_healthy,
    codex_latch_generation,
    evaluate,
    evaluate_account,
    explicit_exclusion_reason,
    fable_headroom_percent,
    fable_reserve,
    has_fresh_usage_evidence,
    rank_healthy_accounts,
    select_codex_target,
    usage_reset_evidence_complete,
)
from claude_lanes import (
    LANE_COUNTERS,
    EmptyOAuthRecord,
    LaneJournalPending,
    LaneError,
    LaneManager,
    LandingMismatch,
    LiveHomeMigrationRefused,
    StoreWriteConflict,
    account_digest,
    configured_lanes,
    lane_mode,
    oauth_locks,
    read_lane_credential,
    read_store_record,
    refresh_stored_account,
)


REPO_DIR = Path(__file__).resolve().parent.parent


def subswitch_paths(root: Any) -> Dict[str, Path]:
    """Return the complete path-global set for one isolated config root."""

    config_root = Path(root).expanduser()
    return {
        "CONFIG_ROOT": config_root,
        "CONFIG_PATH": config_root / "config.json",
        "STATE_PATH": config_root / "state.json",
        "CONTROL_LOCK_PATH": config_root / "control.lock",
        "LOG_PATH": config_root / "logs" / "subswitchd.log",
    }


globals().update(subswitch_paths(
    os.environ.get("SUBSWITCH_CONFIG_HOME", "~/.config/subswitch")
))
EXAMPLE_CONFIG = REPO_DIR / "config.example.json"
LOG_LIMIT_BYTES = 5 * 1024 * 1024
USAGE_LIMIT_TEXT = "You've hit your usage limit"
DEFAULT_CLAUDE_AUTH_DEAD_SIGNATURES = (
    "Login expired · Please run /login",
    "Please run /login",
    "Goal cleared after an unrecoverable error (authentication failed)",
)
DEFAULT_CODEX_LIMIT_SIGNATURES = (USAGE_LIMIT_TEXT,)
DEFAULT_CLAUDE_WALL_SIGNATURES = (
    "You've hit your session limit · resets <time> (<TZ>)",
    "You've hit your usage limit · resets <time> (<TZ>)",
    "You've hit your Fable <n> limit · resets <time> (<TZ>)",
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
)
# Product copy for the resume-size warning looks quota-related but is a choice
# dialog, not a provider wall. Keep this deny-list separate from authoritative
# wall templates so a future broad signature cannot latch it.
DEFAULT_CLAUDE_WALL_NEGATIVE_SIGNATURES = (
    "Resuming the full session will consume a substantial portion of your usage limits",
    "We recommend starting a new session instead",
)
DEFAULT_CLAUDE_NUDGE_TEXT = (
    "Continue exactly where you left off. The usage limit has reset; "
    "do not repeat completed work."
)
CLAUDE_USAGE_LIMIT_DIALOG_KIND = "usage-limit-dialog"
CLAUDE_USAGE_LIMIT_DIALOG_TEXT = "2"
ACTION_FINAL_WINDOW_SECONDS = 0.5
# Compatibility for operators/tests that still name the fold-55 nudge-only
# constant.  There is one window and one authorizer for every Claude action.
NUDGE_FINAL_WINDOW_SECONDS = ACTION_FINAL_WINDOW_SECONDS
CUTOVER_RECLAIM_WARN_SECONDS = 600.0
RESUME_READY_TIMEOUT_SECONDS = 90.0
RESUME_READY_TIMEOUT_MAX_SECONDS = 600.0
RESUME_READY_SAMPLE_SECONDS = 2.0
RESUME_OWNED_ELSEWHERE_MINUTES = 15.0
CLAUDE_REPLACEMENT_RESERVATION_SECONDS = 14 * 24 * 60 * 60.0
CLAUDE_REPLACEMENT_RESERVATIONS_PER_HOME = 64
_CLAUDE_REPLACEMENT_ACTIONABLE_STATUSES = frozenset((
    "reserved", "created", "cutover",
))
DEFAULT_STUCK_SIGNATURES = (
    "● Login expired · Please run /login",
    "● Goal cleared after an unrecoverable error (authentication failed)",
    "ERROR: You've hit your usage limit",
)
STUCK_AFTER_SECONDS = 600.0
STUCK_HEARTBEAT_SECONDS = 3600.0
STUCK_HEARTBEAT_MAX_CHARS = 400
CONTROL_LOCK_WAIT_SECONDS = 0.5
DEFAULT_CLAUDE_WRAPPER_PROGRAM = "forge-shell"
DEFAULT_CLAUDE_WRAPPER_RECREATE_COMMAND = (
    "{wrapper} {session} --b64 {command_b64}"
)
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
    r"^\s*[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏]|"
    r"(?:tool|command|task)\s+(?:is\s+)?running\b|"
    r"^(?:" + CLAUDE_SPINNER_PATTERN + r")$",
    re.IGNORECASE | re.MULTILINE,
)
CLAUDE_PROC_ROOT = Path("/proc")


def is_usage_limit_line(text: str) -> bool:
    line = _claude_wall_line(text)
    return any(
        _claude_wall_signature_re(signature).fullmatch(line)
        for signature in DEFAULT_CLAUDE_WALL_SIGNATURES
    )
# This is intentionally a literal: it is the only operator-facing text injected
# into a resumed Claude session, and must not be silently "improved" by a
# future code change.
CLAUDE_RESUME_MESSAGE = (
    "Te reinicie en otra cuenta de Claude porque la anterior llego a su limite de uso "
    "(subswitch). Misma sesion, mismo contexto: continua exactamente donde ibas sin preguntar."
)
CLAUDE_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
CLAUDE_WALL_PREFIX_RE = re.compile(r"^\s*(?:└|╰|⎿|│|├)\s*")
CLAUDE_WALL_CAPTURE_LINES = 60
# The live prompt renders at column 0: an indented `❯`/`›` is quoted
# transcript content, so the column is the identity, not a space class.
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
CLAUDE_TUI_NEW_TASK_RE = re.compile(
    r"^\s+new task\? /clear to save [0-9.]+[kKmM]? tokens "
    r"· ◎ /goal active \([^)]+\)\s*$",
    re.IGNORECASE,
)
# The footer's first column is the model/product token: a word character in
# any script. Deny the product and status markers explicitly too, so the
# rule reads as what it is — an Ω-model stays chrome, `·rc` never does.
CLAUDE_TUI_FOOTER_RE = re.compile(
    r"^(?:  (?![●⎿❯›·✻✶✢✳∗✽])[^\W_].* \| ctx: .* \| .+|"
    r"  ⏵⏵ .+|\s*/rc\s*|\s*⧉[ \u00a0]+\S.*)$",
    re.IGNORECASE | re.UNICODE,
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
CLAUDE_TUI_SYSTEM_NOTICE_RES = (
    re.compile(
        r'^● Goal check-in: background work (?:no longer|still) running$',
        re.IGNORECASE,
    ),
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
CLAUDE_NUDGE_RESERVATION_SECONDS = 14 * 24 * 60 * 60.0
CLAUDE_NUDGE_RESERVATIONS_PER_HOME = 64
CLAUDE_WALL_MODEL_KIND_RE = re.compile(
    # `hit your Fable 5 limit · resets ...` names the essential model with its
    # version; the clock-less `reached your Fable limit.` family (bundle
    # 182498409) names it without one. Both are the same per-model kind, so
    # the version is optional here and nowhere else.
    r"\bfable(?:\s+\d+(?:\.\d+)?)?\s+limit\b", re.IGNORECASE
)
CLAUDE_WALL_HELPER_RE = re.compile(
    r"^(?:/usage-credits to finish what you(?:'|’)re working on\.|"
    r"(?:⚠\s*)?/low-priority to continue now at lower priority\s*·\s*"
    r"uses your weekly limit\.?)$",
    re.IGNORECASE,
)
# The clock-less family is a COMPLETE wall on its own: bundle 182499437
# appends this remedy clause to the prefix, and pane %564 rendered the banner
# with no helper line beneath it. A banner ending in this clause therefore
# needs no helper to be a wall; every other banner still does.
CLAUDE_WALL_SELF_HELPER_RE = re.compile(
    r"\bRun /usage-credits to continue or switch models with /model\.$",
    re.IGNORECASE,
)
STOP_REQUESTED = False
DEFAULT_CODEX_HOME_GLOB = "~/.codex*"

DIRECT_PROBE_MIN_SECONDS = 900.0
CODEX_EVIDENCE_TTL_SECONDS = 900.0
HTTP_429_BACKOFF_SECONDS = 3600.0
SWITCH_MIN_SECONDS = 300.0
SWITCH_429_BACKOFF_SECONDS = 900.0
SWITCH_LEDGER_SLOT = "__switch__"
MAC_PROBE_PHASE_SECONDS = 30.0
DAILY_PROOF_HISTORY_DAYS = 7
LEGACY_PROBE_MAX_AGE_SECONDS = 2 * 60 * 60
LEGACY_PROBE_PROMPT_PREFIX = "probe"
PROVIDER_CALL_BYPASS_ALLOWLIST: Tuple[str, ...] = tuple()
PROVIDER_NETWORK_CALL_SITES: Tuple[Tuple[str, str], ...] = (
    ("_claude_token_email", "urlopen"),
    ("_claude_plan_verdict", "urlopen"),
    ("_claude_direct_windows", "urlopen"),
    ("_codex_direct_observation", "urlopen"),
    ("execute_switch", "cswap"),
)
PROVIDER_DELEGATED_CALL_SITES: Tuple[Tuple[str, str], ...] = tuple()
DIRECT_PROVIDER_KINDS = frozenset(
    ("direct", "usage", "identity", "plan", "credits")
)
CLAUDE_REFRESH_WINDOW_SECONDS = 5 * 60.0
_PROVIDER_GATE_CONTEXT = threading.local()
_PROBE_EPISODE_SEQUENCE = itertools.count()
# One tick reads a Codex auth file once.  Besides avoiding inconsistent reads
# during a concurrent CLI refresh, its content digest is the cache identity:
# a token rotation for the same account must not inherit old usage windows.
_CODEX_AUTH_EPISODE: Dict[str, Tuple[Any, Optional[str]]] = {}
_CONTROL_LOCK_TOKEN = object()
_CONTROL_LOCK_REGISTRY: Dict[int, Tuple[Any, int, int, int]] = {}


class ControlLock:
    """Process-local ownership of a lock acquired only by acquire_control_lock.

    The private file object must not be closed, unlocked or replaced by callers.
    Validation checks this managed lifetime; it never attempts a kernel lock.
    """

    __slots__ = (
        "_handle", "_fd", "_device", "_inode", "_merged_state_ids",
        "_released", "_pid", "_thread_id",
    )

    def __init__(self, handle: Any, token: Any) -> None:
        if token is not _CONTROL_LOCK_TOKEN:
            raise TypeError("ControlLock capabilities come from acquire_control_lock()")
        info = os.fstat(handle.fileno())
        self._handle = handle
        self._fd = handle.fileno()
        self._device = info.st_dev
        self._inode = info.st_ino
        self._merged_state_ids = set()
        self._released = False
        self._pid = os.getpid()
        self._thread_id = threading.get_ident()

    def is_held(self) -> bool:
        """Check managed ownership without acquiring or changing a kernel lock."""

        try:
            registered = _CONTROL_LOCK_REGISTRY.get(id(self))
            if (
                self._released
                or self._pid != os.getpid()
                or registered is None
                or registered[0] is not self
                or registered[1:] != (self._fd, self._device, self._inode)
                or self._handle.closed
                or self._handle.fileno() != self._fd
            ):
                return False
            info = os.fstat(self._fd)
            if (info.st_dev, info.st_ino) != (self._device, self._inode):
                return False
            return True
        except (AttributeError, OSError, ValueError):
            return False

    def release(self) -> None:
        """Drop ownership once; keep the registry entry until the fd is closed."""

        if self._released:
            return
        self._released = True
        try:
            if not self._handle.closed and self._pid == os.getpid():
                fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
        finally:
            try:
                self._handle.close()
            finally:
                _CONTROL_LOCK_REGISTRY.pop(id(self), None)

    def mark_state_merged(self, state: Dict[str, Any]) -> None:
        self._merged_state_ids.add(id(state))

    def state_was_merged(self, state: Dict[str, Any]) -> bool:
        return id(state) in self._merged_state_ids


def _has_control_lock(capability: Any) -> bool:
    return isinstance(capability, ControlLock) and capability.is_held()


class ProviderSlotKey(NamedTuple):
    """The sole scheduler identity: one physical slot within one provider."""

    provider: str
    slot: str


class Clock:
    """The scheduler's single wall/monotonic time source.

    Monotonic deadlines are comparable only within this daemon process.
    Persisted deadlines retain their original wall deadline, duration, boot and
    process identities, and monotonic write time; another process (or boot)
    compares the wall deadline only.
    """

    def __init__(
        self,
        now_wall: Optional[Callable[[], float]] = None,
        now_mono: Optional[Callable[[], float]] = None,
        boot_id: Optional[str] = None,
        process_clock_id: Optional[str] = None,
    ) -> None:
        self._now_wall = now_wall
        self._now_mono = now_mono
        self.boot_id = boot_id or _system_boot_id()
        self.process_clock_id = process_clock_id or _process_clock_id()

    def now_wall(self) -> float:
        return float(self._now_wall() if self._now_wall is not None else time.time())

    def now_mono(self) -> float:
        return float(self._now_mono() if self._now_mono is not None else time.monotonic())


def _system_boot_id() -> str:
    """Stable OS-boot identity, with a fail-closed process-local fallback."""

    try:
        if sys.platform.startswith("linux"):
            value = Path("/proc/sys/kernel/random/boot_id").read_text(
                encoding="utf-8"
            ).strip()
            if value:
                return "linux:%s" % value
        elif sys.platform == "darwin":
            completed = subprocess.run(
                ["/usr/sbin/sysctl", "-n", "kern.boottime"],
                capture_output=True,
                text=True,
                timeout=2,
                check=False,
            )
            value = completed.stdout.strip()
            if completed.returncode == 0 and value:
                return "darwin:%s" % value
    except (OSError, subprocess.SubprocessError):
        pass
    # Never claim cross-process monotonic comparability when boot discovery is
    # unavailable. The wall-only restart path is safer than a false same-boot.
    return "process:%s:%s" % (os.getpid(), time.monotonic_ns())


_PROCESS_CLOCK_ID = "process:%s" % uuid.uuid4()


def _process_clock_id() -> str:
    """Return this daemon's in-process monotonic-clock epoch identity."""

    # This must never be derived from ``ps`` or ``/proc``. Monotonic readings
    # only compare within this interpreter, so the UUID generated at daemon
    # startup is enough and fails closed across a daemon restart.
    return _PROCESS_CLOCK_ID


SYSTEM_CLOCK = Clock()
_DAEMON_PROCESS_TICKED = False


@dataclasses.dataclass(frozen=True)
class ProbeBudgetDecision:
    """Result from the scheduler's no-I/O direct-lane preview."""

    allowed: bool
    reason: str


@dataclasses.dataclass(frozen=True)
class ProviderCallResult:
    """Outcome from the sole provider-network admission boundary."""

    attempted: bool
    reason: str
    value: Any = None
    cached_windows: Tuple[Window, ...] = tuple()
    cached_observed_at: Optional[float] = None
    cached_probe_allowed: Optional[bool] = None


def utc_stamp(now: Optional[float] = None) -> str:
    value = time.time() if now is None else now
    return datetime.fromtimestamp(value, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def atomic_write(path: Path, content: str, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".%s." % path.name, dir=str(path.parent))
    try:
        os.fchmod(descriptor, mode)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, str(path))
        directory_descriptor = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(directory_descriptor)
        finally:
            os.close(directory_descriptor)
    except BaseException:
        try:
            os.close(descriptor)
        except OSError:
            pass
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


class Log:
    def __init__(self, path: Path) -> None:
        self.path = path

    def write(self, message: str, level: str = "INFO") -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._rotate_if_needed()
        line = "%s %-5s %s\n" % (utc_stamp(), level, message.replace("\n", "\\n"))
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(line)

    def _rotate_if_needed(self) -> None:
        try:
            if self.path.stat().st_size < LOG_LIMIT_BYTES:
                return
        except FileNotFoundError:
            return
        rotated = self.path.with_name(self.path.name + ".1")
        try:
            rotated.unlink()
        except FileNotFoundError:
            pass
        os.replace(str(self.path), str(rotated))


def default_state() -> Dict[str, Any]:
    return {
        "schemaVersion": 1,
        "updatedAt": None,
        "providers": {
            "claude": dataclasses.asdict(PolicyState()),
            "codex": dataclasses.asdict(PolicyState()),
        },
        "snapshots": {},
        "notifications": {},
        "incidents": {},
        "operationalCounters": {
            "ladder_entries": 0,
            "codex_app_collision_homes": 0,
            "auth_dead_detected": 0,
            "auth_dead_switched": 0,
            "panes_resumed": 0,
            "panes_recreated_wrapper": 0,
            "panes_deferred_busy": 0,
            "switch_target_excluded_mode": 0,
            "unlanded_switch_incidents": 0,
            "resume_shadow_would_act": 0,
            "resume_shadow_blocked_by_guard": 0,
            "resume_blocked_unknown_holders": 0,
            "resume_failed": 0,
            "resume_skipped_attempted": 0,
            "resume_skipped_owned_elsewhere": 0,
            "resume_aborted_wall_gone": 0,
            "create_aborted_stale": 0,
            "original_kill_aborted_stale": 0,
            "replacement_kill_aborted_stale": 0,
            "handoff_aborted_stale": 0,
            "modal_aborted_stale": 0,
            "stuck_panes_now": 0,
            "stuck_heartbeats_sent": 0,
            "stuck_resolved": 0,
            "claude_wall_hits": 0,
            # One bucket per product wall kind, so a weekly model cap is
            # visible without reading the latch table by hand.
            "claude_wall_hits_session": 0,
            "claude_wall_hits_usage": 0,
            "claude_wall_hits_fable": 0,
            # Shadow counter: Fable-capped panes with no peer above the
            # reserve floor this tick. Never gates anything.
            "fable_cap_no_peer": 0,
            "claude_wall_stale_banners": 0,
            "claude_wall_latch_cleared_by_headroom": 0,
            "claude_wall_operator_clears": 0,
            "claude_walled_accounts_now": 0,
            "wall_panes_visible": 0,
            "wall_panes_recognized": 0,
            "wall_panes_unrecognized": 0,
            "nudge_shadow_would_act": 0,
            "nudges_sent": 0,
            "nudge_skipped_draft": 0,
            "nudge_skipped_busy": 0,
            "nudge_aborted_stale": 0,
            "nudge_aborted_state_unreadable": 0,
            "nudge_text_rejected": 0,
            "wall_hit_tombstones_dropped": 0,
            "wall_hit_tombstones_over_cap": 0,
            "claude_expiry_refreshes_reserved": 0,
            "claude_expiry_refreshes": 0,
            "claude_expiry_refresh_orphaned": 0,
            "shim_stale_home_redirected": 0,
            "codex_fleet_unusable_ticks": 0,
            "codex_homes_admissible_now": 0,
            "codex_401_refreshes": 0,
            "codex_401_refresh_orphaned": 0,
            # Kept by exception type so a recurrent daemon-boundary failure is
            # queryable without scraping the log text.
            "tick_failures": {},
            "codex_probe_latched_homes": 0,
            "codex_latched_home_deferred": 0,
        },
        "operationalEvents": [],
        "dailyProof": {"sent": {}, "delivered": {}, "highWater": {}},
        # The watcher owns these lifetime counters.  Keep both providers
        # present so a partial legacy write cannot make daily proof ambiguous.
        "wallCounters": {
            "claude": {"detected": 0, "resolved": 0},
            "codex": {"detected": 0, "resolved": 0},
        },
        "sessionHygiene": {
            "raw_claude_processes": 0,
            "unregistered_claude_panes": 0,
            "raw_sessions": [],
            "hygiene_scan_ms": 0,
            "at": None,
        },
        "daemonRuntime": {
            "startedAt": None,
            "starts": 0,
            "restarts": 0,
            "probeBootstrapPending": False,
        },
        "codexBackoff": {},
        # Per-home durable Codex latch sequence. It intentionally outlives
        # an active latch so a cleared home cannot reuse an old generation.
        "codexGenerations": {},
        "probeLedger": {"claude": {}, "codex": {}},
        "probeCounters": {
            "probes_direct": 0,
            "probes_switch": 0,
            "probes_skipped_budget": 0,
            "http_429": 0,
            "http_429_by_kind": {},
            "backoff_active": 0,
        },
        "claudeTelemetry": {},
        "claudePanes": {},
        # Durable, pane-independent once-only claims keyed by session identity
        # and semantic banner fingerprint.
        "claudeNudgeReservations": {},
        "claudeKeepaliveRefreshes": {},
        "wallHitTombstones": {},
        "wallHitTombstoneHomes": {},
        # Stale banner sightings live OUTSIDE the tombstone table on purpose: a
        # stale rejection is not a clearance, and sharing one record let the
        # newest write's reason void a real `operator-clear`.
        "wallStaleSightings": {},
        "wallMissCaptures": {},
        "claudeReplacementReservations": {},
        "claudeAutoResumes": 0,
        "codexIdentities": {},
        "claudeIdentities": {},
        "identityCacheKeys": {"codex": {}, "claude": {}},
        "claudeInvisible": {},
        "claudeUnreachable": {},
        "claudeFleetUnusable": {},
        "codexUnusable": {},
        "pendingSwitch": {},
        "planVerdicts": {},
        "deadAuth": {},
        "switchTargetModeWarnings": {},
        "panes": {},
        "stuckPanes": {},
        "lastStuckHeartbeatAt": 0.0,
        "walledPids": {},
        "lastDecisions": [],
    }


def load_json(path: Path, fallback: Any) -> Any:
    try:
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return fallback


def _codex_generation_value(value: Any) -> int:
    """Return one validated Codex generation, treating legacy values as zero."""

    return max(0, value) if isinstance(value, int) and not isinstance(value, bool) else 0


def _codex_generation_store(state: Dict[str, Any]) -> Dict[str, Any]:
    store = state.get("codexGenerations")
    if not isinstance(store, dict):
        store = {}
        state["codexGenerations"] = store
    return store


def _codex_generation_high_water(state: Dict[str, Any], home: str) -> int:
    """Read and retain the largest known durable generation for one home."""

    store = _codex_generation_store(state)
    high_water = _codex_generation_value(store.get(home))
    latch = (
        ((state.get("providers") or {}).get("codex") or {})
        .get("exhausted", {}).get(home)
    )
    high_water = max(high_water, codex_latch_generation(latch))
    if high_water:
        store[home] = high_water
    return high_water


def _advance_codex_generation(state: Dict[str, Any], home: str) -> int:
    """Atomically advance one home's durable latch generation under control.lock."""

    generation = _codex_generation_high_water(state, home) + 1
    _codex_generation_store(state)[home] = generation
    return generation


def _merge_codex_generations(state: Dict[str, Any], disk: Optional[Dict[str, Any]] = None) -> None:
    """Merge the durable Codex generation high-water marks by maximum."""

    memory = _codex_generation_store(state)
    persisted = (
        disk.get("codexGenerations") if isinstance(disk, dict) else None
    )
    if isinstance(persisted, dict):
        for home, value in persisted.items():
            if isinstance(home, str):
                generation = _codex_generation_value(value)
                if generation:
                    memory[home] = max(_codex_generation_value(memory.get(home)), generation)
    for source in (state, disk):
        providers = source.get("providers") if isinstance(source, dict) else None
        exhausted = (
            (providers.get("codex") or {}).get("exhausted")
            if isinstance(providers, dict) and isinstance(providers.get("codex"), dict)
            else None
        )
        if isinstance(exhausted, dict):
            for home, latch in exhausted.items():
                if isinstance(home, str):
                    generation = codex_latch_generation(latch)
                    if generation:
                        memory[home] = max(
                            _codex_generation_value(memory.get(home)), generation
                        )


def _load_json_object_strict(path: Path) -> Optional[Dict[str, Any]]:
    """Read one authorization object without converting failure into state."""

    try:
        with path.open("r", encoding="utf-8") as handle:
            loaded = json.load(handle)
    except (OSError, ValueError):
        return None
    return loaded if isinstance(loaded, dict) else None


def load_private_json(path: Path) -> Any:
    """Read an owned 0600 regular file without following a final symlink."""
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        info = os.fstat(descriptor)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600):
            raise OSError("credential must be an owned 0600 regular file")
        with os.fdopen(descriptor, "r", encoding="utf-8") as handle:
            descriptor = -1
            return json.load(handle)
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def load_private_json_with_sha256(path: Path) -> Tuple[Any, str]:
    """Read one credential snapshot and bind its parsed value to exact bytes."""

    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        info = os.fstat(descriptor)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600):
            raise OSError("credential must be an owned 0600 regular file")
        with os.fdopen(descriptor, "rb") as handle:
            descriptor = -1
            raw = handle.read()
        return json.loads(raw), hashlib.sha256(raw).hexdigest()
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def load_json_str(content: str) -> Any:
    """Parse a JSON string, returning {} on any error (never raises)."""
    try:
        return json.loads(content)
    except (ValueError, TypeError):
        return {}


def merge_state(loaded: Any) -> Dict[str, Any]:
    state = default_state()
    if not isinstance(loaded, dict):
        return state
    if loaded.get("updatedAt") is None or isinstance(loaded.get("updatedAt"), (int, float)):
        state["updatedAt"] = loaded.get("updatedAt")
    for key in (
        "snapshots",
        "notifications",
        "incidents",
        "visibilityGuards",
        "operationalCounters",
        "operationalEvents",
        "dailyProof",
        "sessionHygiene",
        "daemonRuntime",
        "codexBackoff",
        "codexGenerations",
        "probeLedger",
        "probeCounters",
        "claudeTelemetry",
        "claudePanes",
        "claudeNudgeReservations",
        "claudeKeepaliveRefreshes",
        "wallHitTombstones",
        "wallHitTombstoneHomes",
        "wallStaleSightings",
        "wallMissCaptures",
        "claudeReplacementReservations",
        "codexIdentities",
        "claudeIdentities",
        "claudeLaneBindings",
        "claudeLaneAccounts",
        "claudeLaneDrainedHomes",
        "claudeStoreKeepalives",
        "claudeLaneAuthDead",
        "claudeLaneCounterOperations",
        "claudeLaneVerifiedProfiles",
        "identityCacheKeys",
        "claudeInvisible",
        "deadAuth",
        "switchTargetModeWarnings",
        "panes",
        "stuckPanes",
        "walledPids",
        "lastDecisions",
        # Plan verdicts MUST survive a restart, or a confirmed-free account is
        # re-admitted to rotation until the next successful read.
        "planVerdicts",
        # Likewise these. Without them a restart mid-outage loses every transport
        # flag while `claudeInvisible.since` survives, so every slot falls out of
        # the incident and the per-account "Check it" storm returns; and both
        # fleet fuses restart from zero. KeepAlive restarts on its own, and a
        # person restarts things precisely during an outage.
        "claudeUnreachable",
        "claudeFleetUnusable",
        "codexUnusable",
        "pendingSwitch",
        "wallCounters",
    ):
        if key not in loaded:
            continue
        # Lane state is opt-in.  A state file written while lanes were enabled
        # remains migratable, but a feature-off fresh state gets no new schema.
        if key not in state:
            state[key] = copy.deepcopy(loaded[key])
        elif isinstance(loaded[key], type(state[key])):
            state[key] = _merge_state_defaults(state[key], loaded[key])
    heartbeat_at = loaded.get("lastStuckHeartbeatAt")
    if isinstance(heartbeat_at, (int, float)) and not isinstance(heartbeat_at, bool):
        state["lastStuckHeartbeatAt"] = float(heartbeat_at)
    # `dailyProof` was initially persisted with only its compatibility `sent`
    # projection.  Keep every nested latch available after loading that shape.
    _daily_proof_store(state)
    resumes = loaded.get("claudeAutoResumes")
    if isinstance(resumes, int) and not isinstance(resumes, bool) and resumes >= 0:
        state["claudeAutoResumes"] = resumes
    providers = loaded.get("providers")
    if isinstance(providers, dict):
        for provider in ("claude", "codex"):
            value = providers.get(provider)
            if isinstance(value, dict):
                state["providers"][provider].update(value)
    _merge_codex_generations(state)
    _migrate_legacy_wall_hit_tombstones(state)
    return state


def _merge_state_defaults(default: Any, loaded: Any) -> Any:
    """Overlay persisted values without dropping nested schema defaults.

    State is deliberately forward-compatible: unknown persisted fields survive
    the round-trip, while new defaults appear in every legacy shape before the
    first post-upgrade tick.
    """

    if not isinstance(default, dict) or not isinstance(loaded, dict):
        return loaded
    merged: Dict[str, Any] = {}
    for key, value in default.items():
        merged[key] = _merge_state_defaults(value, loaded[key]) if key in loaded else value
    for key, value in loaded.items():
        if key not in merged:
            merged[key] = value
    return merged


def host_role(config: Any) -> str:
    """Return the explicit host role, or the platform-derived safe default."""

    host = config.get("host") if isinstance(config, dict) else None
    role = host.get("role") if isinstance(host, dict) else None
    if role in ("mac", "server"):
        return str(role)
    return "mac" if sys.platform == "darwin" else "server"


def _probing_config(config: Any) -> Dict[str, float]:
    raw = config.get("probing") if isinstance(config, dict) else None
    raw = raw if isinstance(raw, dict) else {}
    return {
        "directMinIntervalSeconds": max(
            DIRECT_PROBE_MIN_SECONDS,
            _cfg_num(raw, "directMinIntervalSeconds", DIRECT_PROBE_MIN_SECONDS),
        ),
        "http429BackoffSeconds": max(
            HTTP_429_BACKOFF_SECONDS,
            _cfg_num(raw, "http429BackoffSeconds", HTTP_429_BACKOFF_SECONDS),
        ),
    }


def observation_freshness_seconds(config: Any, provider: str) -> float:
    """Return the single freshness window for a provider usage observation."""

    if provider != "claude":
        return CODEX_EVIDENCE_TTL_SECONDS
    settings = _probing_config(config)
    raw = config.get("probing") if isinstance(config, dict) else None
    raw = raw if isinstance(raw, dict) else {}
    # Direct reads remain due at their configured cadence. Policy evidence
    # spans that cadence plus two actual daemon ticks, so a delayed boundary
    # pass cannot briefly make healthy lane or store capacity UNKNOWN.
    minimum = (
        settings["directMinIntervalSeconds"]
        + 2.0 * normalized_poll_seconds(config)
    )
    return max(minimum, _cfg_num(raw, "observationFreshnessSeconds", minimum))


_LOW_FRESHNESS_CONFIG_WARNED: Dict[str, bool] = {}


def warn_configured_freshness_below_interval(
    config: Dict[str, Any], log: Log,
) -> None:
    """Warn once when an explicit setting is below the direct cadence."""

    interval = _probing_config(config)["directMinIntervalSeconds"]
    raw = config.get("probing") if isinstance(config, dict) else None
    raw = raw if isinstance(raw, dict) else {}
    if "observationFreshnessSeconds" not in raw:
        return
    configured = _cfg_num(raw, "observationFreshnessSeconds", interval)
    if configured >= interval or _LOW_FRESHNESS_CONFIG_WARNED.get("done"):
        return
    _LOW_FRESHNESS_CONFIG_WARNED["done"] = True
    log.write(
        "probing.observationFreshnessSeconds (%.1f) is below "
        "probing.directMinIntervalSeconds (%.1f); using %.1fs for Claude "
        "policy freshness" % (
            configured, interval, observation_freshness_seconds(config, "claude"),
        ),
        "WARN",
    )


def probe_phase_seconds(config: Any, poll_seconds: float) -> float:
    """Wall-clock phase for this host; the Mac trails the server by 30s."""

    if host_role(config) != "mac":
        return 0.0
    # The phase is fixed against the shared anchor. Short periods used to fold
    # 30 % period back to :00; callers clamp periods below 60 seconds.
    return MAC_PROBE_PHASE_SECONDS


def normalized_poll_seconds(config: Any, log: Optional[Log] = None) -> float:
    """Clamp the shared schedule to a phase-safe, finite 60..3600 seconds."""

    try:
        value = float(config.get("pollSeconds", 60))
    except (AttributeError, TypeError, ValueError):
        if log is not None:
            log.write("pollSeconds is not a number; using 60s", "WARN")
        value = 60.0
    if not (value == value) or value in (float("inf"), float("-inf")):
        if log is not None:
            log.write("pollSeconds is not finite; using 60s", "WARN")
        value = 60.0
    if value < 60.0 and log is not None:
        log.write("pollSeconds %.1f is below 60; clamping to 60s" % value, "WARN")
    return max(60.0, min(value, 3600.0))


def next_poll_delay(now: float, poll_seconds: float, phase_seconds: float) -> float:
    """Seconds until the next wall-clock aligned poll phase."""

    period = max(60.0, poll_seconds)
    remainder = (now - phase_seconds) % period
    if remainder < 0.001 or period - remainder < 0.001:
        return 0.0
    return period - remainder


def _probe_phase_ready(config: Any, now: float) -> bool:
    try:
        poll_seconds = float(config.get("pollSeconds", 60))
    except (TypeError, ValueError, AttributeError):
        poll_seconds = 60.0
    poll_seconds = max(60.0, min(poll_seconds, 3600.0))
    phase = probe_phase_seconds(config, poll_seconds)
    remainder = (now - phase) % poll_seconds
    # A tick can enter just after the exact wall-clock boundary. One second is
    # enough scheduling tolerance without letting the two 30s phases overlap.
    return remainder < 1.0 or poll_seconds - remainder < 0.001


def _probe_ledger(state: Dict[str, Any], provider: str) -> Dict[str, Any]:
    ledger = state.setdefault("probeLedger", {"claude": {}, "codex": {}})
    if not isinstance(ledger, dict):
        ledger = {"claude": {}, "codex": {}}
        state["probeLedger"] = ledger
    provider_ledger = ledger.setdefault(provider, {})
    if not isinstance(provider_ledger, dict):
        provider_ledger = {}
        ledger[provider] = provider_ledger
    return provider_ledger


def _probe_counters(state: Dict[str, Any]) -> Dict[str, Any]:
    defaults = default_state()["probeCounters"]
    counters = state.setdefault("probeCounters", dict(defaults))
    if not isinstance(counters, dict):
        counters = dict(defaults)
        state["probeCounters"] = counters
    for key, value in defaults.items():
        if key == "http_429_by_kind":
            raw_kinds = counters.get(key)
            counters[key] = {
                str(kind): int(count)
                for kind, count in (raw_kinds.items() if isinstance(raw_kinds, dict) else ())
                if isinstance(count, (int, float))
            }
            continue
        raw = counters.get(key, value)
        counters[key] = int(raw) if isinstance(raw, (int, float)) else value
    return counters


def _merge_probe_counter_totals(memory: Dict[str, Any], disk: Dict[str, Any]) -> None:
    for name in (
        "probes_direct", "probes_switch", "probes_skipped_budget",
        "http_429", "backoff_active",
    ):
        memory[name] = max(int(memory.get(name, 0)), int(disk.get(name, 0)))
    memory_kinds = memory.setdefault("http_429_by_kind", {})
    disk_kinds = disk.setdefault("http_429_by_kind", {})
    for kind in set(memory_kinds) | set(disk_kinds):
        memory_kinds[kind] = max(
            int(memory_kinds.get(kind, 0)), int(disk_kinds.get(kind, 0))
        )


def _identity_digest(identity: Optional[str]) -> Optional[str]:
    """Stable account identity key; credential/token contents never participate."""

    if not identity:
        return None
    return hashlib.sha256(str(identity).strip().lower().encode("utf-8")).hexdigest()


def _claude_usage_identity(org: Any, email: Any) -> str:
    """Bind Claude usage to its organization UUID and email address."""

    org_value = str(org or "")
    email_value = str(email or "")
    return "%s|%s" % (org_value, email_value) if org_value else email_value


def _provider_key(provider: str, slot: str) -> ProviderSlotKey:
    return ProviderSlotKey(str(provider), str(slot))


_CACHE_FIELDS = (
    "observed_at", "windows", "probe_allowed", "source", "direct_reason",
    "last_usage_probe_at", "direct_observation_clock",
    "direct_observation_started_at",
)
_CLAUDE_BLOCKED_TOKEN_FIELDS = (
    "blocked_access_token_digest", "blocked_access_token_identity",
    "blocked_access_token_reason", "blocked_access_token_at",
)
# A credential can be refreshed in place.  A bounded block is only a retry
# damper for confirmed authentication failures, never durable identity truth.
CLAUDE_BLOCKED_TOKEN_TTL_SECONDS = 3600.0
# cSwap's per-account usage age is telemetry, not a direct observation.  It
# has a fixed short authority window independent of the wider direct-cache
# policy grace period.
CLAUDE_ROSTER_USAGE_FRESHNESS_SECONDS = 900.0
_LATCH_INVALIDATION_FIELDS = _CACHE_FIELDS
_DEADLINE_FIELDS = (
    "until_wall",
    "boot_id",
    "process_clock_id",
    "mono_at_write",
    "original_duration",
    # Round-2 fields are removed during migration/expiry.
    "until_mono",
    "epoch",
)


def _invalidate_usage_cache(entry: Dict[str, Any], identity: Optional[str]) -> None:
    """Drop only cached usage when a physical slot changes account identity."""

    if not identity:
        return
    digest = _identity_digest(identity)
    previous = entry.get("cache_identity")
    if previous is not None and previous != digest:
        for field in _CACHE_FIELDS:
            entry.pop(field, None)
        entry.pop("reason", None)
        outcomes = dict(entry.get("call_outcomes") or {})
        outcomes.pop("direct", None)
        entry["call_outcomes"] = outcomes
    entry["cache_identity"] = digest


def _clear_handoff_usage_observation(
    entry: Dict[str, Any], identity: str, generation: int, now: float,
) -> Dict[str, Any]:
    """Make a moved Claude observation visible only as handoff provenance.

    The bytes are deliberately not policy-readable: a direct response made
    before a credential changed homes cannot prove capacity at the new slot.
    Keeping its provenance is useful for status/debugging, while removing the
    normal cache fields makes the next scheduler pass re-probe it.
    """

    moved = dict(entry)
    observed_at = number(moved.get("observed_at"))
    had_usage = bool(_ledger_windows(moved)) and observed_at is not None
    for field in _CACHE_FIELDS:
        moved.pop(field, None)
    moved.pop("source", None)
    # The old direct cadence belongs to the old occupant.  Do not let it turn
    # the next lane tick into a false "interval" denial for the new one.
    _clear_deadline(moved, "direct")
    moved["cache_identity"] = _identity_digest(identity)
    moved["handoff_generation"] = generation
    moved["handoff_at"] = float(now)
    if had_usage:
        moved["handoff_observation"] = {"observed_at": observed_at}
    else:
        moved.pop("handoff_observation", None)
    return moved


def _reattribute_claude_lane_usage(
    state: Dict[str, Any], before_bindings: Dict[str, Dict[str, Any]],
    changed_slots: Sequence[Tuple[str, str]], now: float, log: Log,
) -> None:
    """Move lane usage by credential identity, then force fresh proof.

    Claude's probe ledger is physically keyed (``"1"``, ``"2"``), whereas
    lane bindings are keyed by the credential digest.  A lane exchange must
    therefore take a snapshot before the binding re-key, match each landed
    digest to its old slot (or its digest-owned store observation), and only
    then invalidate the moved reading for policy until a direct re-probe.
    """

    ledger = _probe_ledger(state, "claude")
    slots = [(str(slot), str(home)) for slot, home in changed_slots]
    if not slots:
        return
    bindings = state.get("claudeLaneBindings") or {}
    before_by_digest: Dict[str, Tuple[str, Dict[str, Any]]] = {}
    old_entries: Dict[str, Dict[str, Any]] = {}
    for slot, home in slots:
        entry = dict(_physical_ledger_entry(ledger, _provider_key("claude", slot)))
        old_entries[slot] = entry
        binding = before_bindings.get(home) or {}
        digest = str(binding.get("digest") or "")
        if digest:
            before_by_digest[digest] = (slot, entry)

    generation = int(state.get("claudeUsageHandoffGeneration", 0)) + 1
    state["claudeUsageHandoffGeneration"] = generation
    reattributed = 0
    invalidated = 0
    cache_path = CONFIG_ROOT / "claude-usage-cache.json"
    cache = load_json(cache_path, {})
    cache = cache if isinstance(cache, dict) else {}
    cache_before = {str(home): dict(entry) for home, entry in cache.items()
                    if isinstance(entry, dict)}

    for slot, home in slots:
        binding = bindings.get(home) or {}
        digest = str(binding.get("digest") or "")
        identity = _claude_usage_identity(
            binding.get("organizationUuid"), binding.get("email"),
        )
        source = before_by_digest.get(digest)
        source_entry = dict(source[1]) if source is not None else dict(
            ledger.get(digest) or {}
        )
        source_cache = cache_before.get(
            next((old_home for old_home, old_binding in before_bindings.items()
                  if str(old_binding.get("digest") or "") == digest), ""),
            {},
        )
        had_observation = bool(_ledger_windows(source_entry)) or bool(
            isinstance(source_cache.get("usage"), dict)
            and isinstance(source_cache.get("observedAt"), (int, float))
        )
        ledger[slot] = _clear_handoff_usage_observation(
            source_entry, identity, generation, now,
        )
        cache_entry = dict(source_cache)
        cache_entry.update({
            "email": str(binding.get("email") or ""),
            "organizationUuid": str(binding.get("organizationUuid") or ""),
            "handoffGeneration": generation,
            "handoffAt": float(now),
        })
        cache_entry.pop("usage", None)
        cache_entry.pop("observedAt", None)
        cache_entry.pop("lastError", None)
        cache[home] = cache_entry
        if had_observation:
            reattributed += 1
        invalidated += 1

        # A non-exchange handoff parks the departing account in the store.
        # Its digest is its new address, and it too must be re-probed before
        # policy can consider it again.
        previous = before_bindings.get(home) or {}
        previous_digest = str(previous.get("digest") or "")
        if previous_digest and previous_digest not in {
            str((bindings.get(changed_home) or {}).get("digest") or "")
            for _changed_slot, changed_home in slots
        }:
            ledger[previous_digest] = _clear_handoff_usage_observation(
                old_entries[slot],
                _claude_usage_identity(
                    previous.get("organizationUuid"), previous.get("email"),
                ), generation, now,
            )

    try:
        atomic_write(cache_path, json.dumps(cache, indent=2, sort_keys=True) + "\n")
    except OSError:
        # The ledger is durable authority; presentation cache repair retries on
        # the next direct observation if a local cache write is interrupted.
        pass
    _increment_operational_counter(state, "claude_usage_cache_reattributed", reattributed)
    _increment_operational_counter(state, "claude_usage_cache_invalidated", invalidated)
    log.write(
        "Claude lane usage cache reattributed slots=%s homes=%s generation=%s"
        % (
            ",".join(slot for slot, _home in slots),
            ",".join(home for _slot, home in slots), generation,
        ),
        "INFO",
    )


def _codex_auth_snapshot(home: str) -> Tuple[Any, Optional[str]]:
    """Return this tick's validated auth payload and a content digest."""

    cached = _CODEX_AUTH_EPISODE.get(home)
    if cached is not None:
        return cached
    try:
        payload, digest = load_private_json_with_sha256(Path(home) / "auth.json")
    except (OSError, ValueError, TypeError):
        payload = None
        digest = None
    if not isinstance(payload, dict):
        payload, digest = None, None
    result = (payload, digest)
    _CODEX_AUTH_EPISODE[home] = result
    return result


def _clock_reading(clock: Clock) -> Dict[str, Any]:
    return {
        "wall": clock.now_wall(),
        "mono": clock.now_mono(),
        "boot_id": str(clock.boot_id),
        "process_clock_id": str(clock.process_clock_id),
    }


def _deadline_field(prefix: str, field: str) -> str:
    return "%s_%s" % (prefix, field)


def _clear_deadline(entry: Dict[str, Any], prefix: str) -> None:
    for field in _DEADLINE_FIELDS:
        entry.pop(_deadline_field(prefix, field), None)
    # Remove round-1/legacy names so an expired interval cannot be resurrected
    # by a subsequent process restart.
    if prefix == "backoff":
        for field in ("backoff_until", "backoff_clock", "backoff_seconds"):
            entry.pop(field, None)
    elif prefix == "direct":
        entry.pop("last_direct_clock", None)


def _set_deadline(
    entry: Dict[str, Any], prefix: str, seconds: float, reading: Dict[str, Any]
) -> None:
    duration = max(0.0, float(seconds))
    entry[_deadline_field(prefix, "until_wall")] = float(reading["wall"]) + duration
    entry[_deadline_field(prefix, "boot_id")] = str(reading["boot_id"])
    entry[_deadline_field(prefix, "process_clock_id")] = str(
        reading.get("process_clock_id", "")
    )
    entry[_deadline_field(prefix, "mono_at_write")] = float(reading["mono"])
    entry[_deadline_field(prefix, "original_duration")] = duration
    entry.pop(_deadline_field(prefix, "until_mono"), None)
    entry.pop(_deadline_field(prefix, "epoch"), None)


def _deadline_active(
    entry: Dict[str, Any], prefix: str, reading: Dict[str, Any]
) -> bool:
    """Use process-local monotonic elapsed; otherwise use the wall deadline."""

    until_wall = number(entry.get(_deadline_field(prefix, "until_wall")))
    boot_id = entry.get(_deadline_field(prefix, "boot_id"))
    process_clock_id = entry.get(_deadline_field(prefix, "process_clock_id"))
    mono_at_write = number(entry.get(_deadline_field(prefix, "mono_at_write")))
    original_duration = number(entry.get(_deadline_field(prefix, "original_duration")))

    # One-way legacy migration. Old state has only a wall deadline; retaining
    # that exact deadline is safer than rebasing a fresh interval.
    if until_wall is None and prefix == "backoff":
        until_wall = number(entry.get("backoff_until"))
    if until_wall is None and prefix == "direct":
        last_at = number(entry.get("last_direct_probe_at"))
        if last_at is not None:
            until_wall = last_at + DIRECT_PROBE_MIN_SECONDS

    if until_wall is None:
        _clear_deadline(entry, prefix)
        return False
    if (
        boot_id == reading["boot_id"]
        and process_clock_id == reading["process_clock_id"]
        and mono_at_write is not None
        and original_duration is not None
    ):
        wall_remaining = until_wall - float(reading["wall"])
        mono_elapsed = max(0.0, float(reading["mono"]) - mono_at_write)
        mono_remaining = original_duration - mono_elapsed
        # Within one process both clocks must have elapsed.  On a split clock
        # reading monotonic elapsed is authoritative: a forward wall jump
        # cannot release early, and a backward wall jump cannot extend beyond
        # the original duration.
        remaining = min(wall_remaining, mono_remaining)
        if (wall_remaining > 0.0) != (mono_remaining > 0.0):
            remaining = mono_remaining
        active = remaining > 0.0
    else:
        # Across daemon processes (and boots) monotonic values are unrelated.
        # Never rebase a fresh interval; retain the unchanged wall deadline.
        active = float(reading["wall"]) < until_wall
    if not active:
        _clear_deadline(entry, prefix)
    return active


def _provider_gate_context_active() -> bool:
    return bool(getattr(_PROVIDER_GATE_CONTEXT, "depth", 0))


@contextlib.contextmanager
def _provider_gate_context():
    depth = int(getattr(_PROVIDER_GATE_CONTEXT, "depth", 0))
    _PROVIDER_GATE_CONTEXT.depth = depth + 1
    try:
        yield
    finally:
        _PROVIDER_GATE_CONTEXT.depth = depth


def _cached_provider_result(entry: Dict[str, Any], reason: str) -> ProviderCallResult:
    observed = number(entry.get("observed_at"))
    allowed = entry.get("probe_allowed")
    return ProviderCallResult(
        False,
        reason,
        None,
        _ledger_windows(entry),
        observed,
        allowed if isinstance(allowed, bool) else None,
    )


def _direct_observation_matches_latest_probe(entry: Any) -> bool:
    """Whether serialized usage came from this slot's latest reservation."""

    if (
        not isinstance(entry, dict)
        or entry.get("source") != "direct"
        or entry.get("direct_reason") != "success"
    ):
        return False
    outcomes = entry.get("call_outcomes")
    direct_outcome = outcomes.get("direct") if isinstance(outcomes, dict) else None
    if isinstance(direct_outcome, dict) and direct_outcome.get("reason") != "success":
        return False
    observed_at = number(entry.get("observed_at"))
    last_probe_at = number(entry.get("last_usage_probe_at"))
    return bool(
        _ledger_windows(entry)
        and observed_at is not None
        and (last_probe_at is None or observed_at >= last_probe_at)
    )


def _direct_observation_fresh(entry: Any, now: float, interval: float) -> bool:
    """The one freshness rule shared by collection policy and admission."""

    observed_at = number(entry.get("observed_at")) if isinstance(entry, dict) else None
    return bool(
        _direct_observation_matches_latest_probe(entry)
        and observed_at is not None
        and max(0.0, now - observed_at) < max(0.0, interval)
    )


def _usage_cache_due(entry: Any, now: float, interval: float) -> bool:
    """Whether the persisted direct observation needs another direct read."""

    return not _direct_observation_fresh(entry, now, interval)


def _usage_probe_due(entry: Any, now: float, interval: float) -> bool:
    """Whether the direct cadence is due, independently of policy freshness."""

    observed_at = number(entry.get("observed_at")) if isinstance(entry, dict) else None
    return not bool(
        _direct_observation_matches_latest_probe(entry)
        and observed_at is not None
        and max(0.0, now - observed_at) < max(0.0, interval)
    )


def _provider_result_is_429(value: Any) -> bool:
    if isinstance(value, tuple) and len(value) >= 3:
        # Successful JSON commonly contains innocent numeric values such as
        # ``usageAgeSeconds: 429``.  Only a failed transport result can be a
        # rate-limit response; inspect its diagnostic streams in that case.
        try:
            succeeded = int(value[0]) == 0
        except (TypeError, ValueError):
            succeeded = False
        return bool(
            not succeeded
            and re.search(r"(?:HTTP(?:\s+Error)?\s*)?\b429\b", "%s %s" % (value[1], value[2]), re.I)
        )
    return False


def _provider_result_reason(value: Any) -> str:
    """Classify command-style returned failures before they reset pacing."""

    if not isinstance(value, tuple) or len(value) < 3:
        return "success"
    try:
        return_code = int(value[0])
    except (TypeError, ValueError):
        return_code = 1
    diagnostic = "%s %s" % (value[1] or "", value[2] or "")
    if _provider_result_is_429(value):
        return "http-429"
    status = re.search(r"\bHTTP(?:\s+Error)?\s*(5\d\d)\b", diagnostic, re.I)
    if status is not None:
        return "http-%s" % status.group(1)
    if re.search(
        r"\b(?:transport|network|dns|timeout|timed out|connection|socket|"
        r"name or service not known|nodename nor servname)\b",
        diagnostic,
        re.I,
    ):
        return "transport-returned"
    if return_code != 0:
        return "returned-rc-%s" % return_code
    return "success"


def _failure_backoff_seconds(entry: Dict[str, Any], maximum: float) -> float:
    """Advance a slot's bounded 60/120/240/480/... failure series."""

    try:
        failures = max(0, int(entry.get("consecutive_failures", 0))) + 1
    except (TypeError, ValueError):
        failures = 1
    entry["consecutive_failures"] = failures
    return min(max(0.0, float(maximum)), 60.0 * (2 ** min(failures - 1, 30)))


def _merge_probe_entry(memory: Any, disk: Any) -> Dict[str, Any]:
    """Merge independently-clocked reservations, outcomes, and usage."""

    left = dict(memory) if isinstance(memory, dict) else {}
    right = dict(disk) if isinstance(disk, dict) else {}
    merged = dict(left)

    def clock_wall(value: Any) -> float:
        return (
            float(value["wall"])
            if isinstance(value, dict) and number(value.get("wall")) is not None
            else 0.0
        )

    def outcome_wall(entry: Dict[str, Any]) -> float:
        walls = [clock_wall(entry.get("last_outcome_clock"))]
        outcomes = entry.get("call_outcomes")
        if isinstance(outcomes, dict):
            walls.extend(
                clock_wall(item.get("clock"))
                for item in outcomes.values()
                if isinstance(item, dict)
            )
        return max(walls)

    def successful_observation_wall(entry: Dict[str, Any]) -> float:
        if entry.get("direct_reason") != "success":
            return 0.0
        observation_at = clock_wall(entry.get("direct_observation_clock"))
        if observation_at > 0.0:
            return observation_at
        return max(
            number(entry.get("last_usage_probe_at")) or 0.0,
            number(entry.get("observed_at")) or 0.0,
        )

    left_call_at = clock_wall(left.get("last_call_clock"))
    right_call_at = clock_wall(right.get("last_call_clock"))
    if right_call_at > left_call_at:
        for key in (
            "last_call_clock", "last_call_kind", "episode_id", "episode_kinds",
            "transaction", "cache_identity",
        ):
            if key in right:
                merged[key] = right[key]
            else:
                merged.pop(key, None)
    else:
        for key, value in right.items():
            if key not in merged:
                merged[key] = value

    outcomes: Dict[str, Any] = {}
    left_outcomes = left.get("call_outcomes")
    right_outcomes = right.get("call_outcomes")
    left_outcomes = left_outcomes if isinstance(left_outcomes, dict) else {}
    right_outcomes = right_outcomes if isinstance(right_outcomes, dict) else {}
    for kind in set(left_outcomes) | set(right_outcomes):
        left_item = left_outcomes.get(kind)
        right_item = right_outcomes.get(kind)
        left_at = clock_wall(left_item.get("clock")) if isinstance(left_item, dict) else 0.0
        right_at = clock_wall(right_item.get("clock")) if isinstance(right_item, dict) else 0.0
        selected = right_item if right_at > left_at else left_item
        if isinstance(selected, dict):
            outcomes[kind] = selected
    direct_source = right if (
        clock_wall((right_outcomes.get("direct") or {}).get("clock")) >
        clock_wall((left_outcomes.get("direct") or {}).get("clock"))
    ) else left
    if direct_source.get("cache_identity") != merged.get("cache_identity"):
        outcomes.pop("direct", None)
    if outcomes:
        merged["call_outcomes"] = outcomes
    else:
        merged.pop("call_outcomes", None)

    left_outcome_at = outcome_wall(left)
    right_outcome_at = outcome_wall(right)
    outcome_source = right if right_outcome_at > left_outcome_at else left
    for key in ("reason", "last_outcome_kind", "last_outcome_clock"):
        if key in outcome_source:
            merged[key] = outcome_source[key]
        else:
            merged.pop(key, None)

    if (outcome_source.get("cache_identity") != merged.get("cache_identity")
        and outcome_source.get("last_outcome_kind", "direct") == "direct"):
        merged.pop("reason", None)
    left_usage_at = successful_observation_wall(left)
    right_usage_at = successful_observation_wall(right)
    usage_source = right if right_usage_at > left_usage_at else left
    if max(left_usage_at, right_usage_at) > 0.0:
        for key in _CACHE_FIELDS:
            if key in usage_source:
                merged[key] = usage_source[key]
            else:
                merged.pop(key, None)
    else:
        for key in _CACHE_FIELDS:
            merged.pop(key, None)
    usage_identity = usage_source.get("cache_identity")
    merged_identity = merged.get("cache_identity")
    if (
        usage_identity is not None
        and merged_identity is not None
        and usage_identity != merged_identity
    ):
        for key in _CACHE_FIELDS:
            merged.pop(key, None)

    latest_direct_reservation = max(
        number(left.get("last_direct_probe_at")) or 0.0,
        number(right.get("last_direct_probe_at")) or 0.0,
    )
    if latest_direct_reservation:
        merged["last_direct_probe_at"] = latest_direct_reservation
    admission_generations = [
        value for value in (
            left.get("direct_admission_generation"),
            right.get("direct_admission_generation"),
        )
        if isinstance(value, int) and not isinstance(value, bool)
    ]
    if admission_generations:
        # Admission provenance belongs to the reserved request, not to the
        # response cache selected above. Generations are monotonic, so the
        # largest reservation is the only completion that can authorize a
        # current latch transition.
        merged["direct_admission_generation"] = max(admission_generations)

    deadline_names = {
        _deadline_field(prefix, field)
        for prefix in ("backoff", "direct", "switch")
        for field in _DEADLINE_FIELDS
    } | {"backoff_until", "backoff_clock", "backoff_seconds", "last_direct_clock"}
    for name in deadline_names:
        merged.pop(name, None)

    for prefix in ("backoff", "direct", "switch"):
        left_until = number(left.get(_deadline_field(prefix, "until_wall"))) or 0.0
        right_until = number(right.get(_deadline_field(prefix, "until_wall"))) or 0.0
        if prefix == "backoff":
            source = right if right_outcome_at > left_outcome_at else left
        elif prefix == "direct":
            left_at = number(left.get("last_direct_probe_at")) or 0.0
            right_at = number(right.get("last_direct_probe_at")) or 0.0
            source = right if right_at > left_at else left
        else:
            source = right if right_call_at > left_call_at else left
        source_until = number(source.get(_deadline_field(prefix, "until_wall"))) or 0.0
        if prefix == "backoff" and source_until <= 0.0 and left_until != right_until:
            source = right if right_until > left_until else left
            source_until = max(left_until, right_until)
        if source_until > 0.0:
            for field in _DEADLINE_FIELDS:
                name = _deadline_field(prefix, field)
                if name in source:
                    merged[name] = source[name]
    if outcome_source.get("reason") == "success":
        _clear_deadline(merged, "backoff")
    if "consecutive_failures" in outcome_source:
        merged["consecutive_failures"] = outcome_source["consecutive_failures"]
    else:
        merged.pop("consecutive_failures", None)
    # A clear is durable even without a subsequent successful usage request.
    cleared = max(number(item.get("blocked_access_token_cleared_through")) or 0.0
                  for item in (left, right))
    if any("blocked_access_token_cleared_through" in item for item in (left, right)):
        merged["blocked_access_token_cleared_through"] = cleared
    block_source = max((left, right), key=lambda item: number(item.get("blocked_access_token_at")) or 0.0)
    for field in _CLAUDE_BLOCKED_TOKEN_FIELDS:
        if field in block_source:
            merged[field] = block_source[field]
        else:
            merged.pop(field, None)
    blocked_at = number(merged.get("blocked_access_token_at")) or 0.0
    if ("blocked_access_token_cleared_through" in merged and cleared >= blocked_at
        or max(left_usage_at, right_usage_at) > blocked_at):
        _retire_claude_token_block(merged)
    return merged


def _physical_ledger_entry(
    ledger: Dict[str, Any], key: ProviderSlotKey
) -> Dict[str, Any]:
    """Return/migrate the one serialized entry for a physical provider slot."""

    entry = dict(ledger.get(key.slot) or {})
    for serialized, candidate in list(ledger.items()):
        if serialized == key.slot or not isinstance(candidate, dict):
            continue
        # Round-1 identity-composite entries recorded their physical slot. The
        # prefix fallback handles the same schema before that field was added.
        physical = candidate.get("slot")
        if physical != key.slot and not str(serialized).startswith(key.slot + "|"):
            continue
        entry = _merge_probe_entry(entry, candidate)
        ledger.pop(serialized, None)
    entry.pop("slot", None)
    entry.pop("identity", None)
    # Pre-I17 entries already contain only per-slot direct usage. Mark them on
    # load so an upgrade can use a still-fresh observation immediately.
    if (
        entry.get("source") is None
        and number(entry.get("observed_at")) is not None
        and _ledger_windows(entry)
    ):
        entry["source"] = "direct"
    if (
        entry.get("source") == "direct"
        and number(entry.get("observed_at")) is not None
        and _ledger_windows(entry)
        and entry.get("direct_reason") is None
        and not (
            entry.get("reason") in ("reserved", "forced")
            and (number(entry.get("last_direct_probe_at")) or 0.0)
            > (number(entry.get("observed_at")) or 0.0)
        )
    ):
        entry["direct_reason"] = "success"
    elif entry.get("direct_reason") is None and entry.get("last_outcome_kind") == "direct":
        entry["direct_reason"] = entry.get("reason")
    if entry.get("last_usage_probe_at") is None:
        if (
            entry.get("direct_reason") == "success"
            and entry.get("reason") == "success"
            and entry.get("last_call_kind") == "direct"
            and number(entry.get("last_direct_probe_at")) is not None
        ):
            entry["last_usage_probe_at"] = entry.get("last_direct_probe_at")
        elif (
            entry.get("direct_reason") == "success"
            and entry.get("source") == "direct"
            and number(entry.get("observed_at")) is not None
        ):
            entry["last_usage_probe_at"] = entry.get("observed_at")
    ledger[key.slot] = entry
    return entry


def _persist_probe_state(
    state: Dict[str, Any],
    provider: str,
    slot: str,
    entry: Dict[str, Any],
    counter_deltas: Optional[Dict[str, Any]] = None,
    operational_event: Optional[Tuple[str, float, str, str]] = None,
    control_lock: Optional[ControlLock] = None,
) -> None:
    """Atomically persist a probe reservation/result without clobbering latches."""

    handle = _acquire_persistence_lock(control_lock)
    try:
        persisted = merge_state(load_json(STATE_PATH, {}))
        disk_entry = _probe_ledger(persisted, provider).get(slot)
        combined = _merge_probe_entry(entry, disk_entry)
        _probe_ledger(persisted, provider)[slot] = combined
        _probe_ledger(state, provider)[slot] = dict(combined)
        disk_counters = _probe_counters(persisted)
        memory_counters = _probe_counters(state)
        for key in memory_counters:
            if key == "http_429_by_kind":
                disk_kinds = disk_counters.setdefault(key, {})
                memory_kinds = memory_counters.setdefault(key, {})
                delta_kinds = (counter_deltas or {}).get(key, {})
                for kind in set(disk_kinds) | set(memory_kinds) | set(delta_kinds):
                    delta = int(delta_kinds.get(kind, 0))
                    disk_kinds[kind] = max(
                        int(disk_kinds.get(kind, 0)),
                        int(memory_kinds.get(kind, 0)) - delta,
                    ) + delta
                    memory_kinds[kind] = disk_kinds[kind]
                continue
            delta = int((counter_deltas or {}).get(key, 0))
            # The caller has already applied its delta to memory. Remove that
            # local delta before comparing bases, then add it exactly once on
            # top of whichever process has the newest total.
            disk_counters[key] = max(
                disk_counters[key], memory_counters[key] - delta
            ) + delta
            memory_counters[key] = disk_counters[key]
        if operational_event is not None:
            event_type, event_at, event_provider, event_detail = operational_event
            event = record_operational_event(
                persisted, event_type, event_at, event_provider, event_detail
            )
            state_events = state.setdefault("operationalEvents", [])
            if isinstance(state_events, list):
                state_events.append(dict(event))
            _merge_operational_events(state, persisted)
        atomic_write(STATE_PATH, json.dumps(persisted, indent=2, sort_keys=True) + "\n")
    finally:
        if handle is not None:
            release_control_lock(handle)


def _provider_gate(
    state: Dict[str, Any], key: ProviderSlotKey, kind: str, config: Any,
    log: Optional[Log], clock: Clock, force: bool = False,
    identity: Optional[str] = None, phase_ready: bool = True,
    episode_id: Optional[str] = None, reserve: bool = True,
    count_denial: bool = True, control_lock: Optional[ControlLock] = None,
) -> Tuple[ProbeBudgetDecision, Dict[str, Any]]:
    """The shared preview/admission implementation for one physical key."""

    settings = _probing_config(config)
    reading = _clock_reading(clock)
    is_switch = kind == "switch"
    ledger_key = (
        ProviderSlotKey(key.provider, SWITCH_LEDGER_SLOT) if is_switch else key
    )
    ledger = _probe_ledger(state, ledger_key.provider)
    memory_entry = dict(_physical_ledger_entry(ledger, ledger_key))
    _invalidate_usage_cache(memory_entry, identity)
    is_direct = kind in DIRECT_PROVIDER_KINDS

    handle = _acquire_persistence_lock(control_lock)
    try:
        persisted = merge_state(load_json(STATE_PATH, {}))
        disk_ledger = _probe_ledger(persisted, ledger_key.provider)
        disk_entry = dict(_physical_ledger_entry(disk_ledger, ledger_key))
        _invalidate_usage_cache(disk_entry, identity)
        entry = _merge_probe_entry(memory_entry, disk_entry)
        _invalidate_usage_cache(entry, identity)

        episode_clock = entry.get("last_call_clock")
        same_episode = bool(
            episode_id
            and entry.get("episode_id") == episode_id
            and isinstance(episode_clock, dict)
            and episode_clock.get("boot_id") == reading["boot_id"]
            and episode_clock.get("process_clock_id")
            == reading["process_clock_id"]
        )
        episode_kinds = list(entry.get("episode_kinds") or [])
        denial: Optional[str] = None
        # The emergency switch lane is provider-wide and strictly budgeted.
        # Its backoff lives in a separate persisted entry, so telemetry 429s
        # cannot block it and its own outcome cannot mutate telemetry state.
        bypass_budget = force and not is_switch
        # The one-hour 429 backoff is the established account-wide hold and
        # keeps its public reason.  The shorter refresh window adds protection
        # only when a forced probe bypasses that ordinary budget, or after it
        # has elapsed.
        if not bypass_budget and _deadline_active(entry, "backoff", reading):
            denial = "backoff"
        elif (
            key.provider == "claude"
            and is_direct
            and _deadline_active(entry, "refresh_window", reading)
        ):
            denial = "refresh-window"
        elif not bypass_budget and same_episode and kind in episode_kinds:
            denial = "same-episode-kind"
        elif not bypass_budget and not same_episode:
            # A 429 belongs exactly to this physical (provider, slot). The
            # telemetry pseudo-slot is only its own call identity; it is never a
            # provider-wide backoff and cannot suppress a healthy peer slot.
            if not phase_ready:
                denial = "phase"
            else:
                last_call = entry.get("last_call_clock")
                same_tick = bool(
                    isinstance(last_call, dict)
                    and last_call.get("boot_id") == reading["boot_id"]
                    and last_call.get("process_clock_id")
                    == reading["process_clock_id"]
                    and number(last_call.get("mono")) == reading["mono"]
                )
                if is_switch and _deadline_active(entry, "switch", reading):
                    denial = "interval"
                elif is_direct:
                    interval_active = _deadline_active(entry, "direct", reading)
                    if interval_active and (
                        (
                            _direct_observation_fresh(
                                entry,
                                float(reading["wall"]),
                                observation_freshness_seconds(config, key.provider),
                            )
                            if key.provider == "codex"
                            else _direct_observation_matches_latest_probe(entry)
                        )
                        or same_tick
                    ):
                        denial = "interval"
                elif same_tick:
                    denial = "same-tick"

        counters = _probe_counters(state)
        disk_counters = _probe_counters(persisted)
        _merge_probe_counter_totals(counters, disk_counters)
        if denial is not None:
            if count_denial:
                counters["probes_skipped_budget"] += 1
                if denial == "backoff":
                    counters["backoff_active"] += 1
                if denial == "refresh-window":
                    _increment_operational_counter(
                        state, "claude_refresh_window_holds"
                    )
                    _increment_operational_counter(
                        persisted, "claude_refresh_window_holds"
                    )
            ledger[ledger_key.slot] = dict(entry)
            disk_ledger[ledger_key.slot] = dict(entry)
            persisted["probeCounters"] = counters
            state["probeCounters"] = counters
            if count_denial:
                atomic_write(
                    STATE_PATH, json.dumps(persisted, indent=2, sort_keys=True) + "\n"
                )
            return ProbeBudgetDecision(False, denial), entry

        if not reserve:
            ledger[ledger_key.slot] = dict(entry)
            return ProbeBudgetDecision(
                True, "forced" if bypass_budget else "due"
            ), entry

        entry["last_call_clock"] = dict(reading)
        entry["last_call_kind"] = kind
        if same_episode:
            episode_kinds.append(kind)
        else:
            episode_kinds = [kind]
        entry["episode_id"] = episode_id or ""
        entry["episode_kinds"] = episode_kinds
        entry.pop("transaction", None)
        if is_direct and not same_episode:
            if key.provider == "codex":
                memory_latch = (
                    ((state.get("providers") or {}).get("codex") or {})
                    .get("exhausted", {}).get(key.slot)
                )
                disk_latch = (
                    ((persisted.get("providers") or {}).get("codex") or {})
                    .get("exhausted", {}).get(key.slot)
                )
                entry["direct_admission_generation"] = max(
                    _codex_generation_high_water(state, key.slot),
                    _codex_generation_high_water(persisted, key.slot),
                    codex_latch_generation(memory_latch),
                    codex_latch_generation(disk_latch),
                )
            _set_deadline(entry, "direct", settings["directMinIntervalSeconds"], reading)
            entry["last_direct_probe_at"] = float(reading["wall"])
            counters["probes_direct"] += 1
        if is_switch and not same_episode:
            _set_deadline(entry, "switch", SWITCH_MIN_SECONDS, reading)
            counters["probes_switch"] += 1
        if bypass_budget and not same_episode and log is not None:
            log.write(
                "FORCED provider-call bypass provider=%s slot=%s kind=%s"
                % (key.provider, key.slot, kind),
                "WARN",
            )
        entry["reason"] = "forced" if bypass_budget else "reserved"
        ledger[ledger_key.slot] = dict(entry)
        disk_ledger[ledger_key.slot] = dict(entry)
        persisted["probeCounters"] = counters
        state["probeCounters"] = counters
        atomic_write(STATE_PATH, json.dumps(persisted, indent=2, sort_keys=True) + "\n")
        return ProbeBudgetDecision(
            True, "forced" if bypass_budget else "due"
        ), entry
    finally:
        if handle is not None:
            release_control_lock(handle)


def provider_call(
    state: Dict[str, Any],
    key: ProviderSlotKey,
    kind: str,
    now: float,
    config: Any,
    log: Optional[Log],
    operation,
    force: bool = False,
    identity: Optional[str] = None,
    phase_ready: bool = True,
    episode_id: Optional[str] = None,
    control_lock: Optional[ControlLock] = None,
    clock: Optional[Clock] = None,
    outcome_classifier: Optional[Callable[[Any], str]] = None,
) -> ProviderCallResult:
    """Run one provider operation through the physical-slot scheduler gate."""

    del now  # policy timestamps stay at callers; scheduler time comes only from Clock
    scheduler_clock = clock or SYSTEM_CLOCK
    decision, entry = _provider_gate(
        state, key, kind, config, log, scheduler_clock, force, identity,
        phase_ready, episode_id, reserve=True, count_denial=True,
        control_lock=control_lock,
    )
    if not decision.allowed:
        return _cached_provider_result(entry, decision.reason)

    try:
        with _provider_gate_context():
            value = operation()
    except BaseException as error:
        reason = (
            "http-429"
            if isinstance(error, urllib.error.HTTPError) and error.code == 429
            else "http-%s" % error.code
            if isinstance(error, urllib.error.HTTPError)
            else "transport:%s" % error
        )
        _record_provider_call_outcome(
            state, key, kind, config, reason, scheduler_clock, control_lock
        )
        raise

    reason = (
        outcome_classifier(value)
        if outcome_classifier is not None
        else _provider_result_reason(value)
    )
    _record_provider_call_outcome(
        state, key, kind, config, reason, scheduler_clock, control_lock
    )
    return ProviderCallResult(True, reason, value)


def _record_provider_call_outcome(
    state: Dict[str, Any], key: ProviderSlotKey, kind: str, config: Any,
    reason: str, clock: Clock, control_lock: Optional[ControlLock] = None,
    resets_at: Optional[str] = None,
) -> None:
    """Persist the outcome for provider_call; no provider primitive lives here."""

    reading = _clock_reading(clock)
    ledger_key = (
        ProviderSlotKey(key.provider, SWITCH_LEDGER_SLOT) if kind == "switch" else key
    )
    ledger = _probe_ledger(state, ledger_key.provider)
    entry = dict(_physical_ledger_entry(ledger, ledger_key))
    entry["reason"] = reason
    entry["last_outcome_kind"] = kind
    entry["last_outcome_clock"] = dict(reading)
    outcomes = dict(entry.get("call_outcomes") or {})
    outcomes[kind] = {"reason": reason, "clock": dict(reading)}
    entry["call_outcomes"] = outcomes
    if resets_at is not None:
        entry["last_resets_at"] = resets_at
    deltas: Dict[str, Any] = {}
    if reason == "http-429":
        _failure_backoff_seconds(
            entry, _probing_config(config)["directMinIntervalSeconds"]
        )
        _set_deadline(
            entry, "backoff",
            SWITCH_429_BACKOFF_SECONDS
            if kind == "switch"
            else _probing_config(config)["http429BackoffSeconds"],
            reading,
        )
        counters = _probe_counters(state)
        counters["http_429"] += 1
        by_kind = counters.setdefault("http_429_by_kind", {})
        by_kind[kind] = int(by_kind.get(kind, 0)) + 1
        deltas = {"http_429": 1, "http_429_by_kind": {kind: 1}}
        if key.provider == "claude" and kind in DIRECT_PROVIDER_KINDS:
            _set_deadline(
                entry, "refresh_window", CLAUDE_REFRESH_WINDOW_SECONDS, reading,
            )
        if kind == "switch":
            _clear_deadline(entry, "switch")
    elif reason == "success":
        _clear_deadline(entry, "backoff")
        entry["consecutive_failures"] = 0
    else:
        if kind == "switch":
            _clear_deadline(entry, "switch")
        _set_deadline(
            entry,
            "backoff",
            _failure_backoff_seconds(
                entry,
                SWITCH_MIN_SECONDS
                if kind == "switch"
                else _probing_config(config)["directMinIntervalSeconds"],
            ),
            reading,
        )
    ledger[ledger_key.slot] = entry
    event = (
        ("http_429", float(reading["wall"]), key.provider, kind)
        if reason == "http-429" else None
    )
    _persist_probe_state(
        state, ledger_key.provider, ledger_key.slot, entry, deltas, event,
        control_lock=control_lock,
    )


def direct_probe_budget(
    state: Dict[str, Any],
    key: ProviderSlotKey,
    now: float,
    config: Any,
    log: Log,
    force: bool = False,
    reserve: bool = True,
    phase_ready: bool = True,
    count_denial: bool = False,
    identity: Optional[str] = None,
    clock: Optional[Clock] = None,
) -> ProbeBudgetDecision:
    """Preview/reserve the scheduler's direct lane for ``(provider, slot)``.

    This helper never performs provider I/O. ``provider_call`` remains the sole
    network gate and re-checks the durable reservation before an operation, so
    a daemon restart or concurrent ``--once`` cannot spend it twice.
    """

    del now
    decision, _ = _provider_gate(
        state, key, "direct", config, log,
        clock or SYSTEM_CLOCK, force=force, identity=identity,
        phase_ready=phase_ready,
        reserve=reserve, count_denial=(count_denial or reserve),
    )
    if force and reserve and decision.allowed:
        log.write(
            "FORCED direct probe bypass provider=%s slot=%s"
            % (key.provider, key.slot),
            "WARN",
        )
    return decision


def record_direct_probe(
    state: Dict[str, Any],
    key: ProviderSlotKey,
    now: float,
    config: Any,
    reason: str,
    windows: Optional[Sequence[Window]] = None,
    probe_allowed: Optional[bool] = None,
    identity: Optional[str] = None,
    access_token_digest: Optional[str] = None,
    clock: Optional[Clock] = None,
    control_lock: Optional[ControlLock] = None,
) -> None:
    """Persist one direct outcome, retaining the newest valid cached usage."""

    scheduler_clock = clock or SYSTEM_CLOCK
    reading = _clock_reading(scheduler_clock)
    ledger = _probe_ledger(state, key.provider)
    entry = dict(_physical_ledger_entry(ledger, key))
    _invalidate_usage_cache(entry, identity)
    entry["reason"] = reason
    outcomes = dict(entry.get("call_outcomes") or {})
    prior_direct = outcomes.get("direct")
    if not isinstance(prior_direct, dict) or prior_direct.get("reason") != reason:
        outcomes["direct"] = {"reason": reason, "clock": dict(reading)}
    entry["call_outcomes"] = outcomes
    counter_deltas: Dict[str, Any] = {}
    if reason == "http-429":
        _failure_backoff_seconds(
            entry, _probing_config(config)["directMinIntervalSeconds"]
        )
        _set_deadline(
            entry, "backoff", _probing_config(config)["http429BackoffSeconds"],
            reading,
        )
        _probe_counters(state)["http_429"] += 1
        kinds = _probe_counters(state).setdefault("http_429_by_kind", {})
        kinds["direct"] = int(kinds.get("direct", 0)) + 1
        counter_deltas = {"http_429": 1, "http_429_by_kind": {"direct": 1}}
        if key.provider == "claude":
            _set_deadline(
                entry, "refresh_window", CLAUDE_REFRESH_WINDOW_SECONDS, reading,
            )
    elif reason == "success":
        entry["direct_reason"] = reason
        entry["direct_observation_clock"] = dict(reading)
        _clear_deadline(entry, "backoff")
        entry["consecutive_failures"] = 0
        if key.provider == "claude":
            _retire_claude_token_block(entry)
        # Codex freshness starts when the successful response is recorded,
        # using the same scheduler clock that armed the interval. Tick-start
        # ``now`` can precede the reservation enough to leave stale evidence
        # behind an interval refusal. Claude retains its existing I16 clock.
        observation_at = (
            float(reading["wall"]) if key.provider == "codex" else float(now)
        )
        entry["observed_at"] = observation_at
        if key.provider == "codex":
            entry["direct_observation_started_at"] = (
                number(entry.get("last_direct_probe_at")) or float(now)
            )
        # This is the observation corresponding to the existing I16
        # reservation; do not reset the deadline on success.
        if key.provider == "codex":
            entry.setdefault("last_direct_probe_at", observation_at)
        else:
            entry["last_direct_probe_at"] = observation_at
            entry.pop("handoff_generation", None)
            entry.pop("handoff_at", None)
            entry.pop("handoff_observation", None)
            entry.pop("handoff_probe_gate_logged", None)
        entry["last_usage_probe_at"] = observation_at
        entry["windows"] = [dataclasses.asdict(window) for window in (windows or ())]
        entry["source"] = "direct"
        if probe_allowed is not None:
            entry["probe_allowed"] = probe_allowed
    else:
        _set_deadline(
            entry, "backoff",
            _failure_backoff_seconds(
                entry, _probing_config(config)["directMinIntervalSeconds"]
            ),
            reading,
        )
    if (
        key.provider == "claude"
        # A locally absent token and a scheduler suppression are not provider
        # evidence.  Only an actual provider authentication failure may block
        # this exact digest from another request.
        and bool(DEAD_AUTH_RE.search(reason))
        and identity
        and access_token_digest
    ):
        entry["blocked_access_token_digest"] = access_token_digest
        entry["blocked_access_token_identity"] = identity or ""
        entry["blocked_access_token_reason"] = reason
        entry["blocked_access_token_at"] = float(now)
    ledger[key.slot] = entry
    event = ("http_429", float(reading["wall"]), key.provider, "direct") \
        if reason == "http-429" else None
    _persist_probe_state(
        state, key.provider, key.slot, entry, counter_deltas, event,
        control_lock=control_lock,
    )


def _valid_claude_nudge_text(value: Any) -> bool:
    """Accept one non-empty printable line and no terminal control bytes."""

    return bool(
        isinstance(value, str)
        and value
        and all(character.isprintable() for character in value)
    )


def _configured_claude_nudge_text(
    watcher: Dict[str, Any], state: Optional[Dict[str, Any]] = None,
    log: Optional[Log] = None,
) -> str:
    raw = watcher.get("nudgeText", DEFAULT_CLAUDE_NUDGE_TEXT)
    if _valid_claude_nudge_text(raw):
        return raw
    if state is not None:
        _increment_operational_counter(state, "nudge_text_rejected")
    if log is not None:
        log.write(
            "watcher.nudgeText rejected: expected one printable line; "
            "using platform default",
            "WARN",
        )
    return DEFAULT_CLAUDE_NUDGE_TEXT


def ensure_config(
    state: Optional[Dict[str, Any]] = None, log: Optional[Log] = None,
) -> Dict[str, Any]:
    if not CONFIG_PATH.exists():
        with EXAMPLE_CONFIG.open("r", encoding="utf-8") as handle:
            content = handle.read()
        atomic_write(CONFIG_PATH, content)
    config = load_json(CONFIG_PATH, None)
    if not isinstance(config, dict):
        raise RuntimeError("config is not a JSON object: %s" % CONFIG_PATH)
    # Runtime defaults also cover existing installations whose config predates
    # Inc 4/5; operators do not need to edit two hosts to turn proof on.
    alerts = config.setdefault("alerts", {})
    if isinstance(alerts, dict):
        alerts.setdefault("rawClaudeProcesses", True)
    daily = config.setdefault("dailyProof", {})
    if isinstance(daily, dict):
        daily.setdefault("enabled", True)
        daily.setdefault("timezone", "America/Mexico_City")
        daily.setdefault("hour", 9)
    watcher = config.setdefault("watcher", {})
    if isinstance(watcher, dict):
        # Destructive pane recovery is a separate, deliberately shadow-first
        # authority from ordinary account switching.
        mode = str(watcher.get("resumeMode") or "shadow").lower()
        watcher["resumeMode"] = mode if mode in ("shadow", "enforce") else "shadow"
        watcher["resumeReadyTimeoutSeconds"] = _resume_ready_timeout(watcher)
        watcher.setdefault(
            "resumeOwnedElsewhereMinutes", RESUME_OWNED_ELSEWHERE_MINUTES
        )
        watcher["nudgeText"] = _configured_claude_nudge_text(
            watcher, state=state, log=log,
        )
        watcher.setdefault("stuckSignatures", list(DEFAULT_STUCK_SIGNATURES))
        watcher.setdefault(
            "claudeWallSignatures", list(DEFAULT_CLAUDE_WALL_SIGNATURES)
        )
    claude = config.setdefault("claude", {})
    if isinstance(claude, dict):
        claude.setdefault("lanes", [])
        lanes = configured_lanes(claude)
        if lanes:
            if not sys.platform.startswith("linux"):
                raise RuntimeError("claude.lanes are supported on Linux only")
            # An irrelevant legacy laneMode must not make feature-off startup
            # fail.  Validation/defaulting begins only with exactly two lanes.
            claude["laneMode"] = lane_mode(claude)
            homes = set(resolve_claude_homes(claude))
            unknown = [str(home) for home in lanes if str(home) not in homes]
            if unknown:
                raise RuntimeError(
                    "claude.lanes must also be present in claude.homes: %s"
                    % ", ".join(unknown)
                )
        watcher = claude.setdefault("watcher", {})
        if isinstance(watcher, dict):
            watcher.setdefault(
                "authDeadSignatures", list(DEFAULT_CLAUDE_AUTH_DEAD_SIGNATURES)
            )
            watcher.setdefault("wrapperProgram", DEFAULT_CLAUDE_WRAPPER_PROGRAM)
            watcher.setdefault(
                "wrapperRecreateCommand",
                DEFAULT_CLAUDE_WRAPPER_RECREATE_COMMAND,
            )
    codex = config.setdefault("codex", {})
    if isinstance(codex, dict):
        watcher = codex.setdefault("watcher", {})
        if isinstance(watcher, dict):
            watcher.setdefault(
                "limitSignatures", list(DEFAULT_CODEX_LIMIT_SIGNATURES)
            )
    return config


def run_command(
    arguments: Sequence[str],
    env: Optional[Dict[str, str]] = None,
    timeout: float = 30.0,
) -> Tuple[int, str, str]:
    try:
        completed = subprocess.run(
            list(arguments),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            # External command output can contain arbitrary bytes; replacement
            # decoding keeps a malformed diagnostic from killing a tick.
            errors="replace",
            timeout=timeout,
            check=False,
        )
        return completed.returncode, completed.stdout, completed.stderr
    except (OSError, UnicodeDecodeError, subprocess.TimeoutExpired) as error:
        return 127, "", str(error)


def number(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def iso_epoch(value: Any) -> Optional[float]:
    """Parse provider reset timestamps without requiring Python 3.11's Z support."""

    if not isinstance(value, str):
        return None
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(normalized)
        if parsed.tzinfo is None:
            return None
        return parsed.timestamp()
    except (OverflowError, OSError, ValueError):
        return None


def _claude_home_profile(
    config: Dict[str, Any], state: Dict[str, Any], slot: str,
) -> Optional[Dict[str, Any]]:
    digest = _claude_home_access_token_digest(config, slot)
    for field in ("claudeVerifiedProfiles", "claudeLaneVerifiedProfiles"):
        profile = (state.get(field) or {}).get(slot)
        if isinstance(profile, dict) and digest and profile.get("accessTokenDigest") == digest:
            return profile
    return None


def _claude_roster_matches_token(raw: Dict[str, Any], token_digest: str) -> bool:
    """Labels cannot prove which credential produced a roster observation."""
    if raw.get("accessTokenDigest"):
        return raw["accessTokenDigest"] == token_digest
    return False


def guard_claude_identities(
    state: Dict[str, Any], now: float, log: Log, notifications_enabled: bool = True,
    clock: Optional[Clock] = None, config: Optional[Dict[str, Any]] = None,
) -> None:
    """Detect a cswap slot changing account, or two slots sharing one org.

    `cswap add` snapshots the ACTIVE keychain account into a slot; done at the
    wrong moment it can overwrite a slot with a different account or capture a
    duplicate (the identity registry that turned up `activeAccountNumber: None`
    while slot 5 was added). This surfaces both, mirroring the codex guard.
    """
    stored = state.get("claudeTelemetry") or {}
    payload = stored.get("payload") if isinstance(stored, dict) else None
    if not isinstance(payload, dict):
        # Collection owns the one telemetry call for this tick. Retrying here
        # would create a second aggregate request without an attributable slot.
        return
    registry = state["claudeIdentities"]
    accounts = payload.get("accounts")
    if not isinstance(accounts, list) or not accounts:
        return  # empty/partial response — never erase the baseline from it
    active = payload.get("activeAccountNumber")
    active_slot = str(active) if active is not None else None
    del notifications_enabled, clock
    by_org: Dict[str, Dict[str, str]] = {}
    seen_slots = set()
    for raw in accounts:
        number = raw.get("number") if isinstance(raw, dict) else None
        if not isinstance(number, int):
            continue  # a missing/non-numeric slot must not become the "None" slot
        slot = str(number)
        profile = _claude_home_profile(config or {}, state, slot)
        if _claude_home_access_token_digest(config or {}, slot):
            if profile is None:
                seen_slots.add(slot)
                registry.pop(slot, None)
                continue
            raw = profile
        org = raw.get("organizationUuid")
        email = raw.get("email") or raw.get("emailAddress")
        if not org:
            continue
        seen_slots.add(slot)
        org = str(org)
        email = str(email or "")
        by_org.setdefault(org, {})[slot] = email or slot
        previous = registry.get(slot)
        if isinstance(previous, dict) and previous.get("org") and previous["org"] != org:
            log.write(
                "Claude identity registry re-keyed slot=%s account=%s"
                % (slot, email or org),
                "INFO",
            )
        registry[slot] = {"org": org, "email": email or ""}
        entry = _physical_ledger_entry(
            _probe_ledger(state, "claude"), _provider_key("claude", slot)
        )
        _invalidate_usage_cache(entry, _claude_usage_identity(org, email))
    roster = state.get("claudeLaneAccounts") or {}
    for slot in list(registry):
        # `cswap list` can omit the active record while preserving its pointer.
        # Keep its last verified identity so the synthesized record can still
        # authenticate and reach the direct usage probe.
        identity = registry.get(slot)
        stored = False
        if isinstance(identity, dict):
            try:
                digest = account_digest(
                    str(identity.get("org") or identity.get("organizationUuid") or ""),
                    str(identity.get("email") or ""),
                )
                stored = isinstance(roster.get(digest), dict) and (
                    roster[digest].get("location") == "store"
                )
            except LaneError:
                pass
        if slot not in seen_slots and slot != active_slot and not stored:
            registry.pop(slot, None)
    for org, holders_by_slot in by_org.items():
        holders = list(holders_by_slot.items())
        if len(holders) > 1:
            message = "Claude DUPLICATE account across slots %s (org %s) — one is redundant." % (
                ", ".join(label for _slot, label in holders), org[:8],
            )
            log.write(message, "WARN")
            keep = (
                active_slot
                if any(slot == active_slot for slot, _label in holders)
                else holders[0][0]
            )
            for slot, _label in holders:
                if slot == keep:
                    continue
                state.setdefault("identityCollisions", {})["claude-org:%s:%s" % (org, slot)] = {
                    "provider": "claude", "subject": str(slot), "detail": message,
                    "command": "cswap list --json", "active": False,
                }


def _policy_actionable_windows(windows: Any, config: Dict[str, Any]) -> bool:
    """Whether confirmed usage must remain actionable despite telemetry age."""
    if not windows:
        return False
    raw_thresholds = config.get("thresholds")
    thresholds = raw_thresholds if isinstance(raw_thresholds, dict) else {}
    five_threshold = _cfg_num(thresholds, "fiveHour", 95)
    weekly_threshold = _cfg_num(thresholds, "weekly", 95)
    return any(
        isinstance(window, Window)
        and window.used_percent >= (
            five_threshold
            if window.kind == WindowKind.FIVE_HOUR
            else weekly_threshold
        )
        for window in windows
    )


def _http_probe_error(status: int) -> str:
    """Keep provider-confirmed credential failures actionable to policy."""

    if status in (401, 403):
        return "auth:http_status=%s" % status
    return "HTTP %s" % status


def resolve_claude_homes(config: Dict[str, Any]) -> List[str]:
    """Return canonical configured Claude homes, preserving their slot order."""
    raw_homes = config.get("homes") if isinstance(config, dict) else None
    if not isinstance(raw_homes, list):
        return []
    homes: List[str] = []
    seen = set()
    for value in raw_homes:
        if not isinstance(value, (str, os.PathLike)):
            continue
        try:
            home = str(Path(value).expanduser().resolve())
        except (OSError, RuntimeError, ValueError):
            continue
        if home not in seen:
            seen.add(home)
            homes.append(home)
    return homes


def _claude_lane_homes(config: Dict[str, Any]) -> Tuple[str, ...]:
    """Return configured lane homes; an empty tuple is the byte-compatible off switch."""

    try:
        return tuple(str(path) for path in configured_lanes(config))
    except LaneError:
        return tuple()


_CLAUDE_LANE_STATE_KEYS = (
    "claudeLaneBindings", "claudeLaneAccounts", "claudeStoreKeepalives",
    "claudeLaneAuthDead", "claudeLaneCounterOperations",
    "claudeLaneVerifiedProfiles", "claudeLaneDrainedHomes",
)


def _ensure_claude_lane_state(state: Dict[str, Any]) -> None:
    """Materialize lane-only schema only after the feature is enabled."""

    counters = state.setdefault("operationalCounters", {})
    for name in LANE_COUNTERS:
        counters.setdefault(name, 0)
    for name in (
        "claude_usage_cache_reattributed",
        "claude_usage_cache_invalidated",
    ):
        counters.setdefault(name, 0)
    for key in _CLAUDE_LANE_STATE_KEYS:
        state.setdefault(key, {})


def _purge_claude_lane_state(state: Dict[str, Any]) -> None:
    """Restore the pre-lanes state shape when the feature is disabled."""

    for key in _CLAUDE_LANE_STATE_KEYS:
        state.pop(key, None)
    counters = state.get("operationalCounters")
    if isinstance(counters, dict):
        for name in LANE_COUNTERS:
            counters.pop(name, None)
        counters.pop("claude_usage_cache_reattributed", None)
        counters.pop("claude_usage_cache_invalidated", None)


def _claude_access_token_digest(credential: Dict[str, Any]) -> str:
    """Return the non-secret digest used to bind cache proof to a token."""

    oauth = credential.get("claudeAiOauth") if isinstance(credential, dict) else None
    token = oauth.get("accessToken") if isinstance(oauth, dict) else None
    return hashlib.sha256(str(token or "").encode("utf-8")).hexdigest()


def _registry_equal_ignoring_volatile(left: Any, right: Any) -> bool:
    """Compare registry state without treating observation timestamps as drift."""

    if isinstance(left, dict) and isinstance(right, dict):
        keys = (set(left) | set(right)) - {"at", "updatedAt"}
        return all(
            key in left and key in right
            and _registry_equal_ignoring_volatile(left[key], right[key])
            for key in keys
        )
    if isinstance(left, (list, tuple)) and isinstance(right, (list, tuple)):
        return len(left) == len(right) and all(
            _registry_equal_ignoring_volatile(a, b) for a, b in zip(left, right)
        )
    return left == right


def _seed_claude_profile_usage(
    config: Dict[str, Any], state: Dict[str, Any], slot: str,
    credential: Dict[str, Any], profile: Dict[str, Any], now: float,
    runtime_config: Dict[str, Any], log: Optional[Log], episode_id: str,
    clock: Optional[Clock], control_lock: Optional[ControlLock],
) -> None:
    """Seed first usage within the profile's normally admitted direct episode."""
    identity = _claude_usage_identity(profile["organizationUuid"], profile["email"])
    try:
        windows, result = _claude_direct_windows(
            credential["claudeAiOauth"]["accessToken"], state, slot, now,
            runtime_config, log, identity, episode_id=episode_id,
            with_result=True, clock=clock, control_lock=control_lock,
        )
        if not result.attempted:
            return
        record_direct_probe(
            state, _provider_key("claude", slot), now, runtime_config,
            "success" if windows else "incomplete-response", windows,
            identity=identity, clock=clock, control_lock=control_lock,
        )
        if windows:
            _claude_usage_cache_from_ledger(config, state, slot)
    except urllib.error.HTTPError as error:
        # provider_call has already recorded 429/transport pacing. Only real
        # credential rejection creates the separate token-specific block.
        if error.code in (401, 403):
            record_direct_probe(
                state, _provider_key("claude", slot), now, runtime_config,
                "HTTP %s" % error.code, identity=identity,
                access_token_digest=_claude_access_token_digest(credential),
                clock=clock, control_lock=control_lock,
            )
    except (OSError, ValueError, http.client.HTTPException):
        pass


def reconcile_claude_lane_registry(
    config: Dict[str, Any], state: Dict[str, Any], now: float,
    log: Optional[Log] = None, *, runtime_config: Optional[Dict[str, Any]] = None,
    clock: Optional[Clock] = None, control_lock: Optional[ControlLock] = None,
    online: bool = False,
) -> int:
    """Rebuild the lane registry from credentials and durable store records.

    The registry was historically treated as an authority even though cSwap
    homes can be added, reordered, or repaired by hand.  It is now strictly a
    cache: live token placement comes from every configured credential file;
    store placement comes from the store files.  An identity is admitted only
    when a cached provider profile matches that *exact* token digest, or when
    the token is carried by a validated store record.  A token with neither is
    explicitly represented as unknown instead of inheriting its old slot's
    email or usage.
    """

    if not _claude_lane_homes(config):
        return 0
    _ensure_claude_lane_state(state)
    homes = resolve_claude_homes(config)
    lane_homes = set(_claude_lane_homes(config))
    old_bindings = state.get("claudeLaneBindings") or {}
    old_accounts = state.get("claudeLaneAccounts") or {}
    old_drained = state.get("claudeLaneDrainedHomes") or {}
    verified = state.get("claudeLaneVerifiedProfiles") or {}

    # Provider profile results are useful only as a digest -> identity cache;
    # their old physical slot is deliberately ignored.
    token_profiles: Dict[str, Dict[str, str]] = {}
    for profile in verified.values() if isinstance(verified, dict) else ():
        if not isinstance(profile, dict):
            continue
        token_digest = str(profile.get("accessTokenDigest") or "")
        try:
            digest = account_digest(
                str(profile.get("organizationUuid") or profile.get("org") or ""),
                str(profile.get("email") or ""),
            )
        except LaneError:
            continue
        if re.fullmatch(r"[0-9a-f]{64}", token_digest):
            token_profiles[token_digest] = {
                "digest": digest,
                "organizationUuid": str(profile.get("organizationUuid") or profile.get("org") or ""),
                "email": str(profile.get("email") or ""),
            }

    store_records: Dict[str, Dict[str, Any]] = {}
    store_tokens: Dict[str, Dict[str, str]] = {}
    store_dir = CONFIG_ROOT / "claude-store"
    try:
        store_paths = sorted(store_dir.glob("*.json"))
    except OSError:
        store_paths = []
    for path in store_paths:
        try:
            record = read_store_record(path, path.stem)
        except (LaneError, OSError, ValueError):
            continue
        digest = str(record["digest"])
        store_records[digest] = record
        token_profiles.setdefault(_claude_access_token_digest(record), {
            "digest": digest,
            "organizationUuid": str(record.get("organizationUuid") or ""),
            "email": str(record.get("email") or ""),
        })
        store_tokens[_claude_access_token_digest(record)] = token_profiles[
            _claude_access_token_digest(record)
        ]

    # Rebuild per-slot proofs as well as bindings; removed/empty homes must
    # not retain their previous occupant. token_profiles retains reusable proof.
    state["claudeLaneVerifiedProfiles"] = {}
    state["claudeVerifiedProfiles"] = {}
    bindings: Dict[str, Dict[str, Any]] = {}
    accounts: Dict[str, Dict[str, Any]] = {}
    identities: Dict[str, Dict[str, str]] = {}
    empty_homes: List[str] = []
    for index, raw_home in enumerate(homes, 1):
        home = str(Path(raw_home).resolve())
        try:
            credential = read_lane_credential(Path(home))
        except (LaneError, OSError):
            _tokens, empty = _credential_file_tokens(
                Path(home) / ".credentials.json", "claude"
            )
            if empty == "credentials-empty":
                empty_homes.append(home)
            continue
        token_digest = _claude_access_token_digest(credential)
        identity = token_profiles.get(token_digest) or store_tokens.get(token_digest)
        if identity is None and online:
            episode_id = "claude:resolve:%s:%s:%s" % (index, os.getpid(), next(_PROBE_EPISODE_SEQUENCE))
            try:
                _claude_token_email(
                    str(credential["claudeAiOauth"]["accessToken"]), now, state,
                    str(index), runtime_config or {"claude": config}, log,
                    identity="token:" + token_digest, clock=clock,
                    episode_id=episode_id, control_lock=control_lock,
                )
            except (OSError, ValueError, http.client.HTTPException):
                pass
            profile = _claude_home_profile(config, state, str(index))
            if profile and profile.get("digest"):
                identity = dict(profile)
                token_profiles[token_digest] = identity
                # Identity and first usage share one normally admitted episode.
                # Otherwise the profile reservation starves usage this tick.
                _seed_claude_profile_usage(
                    config, state, str(index), credential, identity, now,
                    runtime_config or {"claude": config}, log, episode_id,
                    clock, control_lock,
                )
        for field in ("claudeLaneVerifiedProfiles", "claudeVerifiedProfiles"):
            profiles = state.setdefault(field, {})
            profiles.pop(str(index), None)
            if identity:
                profiles[str(index)] = dict(identity, accessTokenDigest=token_digest)
        if not isinstance(identity, dict):
            if home in lane_homes:
                bindings[home] = {
                    "status": "identity-unknown", "accessTokenDigest": token_digest,
                }
            # Offline reconciliation has no authority to decide whether this is
            # a new principal.  Keep a last good cache until a live profile
            # proves a different identity; deleting it here made an unresolved
            # home erase capacity on every tick.
            continue
        digest = str(identity["digest"])
        org = str(identity["organizationUuid"])
        email = str(identity["email"])
        previous = old_bindings.get(home) if isinstance(old_bindings, dict) else None
        previous_token = (
            str(previous.get("accessTokenDigest") or "")
            if isinstance(previous, dict) else ""
        )
        changed_at = (
            number(previous.get("credentialChangedAt"))
            if isinstance(previous, dict) and previous_token == token_digest else None
        )
        changed_at = float(changed_at if changed_at is not None else now)
        identity_value = _claude_usage_identity(org, email)
        entry = _physical_ledger_entry(
            _probe_ledger(state, "claude"), _provider_key("claude", str(index))
        )
        prior_identity = str(entry.get("cache_identity") or "")
        _invalidate_usage_cache(entry, identity_value)
        if prior_identity and prior_identity != str(entry.get("cache_identity") or ""):
            changed_at = float(now)
        identities[str(index)] = {"org": org, "email": email}
        account = dict(old_accounts.get(digest) or {}) if isinstance(old_accounts, dict) else {}
        account.update({
            "digest": digest, "organizationUuid": org, "email": email,
            "accessTokenDigest": token_digest,
            "credentialChangedAt": changed_at,
            "location": "lane" if home in lane_homes else "home",
            "home": home, "slot": str(index),
        })
        accounts[digest] = account
        if home in lane_homes:
            bindings[home] = {
                "digest": digest, "organizationUuid": org, "email": email,
                "accessTokenDigest": token_digest, "credentialChangedAt": changed_at,
            }

    # Store records are durable truth even when their old drained slot was
    # renumbered or removed from config.
    for digest, record in store_records.items():
        account = dict(old_accounts.get(digest) or {}) if isinstance(old_accounts, dict) else {}
        account.update({
            "digest": digest,
            "organizationUuid": str(record.get("organizationUuid") or ""),
            "email": str(record.get("email") or ""),
            "accessTokenDigest": _claude_access_token_digest(record),
            "location": "store",
        })
        account.pop("slot", None)
        account.pop("home", None)
        accounts[digest] = account

    drained: Dict[str, Dict[str, Any]] = {
        home: {"status": "free", "at": float(now)} for home in sorted(empty_homes)
        if home not in lane_homes
    }
    claimed: set[str] = set()
    # Source-home ownership is stronger than a legacy registry entry.
    for digest, record in store_records.items():
        ownership = record.get("exclusiveOwnership") or {}
        source = str(ownership.get("sourceHome") or "") if isinstance(ownership, dict) else ""
        try:
            source = str(Path(source).resolve()) if source else ""
        except (OSError, RuntimeError, ValueError):
            source = ""
        if source not in drained or digest in claimed:
            continue
        drained[source] = {
            "digest": digest, "organizationUuid": str(record.get("organizationUuid") or ""),
            "email": str(record.get("email") or ""), "status": "drained",
            "operationId": str(ownership.get("operationId") or "legacy") if isinstance(ownership, dict) else "legacy",
            "at": float(now),
        }
        claimed.add(digest)
    # Every remaining store record gets one remaining drained home.  This is
    # deliberately independent of the previous registry: source ownership
    # wins first, then both dimensions are sorted for a stable recovery.
    free_homes = [
        home for home in sorted(drained)
        if str((drained.get(home) or {}).get("status") or "") == "free"
    ]
    for digest in sorted(store_records):
        if digest in claimed or not free_homes:
            continue
        home = free_homes.pop(0)
        record = store_records[digest]
        ownership = record.get("exclusiveOwnership") or {}
        drained[home] = {
            "digest": digest,
            "organizationUuid": str(record.get("organizationUuid") or ""),
            "email": str(record.get("email") or ""),
            "status": "drained",
            "operationId": str(ownership.get("operationId") or "legacy")
            if isinstance(ownership, dict) else "legacy",
            "at": float(now),
        }
        claimed.add(digest)

    # ``at`` describes the ownership transition, not this reconciliation
    # pass.  Retaining it makes a converged registry genuinely idempotent.
    for home, entry in drained.items():
        old = old_drained.get(home) if isinstance(old_drained, dict) else None
        if not isinstance(old, dict):
            continue
        comparable = ("digest", "organizationUuid", "email", "status", "operationId")
        if all(old.get(key) == entry.get(key) for key in comparable):
            old_at = number(old.get("at"))
            if old_at is not None:
                entry["at"] = old_at

    corrected: List[str] = []
    for field, value in (
        ("claudeLaneAccounts", accounts),
        ("claudeLaneBindings", bindings),
        ("claudeLaneDrainedHomes", drained),
    ):
        if not _registry_equal_ignoring_volatile(state.get(field), value):
            state[field] = value
            corrected.append(field)
    # Slot cache is presentation only, but it must not carry a removed slot's
    # identity into a later decision.
    current_identities = state.setdefault("claudeIdentities", {})
    for slot in [key for key in current_identities if str(key).isdigit() and int(key) <= len(homes)]:
        if str(slot) not in identities:
            current_identities.pop(slot, None)
    current_identities.update(identities)
    if corrected:
        _increment_operational_counter(state, "claude_registry_reconciled", len(corrected))
        if log is not None:
            log.write("Claude registry reconciled fields=%s" % ",".join(corrected), "INFO")
    return len(corrected)


def _locked_verified_claude_profile(
    home: str, slot: str, verified: Any,
) -> Optional[Dict[str, Any]]:
    """Return a provider proof only when it matches the locked live token."""

    profile = verified.get(str(slot)) if isinstance(verified, dict) else None
    if not isinstance(profile, dict):
        return None
    expected = str(profile.get("accessTokenDigest") or "")
    if not expected:
        return None
    try:
        with oauth_locks((Path(home),)):
            oauth = read_lane_credential(Path(home)).get("claudeAiOauth") or {}
            access_token = str(oauth.get("accessToken") or "")
    except (LaneError, OSError):
        return None
    actual = hashlib.sha256(access_token.encode("utf-8")).hexdigest()
    return profile if hmac.compare_digest(actual, expected) else None


def _locked_credential_claude_profile(home: str) -> Optional[Dict[str, Any]]:
    """Return an identity embedded beside the live token, under that token's lock."""

    try:
        with oauth_locks((Path(home),)):
            credential = read_lane_credential(Path(home))
            oauth = credential.get("claudeAiOauth") or {}
            if not isinstance(oauth, dict):
                return None
            access_token = str(oauth.get("accessToken") or "")
            email = str(credential.get("email") or oauth.get("email") or "")
            organization = str(
                credential.get("organizationUuid")
                or credential.get("organization_uuid")
                or oauth.get("organizationUuid")
                or oauth.get("organization_uuid")
                or ""
            )
        digest = account_digest(organization, email)
    except (LaneError, OSError):
        return None
    if not access_token:
        return None
    return {
        "email": email,
        "organizationUuid": organization,
        "digest": digest,
        "accessTokenDigest": hashlib.sha256(
            access_token.encode("utf-8")
        ).hexdigest(),
    }


def _probe_backed_claude_profile(
    home: str, slot: str, state: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """Bind a current token to its matching successful physical-slot evidence."""

    identity = (state.get("claudeIdentities") or {}).get(str(slot))
    if not isinstance(identity, dict):
        return None
    email = str(identity.get("email") or "")
    organization = str(
        identity.get("org") or identity.get("organizationUuid") or ""
    )
    try:
        digest = account_digest(organization, email)
    except LaneError:
        return None
    entry = _physical_ledger_entry(
        _probe_ledger(state, "claude"), _provider_key("claude", str(slot))
    )
    expected_identity = _identity_digest(
        _claude_usage_identity(organization, email)
    )
    if not expected_identity or not hmac.compare_digest(
        str(entry.get("cache_identity") or ""), expected_identity,
    ):
        return None
    outcomes = entry.get("call_outcomes") or {}
    if not any(
        isinstance(outcomes.get(kind), dict)
        and outcomes[kind].get("reason") == "success"
        for kind in ("identity", "plan", "direct", "usage")
    ):
        return None
    try:
        with oauth_locks((Path(home),)):
            oauth = read_lane_credential(Path(home)).get("claudeAiOauth") or {}
            access_token = str(oauth.get("accessToken") or "")
    except (LaneError, OSError):
        return None
    if not access_token:
        return None
    return {
        "email": email,
        "organizationUuid": organization,
        "digest": digest,
        "accessTokenDigest": hashlib.sha256(
            access_token.encode("utf-8")
        ).hexdigest(),
    }


def _claude_lane_binding_profile(
    home: str, slot: str, state: Dict[str, Any], verified: Any,
) -> Optional[Dict[str, Any]]:
    """Resolve a token-locked lane identity without trusting cSwap labels."""

    return (
        _locked_verified_claude_profile(home, slot, verified)
        or _locked_credential_claude_profile(home)
        or _probe_backed_claude_profile(home, slot, state)
    )


def _sync_claude_lane_bindings(
    config: Dict[str, Any], state: Dict[str, Any], payload: Any, now: float,
    log: Optional[Log] = None,
    bootstrap: bool = False,
    inventory_source: Optional[
        Callable[[], Dict[str, Dict[str, Any]]]
    ] = None,
) -> None:
    """Attach only provider-proven identities to physical lane slots.

    ``cswap`` retains home labels across credential swaps, so its email/org
    fields are never evidence for a lane.  `_claude_token_email` records the
    provider response for the exact physical slot; this function merely
    consumes that proof on a subsequent collection pass.
    """

    lanes = set(_claude_lane_homes(config))
    if not lanes or not isinstance(payload, dict):
        return
    mode = lane_mode(config)
    if mode == "shadow":
        if bootstrap:
            homes = resolve_claude_homes(config)
            for raw in payload.get("accounts") or []:
                if not isinstance(raw, dict):
                    continue
                try:
                    slot = int(raw.get("number"))
                    home = homes[slot - 1]
                except (IndexError, TypeError, ValueError):
                    continue
                if home in lanes:
                    continue
                _increment_operational_counter(
                    state, "lane_shadow_would_bootstrap_migrate"
                )
                if log is not None:
                    log.write(
                        "SHADOW lane: would bootstrap-migrate home=%s slot=%s"
                        % (home, slot)
                    )
        return
    homes = resolve_claude_homes(config)
    accounts = payload.get("accounts")
    if not isinstance(accounts, list):
        return
    bindings = state.setdefault("claudeLaneBindings", {})
    roster = state.setdefault("claudeLaneAccounts", {})
    verified = state.setdefault("claudeLaneVerifiedProfiles", {})
    for raw in accounts:
        if not isinstance(raw, dict):
            continue
        try:
            slot = int(raw.get("number"))
        except (TypeError, ValueError):
            continue
        home = homes[slot - 1] if 0 < slot <= len(homes) else ""
        if home not in lanes:
            continue
        profile = _claude_lane_binding_profile(home, str(slot), state, verified)
        if not isinstance(profile, dict):
            # Preserve an earlier provider binding, but never re-key it using
            # the cached roster's potentially crossed labels.  That existing
            # binding itself was established by a provider proof (handoff or a
            # previous profile), so it is safe presentation/cache evidence.
            previous = bindings.get(home)
            if isinstance(previous, dict) and previous.get("digest"):
                raw["email"] = str(previous.get("email") or "")
                raw["organizationUuid"] = str(previous.get("organizationUuid") or "")
                digest = str(previous["digest"])
                roster.setdefault(digest, {}).update({
                    "digest": digest, "email": raw["email"],
                    "organizationUuid": raw["organizationUuid"],
                    "location": "lane", "home": home, "slot": str(slot),
                    "updatedAt": now,
                })
            continue
        email = str(profile.get("email") or "")
        organization = str(profile.get("organizationUuid") or "")
        try:
            digest = account_digest(organization, email)
        except LaneError:
            continue
        verified[str(slot)] = {
            "email": email,
            "organizationUuid": organization,
            "digest": digest,
            "accessTokenDigest": str(profile.get("accessTokenDigest") or ""),
            "at": now,
        }
        bindings[home] = {
            "digest": digest, "email": email,
            "organizationUuid": organization, "at": now,
        }
        if not _claude_roster_matches_token(raw, str(profile.get("accessTokenDigest") or "")):
            raw.pop("usage", None)
            raw.pop("usageAgeSeconds", None)
            raw["usageStatus"] = "identity-unverified"
        # The in-memory roster is a presentation cache only.  Once a provider
        # proof exists, make it agree with that proof rather than poisoning the
        # next policy/direct-probe cache identity with old cswap metadata.
        raw["email"] = email
        raw["organizationUuid"] = organization
        roster.setdefault(digest, {}).update({
            "digest": digest,
            "email": email,
            "organizationUuid": organization,
            "location": "lane", "home": home, "slot": str(slot),
            "updatedAt": now,
        })
    if bootstrap and mode == "enforce":
        _bootstrap_claude_lane_store(
            config, state, payload, now, log,
            inventory_source=inventory_source,
        )


def _bootstrap_claude_lane_store(
    config: Dict[str, Any], state: Dict[str, Any], payload: Any, now: float,
    log: Optional[Log],
    control_lock: Optional["ControlLock"] = None,
    inventory_source: Optional[
        Callable[[], Dict[str, Dict[str, Any]]]
    ] = None,
) -> None:
    """Journal-migrate idle non-lane homes; live homes remain pinned owners."""

    if not isinstance(payload, dict):
        return
    lanes = set(_claude_lane_homes(config))
    homes = resolve_claude_homes(config)
    roster = state.setdefault("claudeLaneAccounts", {})
    source_inventory = inventory_source or _system_claude_inventory_source
    owned_control = control_lock is None
    control_handle = acquire_control_lock() if owned_control else control_lock
    if not getattr(control_handle, "state_was_merged", lambda _state: False)(state):
        _merge_late_control_state(state, control_handle)
    if state.get("claudeLaneDrainedHomes"):
        _validate_drained_claude_lane_homes(
            config, state, now, log or Log(LOG_PATH), source_inventory,
            control_lock=control_handle,
        )

    def migration_source_refusal(home: Path) -> Optional[str]:
        live = _live_claude_homes_from_inventory(source_inventory() or {})
        if "*" in live:
            return "live-home"
        canonical = str(home.resolve())
        if canonical in lanes:
            return "lane-home"
        if strict_claude_pointer(config) == canonical:
            return "pointer-target"
        if canonical in live:
            return "live-home"
        return None

    def verify_identity(
        access_token: str, slot: str,
        held_control: Optional["ControlLock"] = None,
    ) -> Optional[Dict[str, Any]]:
        token_digest = hashlib.sha256(access_token.encode("utf-8")).hexdigest()
        owner, outcome = _claude_token_email(
            access_token, now, state, slot, config, log or Log(LOG_PATH),
            identity="token:%s" % token_digest,
            episode_id="claude-lane-bootstrap:%s:%s" % (slot, uuid.uuid4().hex),
            clock=SYSTEM_CLOCK, with_result=True,
            control_lock=held_control or control_handle,
        )
        profile = (state.get("claudeLaneVerifiedProfiles") or {}).get(str(slot))
        if (
            (not outcome.attempted and outcome.reason != "profile-cache")
            or not owner
            or not isinstance(profile, dict)
            or not hmac.compare_digest(
                token_digest, str(profile.get("accessTokenDigest") or "")
            )
            or owner.lower() != str(profile.get("email") or "").lower()
        ):
            return None
        return {
            "email": str(profile.get("email") or ""),
            "organizationUuid": str(profile.get("organizationUuid") or ""),
        }

    manager = LaneManager(
        CONFIG_ROOT, state, verify_identity, log=log, now=lambda: now,
        persist_state=lambda _state: _persist_claude_lane_state(
            state, control_handle
        ),
        migration_source_validator=migration_source_refusal,
    )
    try:
        for raw in payload.get("accounts") or []:
            if not isinstance(raw, dict):
                continue
            try:
                slot = int(raw.get("number"))
            except (TypeError, ValueError):
                continue
            home = homes[slot - 1] if 0 < slot <= len(homes) else ""
            if not home or home in lanes:
                continue
            subject = "slot-%s" % slot
            try:
                drained = (state.get("claudeLaneDrainedHomes") or {}).get(home)
                if isinstance(drained, dict):
                    digest = str(drained.get("digest") or "")
                    subject = digest or subject
                    if drained.get("status") == "drained" and manager._is_drained(
                        Path(home)
                    ):
                        resolve_incident(
                            state, "claude", subject,
                            "lane-bootstrap-missing-account", now,
                            log or Log(LOG_PATH), notifications_enabled=False,
                            control_lock=control_handle,
                            detail="home remains validly drained",
                        )
                    # Continuous validation owns non-empty/live drained-source
                    # conflicts; neither condition is a missing account.
                    continue
                digest = manager.migrate(
                    Path(home), str(slot), reason="bootstrap",
                    control_handle=control_handle,
                )
                subject = digest
                resolve_incident(
                    state, "claude", home, "lane-migrate-live-home", now,
                    log or Log(LOG_PATH), notifications_enabled=False,
                    control_lock=control_handle,
                    detail="home drained into the exclusive lane store",
                )
                resolve_incident(
                    state, "claude", digest,
                    "lane-bootstrap-missing-account", now,
                    log or Log(LOG_PATH), notifications_enabled=False,
                    control_lock=control_handle,
                    detail="provider-verified migration completed",
                )
                resolve_incident(
                    state, "claude", "slot-%s" % slot,
                    "lane-bootstrap-missing-account", now,
                    log or Log(LOG_PATH), notifications_enabled=False,
                    control_lock=control_handle,
                    detail="provider-verified migration completed",
                )
            except LiveHomeMigrationRefused as error:
                if log is not None:
                    open_incident(
                        state, "claude", home, "lane-migrate-live-home", "live-home",
                        str(error), "wait for all Claude processes on this home to exit",
                        None, now, log, notifications_enabled=False,
                        control_lock=control_handle,
                    )
            except (LaneError, OSError) as error:
                # A roster member that is neither live in a lane nor
                # Historical context removed
                # a guessed bind from cswap's cached labels.
                if log is not None:
                    open_incident(
                        state, "claude", subject,
                        "lane-bootstrap-missing-account", "unusable",
                        "provider-verified roster account has neither lane nor store: %s"
                        % error,
                        "subswitchctl status", None, now, log,
                        notifications_enabled=False,
                        control_lock=control_handle,
                    )
                if isinstance(error, LaneJournalPending):
                    break
    finally:
        if owned_control:
            release_control_lock(control_handle)


def _validate_drained_claude_lane_homes(
    config: Dict[str, Any], state: Dict[str, Any], now: float, log: Log,
    inventory_source: Callable[[], Dict[str, Dict[str, Any]]],
    control_lock: Optional["ControlLock"] = None,
) -> None:
    """Quarantine a drained migration source until it is empty and idle."""

    if not _claude_lane_homes(config) or lane_mode(config) != "enforce":
        return
    live_homes = _live_claude_homes_from_inventory(inventory_source() or {})
    manager = LaneManager(
        CONFIG_ROOT, state, lambda *_args: None, log=log, now=lambda: now,
    )
    for home, conflict in manager.validate_drained_sources(live_homes).items():
        if conflict:
            open_incident(
                state, "claude", home, "lane-drained-home-reoccupied",
                "ownership-conflict",
                "drained home has a live Claude process or non-empty OAuth record",
                "stop the process and restore the empty-token record", None,
                now, log, notifications_enabled=False,
                control_lock=control_lock,
            )
        else:
            resolve_incident(
                state, "claude", home, "lane-drained-home-reoccupied",
                now, log, notifications_enabled=False,
                control_lock=control_lock,
                detail="drained home is empty and process-free again",
            )


def _pin_claude_pointer_to_lane_a(
    config: Dict[str, Any], state: Dict[str, Any], snapshot: ProviderSnapshot,
) -> ProviderSnapshot:
    """Make lane A the sole launch pointer while keeping slots physical-home keyed."""

    lanes = _claude_lane_homes(config)
    if not lanes:
        return snapshot
    homes = resolve_claude_homes(config)
    if lanes[0] not in homes:
        return snapshot
    atomic_write(CONFIG_ROOT / "claude-current", lanes[0] + "\n", 0o600)
    slot = str(homes.index(lanes[0]) + 1)
    telemetry = state.get("claudeTelemetry")
    payload = telemetry.get("payload") if isinstance(telemetry, dict) else None
    if isinstance(payload, dict):
        payload["activeAccountNumber"] = int(slot)
    return dataclasses.replace(snapshot, active_account_id=slot)


def _claude_home_access_token(config: Dict[str, Any], slot: str, now: float) -> Optional[str]:
    """Read only an unexpired access token from this slot's own credential file.

    Refresh tokens deliberately never cross this boundary.  A malformed,
    missing, or expired credential produces no fallback identity and therefore
    leaves the account UNKNOWN.
    """
    try:
        index = int(slot) - 1
    except (TypeError, ValueError):
        return None
    homes = resolve_claude_homes(config)
    if index < 0 or index >= len(homes):
        return None
    path = Path(homes[index]) / ".credentials.json"
    try:
        payload = load_private_json(path)
    except (OSError, ValueError):
        return None
    oauth = payload.get("claudeAiOauth") if isinstance(payload, dict) else None
    oauth = oauth if isinstance(oauth, dict) else payload if isinstance(payload, dict) else {}
    token = oauth.get("accessToken") or oauth.get("access_token")
    expires = oauth.get("expiresAt") or oauth.get("expires_at")
    if not isinstance(token, str) or not token:
        return None
    if isinstance(expires, (int, float)):
        expiry = float(expires) / 1000.0 if float(expires) > 10_000_000_000 else float(expires)
        if expiry <= now + 60.0:
            return None
    return token


def _claude_home_access_token_digest(
    config: Dict[str, Any], slot: str,
) -> Optional[str]:
    """Return a non-secret identity for this slot's current access token."""

    try:
        index = int(slot) - 1
    except (TypeError, ValueError):
        return None
    homes = resolve_claude_homes(config)
    if index < 0 or index >= len(homes):
        return None
    try:
        payload = load_private_json(Path(homes[index]) / ".credentials.json")
    except (OSError, ValueError):
        return None
    oauth = payload.get("claudeAiOauth") if isinstance(payload, dict) else None
    oauth = oauth if isinstance(oauth, dict) else payload if isinstance(payload, dict) else {}
    token = oauth.get("accessToken") or oauth.get("access_token")
    if not isinstance(token, str) or not token:
        return None
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _retire_claude_token_block(entry: Dict[str, Any]) -> None:
    blocked_at = number(entry.get("blocked_access_token_at")) or 0.0
    entry["blocked_access_token_cleared_through"] = max(
        number(entry.get("blocked_access_token_cleared_through")) or 0.0, blocked_at,
    )
    for field in _CLAUDE_BLOCKED_TOKEN_FIELDS:
        entry.pop(field, None)


def _clear_claude_direct_token_block(
    state: Optional[Dict[str, Any]], slot: str, token_digest: Optional[str],
) -> None:
    """Clear a token block once that exact token has live profile evidence."""

    if not isinstance(state, dict) or not token_digest:
        return
    entry = _physical_ledger_entry(
        _probe_ledger(state, "claude"), _provider_key("claude", slot)
    )
    if hmac.compare_digest(
        str(entry.get("blocked_access_token_digest") or ""), token_digest,
    ):
        _retire_claude_token_block(entry)


def _claude_direct_token_is_blocked(
    state: Dict[str, Any], slot: str, token_digest: Optional[str], now: float,
    identity: Optional[str] = None,
) -> bool:
    """Whether a recent, identity-bound provider auth failure blocks a token.

    Legacy digest-only blocks cannot establish that the current credential is
    the failed principal, so they are removed and allowed to recover.
    """

    if not token_digest:
        return False
    entry = _physical_ledger_entry(
        _probe_ledger(state, "claude"), _provider_key("claude", slot)
    )
    blocked_at = number(entry.get("blocked_access_token_at"))
    identity_outcome = (entry.get("call_outcomes") or {}).get("identity") or {}
    success_at = number((identity_outcome.get("clock") or {}).get("wall"))
    if (
        entry.get("blocked_access_token_digest") != token_digest
        or not identity or entry.get("blocked_access_token_identity") != identity
        or blocked_at is None
        or not 0 <= now - blocked_at < CLAUDE_BLOCKED_TOKEN_TTL_SECONDS
        or (identity_outcome.get("reason") == "success"
            and (success_at is None or success_at > blocked_at))
    ):
        _retire_claude_token_block(entry)
        return False
    return True


def _ledger_windows(entry: Any) -> Tuple[Window, ...]:
    """Deserialize cached usage from a probe-ledger entry, failing closed."""

    if not isinstance(entry, dict):
        return tuple()
    windows: List[Window] = []
    for raw in entry.get("windows") or []:
        if not isinstance(raw, dict):
            continue
        try:
            raw_kind = raw["kind"]
            kind = raw_kind if isinstance(raw_kind, WindowKind) else WindowKind(str(raw_kind))
            windows.append(
                Window(
                    str(raw["name"]),
                    float(raw["used_percent"]),
                    kind,
                    float(raw["resets_at"])
                    if isinstance(raw.get("resets_at"), (int, float)) else None,
                )
            )
        except (KeyError, TypeError, ValueError):
            return tuple()
    return tuple(windows)


def _ledger_cache_valid(
    entry: Any, config: Dict[str, Any], now: float,
    freshness_seconds: Optional[float] = None,
    runtime_config: Optional[Dict[str, Any]] = None,
    provider: str = "",
) -> bool:
    windows = _ledger_windows(entry)
    observed_at = number(entry.get("observed_at")) if isinstance(entry, dict) else None
    stale_max = (
        max(0.0, float(freshness_seconds))
        if freshness_seconds is not None
        else observation_freshness_seconds(runtime_config or {}, provider)
    )
    return bool(
        windows
        and isinstance(entry, dict)
        and entry.get("source") == "direct"
        and observed_at is not None
        and (
            max(0.0, now - observed_at) <= stale_max
            or _policy_actionable_windows(windows, config)
        )
    )


def _direct_outcome_reason(entry: Any) -> Any:
    """Return the newest direct-call outcome without reclassifying usage."""

    outcomes = entry.get("call_outcomes") if isinstance(entry, dict) else None
    direct = outcomes.get("direct") if isinstance(outcomes, dict) else None
    if isinstance(direct, dict):
        return direct.get("reason")
    return entry.get("direct_reason") if isinstance(entry, dict) else None


def _claude_normalized_usage_windows(usage: Any) -> Tuple[Window, ...]:
    """Deserialize the Linux cswap usage shape into policy windows."""

    if not isinstance(usage, dict):
        return tuple()
    windows: List[Window] = []
    for key, name, kind in (
        ("fiveHour", "fiveHour", WindowKind.FIVE_HOUR),
        ("sevenDay", "sevenDay", WindowKind.WEEKLY),
    ):
        raw = usage.get(key)
        pct = number(raw.get("pct")) if isinstance(raw, dict) else None
        if pct is not None:
            windows.append(Window(name, pct, kind, iso_epoch(raw.get("resetsAt"))))
    scoped = usage.get("scoped")
    for raw in scoped if isinstance(scoped, list) else []:
        pct = number(raw.get("pct")) if isinstance(raw, dict) else None
        if pct is None:
            continue
        windows.append(Window(
            "scoped:%s" % str(raw.get("name") or "scoped"),
            pct,
            WindowKind.WEEKLY,
            iso_epoch(raw.get("resetsAt")),
        ))
    return tuple(windows)


def _probe_error_from_reason(reason: Any) -> Optional[str]:
    raw = str(reason or "")
    if raw == "http-429":
        return "HTTP 429"
    if raw.startswith("http-"):
        return "HTTP %s" % raw.split("-", 1)[1]
    if raw.startswith("transport:") or raw in (
        "no-usable-token", "incomplete-response"
    ):
        return raw.replace("-", " ")
    return None


# Accounts whose usage read last failed for TRANSPORT reasons, mapped to
# {"error": text, "at": when}. A DNS failure or a timeout is evidence about the
# network, not about the account: the credential was never presented, so nothing
# was learned about it. Keeping the two apart is what stops "the machine lost
# DNS" from being reported as "N of your accounts are broken, check them".
#
# Measured 2026-08-14: an 18-minute network outage (09:12-09:31 CST) made all
# five accounts unreadable and sent five separate "Check it" alerts, none of
# which had anything to check. That wording is the same one a genuinely dead
# refresh token produces, where the action IS a re-login — so the alert had come
# to mean two opposite things. Over the preceding three weeks the same logs held
# 906 DNS failures and 57 other transport errors, arriving in multi-hour bursts.
#
# STICKY, deliberately. The first version cleared this every pass, which made the
# whole feature inert: a transport failure sets a 120s fetch backoff while the
# poll is 60s, so every other tick made no request, wrote no flag, and fell
# through to the per-account "Check it" path — and since the per-account fuse
# (300s) is shorter than the network fuse (600s), the wrong alerts deterministic-
# ally won the race. The flag has to answer "is the network down NOW", which must
# outlive the backoff it creates. Entries are removed by POSITIVE evidence (a
# successful read, or an HTTP status, which means we were answered), and expire
# after `transportLatchMaxSeconds` so a flag can never be stuck on forever.
_CLAUDE_UNREACHABLE: Dict[str, Dict[str, Any]] = {}

# Any alert that needs a HUMAN is re-sent on this interval until the problem
# clears. A single message that scrolls away is not a reminder.
ALERT_REALERT_SECONDS = 21600.0  # 6h
# When NOTHING delivered, the clock above is deliberately not advanced — but the
# retry still has to be paced. A configured alert command runs inline, so retrying
# every 60s poll could push a
# tick past the watchdog's silence threshold and manufacture a "DAEMON WEDGED".
UNDELIVERED_RETRY_SECONDS = 900.0  # 15m
# How many alert DELIVERIES one tick may attempt. Each costs an alert command (10s
# timeout) inline in the tick. Five
# dark accounts re-alerting together measured ~600s in a single tick, twice the
# watchdog's silence threshold, so a burst of true alerts could manufacture a
# false "daemon wedged". Whatever is skipped is not lost: no clock advances for
# it, so it goes out on the next tick.
MAX_ALERTS_PER_TICK = 3
_ALERT_BUDGET: Dict[str, int] = {"remaining": MAX_ALERTS_PER_TICK}
# Exceptions that mean "we never reached the endpoint". HTTPError is deliberately
# absent: it is handled earlier. A 401 confirms auth death; 403 is transport
# pressure and 429 is endpoint pressure. ValueError is absent too — malformed
# JSON means we were answered.
_TRANSPORT_ERRORS = (
    urllib.error.URLError,
    http.client.HTTPException,
    TimeoutError,
    OSError,
)
CLAUDE_USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
CLAUDE_OAUTH_BETA = "oauth-2025-04-20"
# Per-account Codex usage, read with THAT home's own token.
#
# This is the authority for Codex. Each request is authenticated with the
# access token belonging to the home being measured; no CLI is launched and no
# credential is copied or refreshed by the daemon.
CODEX_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"


def _credential_file_tokens(
    path: Path, provider: str,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Read one local credential and classify only certain local auth death."""

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError):
        return None, "credentials-empty"
    if not isinstance(data, dict):
        return None, "credentials-empty"
    raw = data.get("claudeAiOauth") if provider == "claude" else data.get("tokens")
    tokens = raw if isinstance(raw, dict) else {}
    access_name = "accessToken" if provider == "claude" else "access_token"
    refresh_name = "refreshToken" if provider == "claude" else "refresh_token"
    if not tokens.get(access_name) and not tokens.get(refresh_name):
        return tokens, "credentials-empty"
    return tokens, None


def _claude_slot_home(slot: str, config: Dict[str, Any]) -> str:
    """Resolve a roster slot to the credential home Claude Code owns."""

    homes = resolve_claude_homes(config)
    try:
        index = int(slot) - 1
    except (TypeError, ValueError):
        index = -1
    if 0 <= index < len(homes):
        return homes[index]
    return ""


def _unbound_stored_claude_roster_account(
    config: Dict[str, Any], state: Dict[str, Any], slot: str,
) -> Optional[Tuple[str, Dict[str, Any]]]:
    """Assign an otherwise-unrepresented store record to an empty roster slot.

    A handoff can leave the old physical slot pointing at a drained digest that
    has since become a lane, while its outgoing store record has no ``slot`` or
    surviving identity-cache entry.  The empty non-lane roster positions are
    still the durable presentation capacity for those records.  Match the
    records and positions deterministically after excluding every store record
    that already has a stronger drained-home, identity, explicit-slot, or
    source-home proof.
    """

    claude_config = config.get("claude") if isinstance(config, dict) else None
    if not isinstance(claude_config, dict):
        claude_config = config
    homes = resolve_claude_homes(claude_config)
    lane_homes = set(_claude_lane_homes(claude_config))
    roster = state.get("claudeLaneAccounts") or {}
    drained_homes = state.get("claudeLaneDrainedHomes") or {}
    identities = state.get("claudeIdentities") or {}
    if not isinstance(roster, dict) or not isinstance(drained_homes, dict):
        return None

    records: Dict[str, Dict[str, Any]] = {}
    source_homes: Dict[str, str] = {}
    for digest, account in roster.items():
        if not isinstance(account, dict) or account.get("location") != "store":
            continue
        digest = str(digest)
        try:
            record = read_store_record(
                CONFIG_ROOT / "claude-store" / (digest + ".json"), digest,
            )
        except (LaneError, OSError, ValueError):
            continue
        ownership = record.get("exclusiveOwnership")
        if not isinstance(ownership, dict) or ownership.get("state") != "store":
            continue
        records[digest] = account
        try:
            source_homes[digest] = str(Path(str(ownership.get("sourceHome") or "")).resolve())
        except (OSError, RuntimeError, ValueError):
            source_homes[digest] = ""
    if not records:
        return None

    claimed: set[str] = set()
    unresolved_slots: List[str] = []
    for index, home in enumerate(homes, 1):
        home = str(Path(home).resolve())
        physical_slot = str(index)
        if home in lane_homes:
            continue
        drained = drained_homes.get(home)
        drained_digest = str(drained.get("digest") or "") if isinstance(drained, dict) else ""
        if drained_digest in records:
            claimed.add(drained_digest)
            continue
        identity = identities.get(physical_slot) if isinstance(identities, dict) else None
        if isinstance(identity, dict):
            try:
                identity_digest = account_digest(
                    str(identity.get("org") or identity.get("organizationUuid") or ""),
                    str(identity.get("email") or ""),
                )
            except LaneError:
                identity_digest = ""
            if identity_digest in records:
                claimed.add(identity_digest)
                continue
        explicit = next((
            digest for digest, account in records.items()
            if str(account.get("slot") or "") == physical_slot
        ), "")
        if explicit:
            claimed.add(explicit)
            continue
        source = next((
            digest for digest, source_home in source_homes.items()
            if source_home == home
        ), "")
        if source:
            claimed.add(source)
            continue
        _tokens, empty = _credential_file_tokens(Path(home) / ".credentials.json", "claude")
        if empty == "credentials-empty":
            unresolved_slots.append(physical_slot)

    candidates = sorted(digest for digest in records if digest not in claimed)
    try:
        candidate = candidates[unresolved_slots.index(str(slot))]
    except (ValueError, IndexError):
        return None
    return candidate, records[candidate]


def _stored_claude_roster_account(
    config: Dict[str, Any], state: Optional[Dict[str, Any]], slot: str,
) -> Optional[Dict[str, Any]]:
    """Return the store roster record represented by an intentionally drained slot.

    A migration leaves a valid, deliberately tokenless credential in its former
    physical roster home.  That home is an address for the stored identity, not
    an account the legacy per-home collector may authenticate.  Keep the proof
    state-owned: cached roster labels and an arbitrary empty credential alone
    must never invent a stored account.
    """

    if not isinstance(state, dict):
        return None
    # Collection receives the Claude subsection, while the tick scheduler
    # receives the complete daemon config.  Both address the same physical
    # roster slots, so normalize here before resolving a drained home.
    claude_config = config.get("claude") if isinstance(config, dict) else None
    if not isinstance(claude_config, dict):
        claude_config = config
    home = _claude_slot_home(str(slot), claude_config)
    if not home:
        return None
    drained = (state.get("claudeLaneDrainedHomes") or {}).get(home)
    digest = str(drained.get("digest") or "") if isinstance(drained, dict) else ""
    account = (state.get("claudeLaneAccounts") or {}).get(digest)
    if not digest:
        # A lane handoff harvest has no drained physical home: the same lane
        # immediately receives its target token. Its original cSwap slot is
        # still provider-proven in the identity registry, and that identity
        # is the durable address for the outgoing store record.
        identity = (state.get("claudeIdentities") or {}).get(str(slot))
        if isinstance(identity, dict):
            try:
                candidate = account_digest(
                    str(identity.get("org") or identity.get("organizationUuid") or ""),
                    str(identity.get("email") or ""),
                )
            except LaneError:
                candidate = ""
            candidate_account = (state.get("claudeLaneAccounts") or {}).get(candidate)
            if isinstance(candidate_account, dict) and candidate_account.get("location") == "store":
                try:
                    record = read_store_record(
                        CONFIG_ROOT / "claude-store" / (candidate + ".json"), candidate,
                    )
                    ownership = record.get("exclusiveOwnership") or {}
                    if ownership.get("state") == "store":
                        digest, account = candidate, candidate_account
                except (LaneError, OSError):
                    pass
    if not isinstance(account, dict) or account.get("location") != "store":
        # Be tolerant of state written between the store commit and the drained
        # home acknowledgement: the empty record plus a valid store ownership
        # record is the same intentional representation, not an auth failure.
        _tokens, empty = _credential_file_tokens(
            Path(home) / ".credentials.json", "claude"
        )
        if empty != "credentials-empty":
            return None
        digest, account = "", None
        for candidate, roster in (state.get("claudeLaneAccounts") or {}).items():
            if not isinstance(roster, dict) or roster.get("location") != "store":
                continue
            try:
                record = read_store_record(
                    CONFIG_ROOT / "claude-store" / (str(candidate) + ".json"),
                    str(candidate),
                )
            except (LaneError, OSError):
                continue
            ownership = record.get("exclusiveOwnership")
            if not isinstance(ownership, dict):
                continue
            try:
                source_home = str(Path(str(ownership.get("sourceHome") or "")).resolve())
            except (OSError, RuntimeError, ValueError):
                continue
            if source_home == home and ownership.get("state") == "store":
                digest, account = str(candidate), roster
                break
        if not isinstance(account, dict):
            unbound = _unbound_stored_claude_roster_account(config, state, str(slot))
            if unbound is None:
                return None
            digest, account = unbound
    # The drained-home entry is the durable ownership proof.  Its matching
    # empty record is intentionally not re-read here: collection must not turn
    # a known store representative into the legacy empty-token probe path.
    drained_identity = (
        {
            key: value
            for key, value in drained.items()
            if key in ("email", "organizationUuid") and value
        }
        if isinstance(drained, dict) and str(drained.get("digest") or "") == digest
        else {}
    )
    return {"digest": digest, **account, **drained_identity}


def _claude_usage_cache_from_ledger(
    config: Dict[str, Any], state: Dict[str, Any], slot: str,
) -> None:
    """Merge one successful direct observation into the local roster cache.

    The cached roster is the next tick's local-only input.  Persist the same
    ledger observation in this tick so lane slots never look stale until a
    later telemetry pass happens to render the cache.
    """

    claude_config = config.get("claude") if isinstance(config, dict) else None
    if not isinstance(claude_config, dict):
        claude_config = config
    home = _claude_slot_home(slot, claude_config)
    entry = (_probe_ledger(state, "claude").get(str(slot)) or {})
    observed_at = number(entry.get("observed_at")) if isinstance(entry, dict) else None
    windows = _ledger_windows(entry)
    if (
        not home
        or entry.get("source") != "direct"
        or entry.get("direct_reason") != "success"
        or observed_at is None
        or not windows
    ):
        return
    profile = _claude_home_profile(claude_config, state, str(slot))
    if profile and _claude_lane_homes(claude_config):
        digest = account_digest(profile["organizationUuid"], profile["email"])
        _probe_ledger(state, "claude")[digest] = {
            "accessTokenDigest": profile["accessTokenDigest"],
            **{key: value for key, value in entry.items()
            if key in _CACHE_FIELDS or key == "cache_identity"}
        }
    usage: Dict[str, Any] = {"scoped": []}
    for window in windows:
        resets_at = (
            datetime.fromtimestamp(window.resets_at, timezone.utc).isoformat().replace(
                "+00:00", "Z"
            )
            if window.resets_at is not None else None
        )
        record = {"pct": window.used_percent, "resetsAt": resets_at}
        if window.name == "fiveHour":
            usage["fiveHour"] = record
        elif window.name == "sevenDay":
            usage["sevenDay"] = record
        elif window.name.startswith("scoped:"):
            usage["scoped"].append(dict(record, name=window.name.split(":", 1)[1]))
    if "fiveHour" not in usage:
        return
    cache_path = CONFIG_ROOT / "claude-usage-cache.json"
    try:
        cached = load_json(cache_path, {})
        cache = cached if isinstance(cached, dict) else {}
        previous = cache.get(home)
        record = dict(previous) if isinstance(previous, dict) else {}
        record.update({"observedAt": observed_at, "usage": usage})
        if profile:
            record.update({key: profile[key] for key in ("email", "organizationUuid", "accessTokenDigest")})
        record.pop("lastError", None)
        cache[home] = record
        atomic_write(cache_path, json.dumps(cache, indent=2, sort_keys=True) + "\n")
    except OSError:
        # A cache write is presentation state only; the durable ledger remains
        # authoritative and a later roster render will retry the merge.
        return


def _clear_stored_claude_auth_dead_latches(
    config: Dict[str, Any], state: Dict[str, Any],
) -> set[str]:
    """Retire legacy dead-auth evidence for every intentionally drained slot."""

    stored_slots = {
        str(slot)
        for slot, _home in enumerate(resolve_claude_homes(config), 1)
        if _stored_claude_roster_account(config, state, str(slot)) is not None
    }
    if not stored_slots:
        return stored_slots
    provider_state = state.setdefault("providers", {}).setdefault("claude", {})
    for key in ("auth_dead_accounts", "auth_dead_at"):
        by_provider = provider_state.get(key)
        entries = by_provider.get("claude") if isinstance(by_provider, dict) else None
        if isinstance(entries, dict):
            for slot in stored_slots:
                entries.pop(slot, None)
    for slot in stored_slots:
        _clear_unreachable(slot)
    return stored_slots


def reconcile_claude_drained_entries(
    config: Dict[str, Any], state: Dict[str, Any], now: float,
) -> int:
    """Compatibility entry point for the one authoritative registry rebuild."""

    return reconcile_claude_lane_registry(config, state, now)


def _stored_claude_usage(
    state: Dict[str, Any], account: Dict[str, Any], raw: Dict[str, Any],
    now: Optional[float] = None,
) -> Tuple[Optional[Dict[str, Any]], Optional[float]]:
    """Return the newest digest-owned usage, preferring its direct ledger."""

    digest = str(account.get("digest") or "")
    entry = (_probe_ledger(state, "claude").get(digest) or {}) if digest else {}
    windows = _ledger_windows(entry)
    observed_at = number(entry.get("observed_at")) if isinstance(entry, dict) else None
    if (
        entry.get("source") == "direct"
        and entry.get("direct_reason") == "success"
        and windows
        and observed_at is not None
    ):
        return _claude_usage_from_windows(windows), max(
            0.0, float(now) - observed_at,
        ) if now is not None else 0.0
    keepalive = (state.get("claudeStoreKeepalives") or {}).get(digest)
    for source in (keepalive, account, raw):
        if not isinstance(source, dict):
            continue
        usage = source.get("lastUsage") or source.get("usage")
        if isinstance(usage, dict):
            age = number(source.get("lastUsageAgeSeconds"))
            if age is None:
                age = number(source.get("usageAgeSeconds"))
            return usage, age
    return None, None


def _claude_usage_from_windows(windows: Sequence[Window]) -> Dict[str, Any]:
    """Serialize policy windows into the local roster/status usage shape."""

    usage: Dict[str, Any] = {"scoped": []}
    for window in windows:
        resets_at = (
            datetime.fromtimestamp(window.resets_at, timezone.utc).isoformat().replace(
                "+00:00", "Z"
            )
            if window.resets_at is not None else None
        )
        record = {"pct": window.used_percent, "resetsAt": resets_at}
        if window.name == "fiveHour":
            usage["fiveHour"] = record
        elif window.name == "sevenDay":
            usage["sevenDay"] = record
        elif window.name.startswith("scoped:"):
            usage["scoped"].append(dict(
                record, name=window.name.split(":", 1)[1],
            ))
    return usage


def _stored_claude_access_token(
    config: Dict[str, Any], state: Dict[str, Any], account: Dict[str, Any],
    now: float, log: Log, control_lock: Optional[ControlLock] = None,
) -> Optional[str]:
    """Read a stored account's token, refreshing its isolated record if due."""

    digest = str(account.get("digest") or "")
    if not digest:
        return None

    def read_token() -> Optional[str]:
        try:
            record = read_store_record(
                CONFIG_ROOT / "claude-store" / (digest + ".json"), digest,
            )
        except (LaneError, OSError, ValueError):
            return None
        oauth = record.get("claudeAiOauth") if isinstance(record, dict) else None
        oauth = oauth if isinstance(oauth, dict) else {}
        token = oauth.get("accessToken") or oauth.get("access_token")
        expires = oauth.get("expiresAt") or oauth.get("expires_at")
        if not isinstance(token, str) or not token:
            return None
        if isinstance(expires, (int, float)):
            expiry = float(expires)
            if expiry > 10_000_000_000:
                expiry /= 1000.0
            if expiry <= now + 60.0:
                return None
        return token

    token = read_token()
    if token:
        return token
    # The existing keepalive is the sole refresh writer.  It launches against
    # an unpointed temporary home and journals the resulting store update.
    refreshed = execute_inactive_claude_store_keepalives(
        {"claude": config}, state, log, now,
        only_digests=(digest,), force=True, control_lock=control_lock,
    )
    return read_token() if digest in refreshed else None


def _refresh_stored_claude_usage(
    config: Dict[str, Any], state: Dict[str, Any], account: Dict[str, Any],
    now: float, log: Log, runtime_config: Dict[str, Any], force: bool,
    episode_id: str, clock: Optional[Clock],
) -> Tuple[Tuple[Window, ...], Optional[str], bool]:
    """Observe one store record through its digest-keyed provider gate."""

    digest = str(account.get("digest") or "")
    identity = _claude_usage_identity(
        account.get("organizationUuid"), account.get("email"),
    )
    if not digest:
        return tuple(), "stored record has no digest", False
    token = _stored_claude_access_token(config, state, account, now, log)
    if not token:
        record_direct_probe(
            state, _provider_key("claude", digest), now, runtime_config,
            "no-usable-token", identity=identity, clock=clock,
        )
        return tuple(), "no usable stored token", False
    try:
        observation = _claude_direct_windows(
            token, state, digest, now, runtime_config, log, identity, force,
            episode_id, with_result=True, clock=clock,
        )
    except urllib.error.HTTPError as error:
        return tuple(), "HTTP %s" % error.code, False
    except _TRANSPORT_ERRORS as error:
        return tuple(), "transport: %s" % error, False
    if (
        isinstance(observation, tuple)
        and len(observation) == 2
        and isinstance(observation[1], ProviderCallResult)
    ):
        windows, result = observation
    else:
        windows, result = observation, ProviderCallResult(True, "injected")
    if not result.attempted:
        return tuple(result.cached_windows), _probe_error_from_reason(result.reason), False
    if not windows:
        record_direct_probe(
            state, _provider_key("claude", digest), now, runtime_config,
            "incomplete-response", identity=identity, clock=clock,
        )
        return tuple(), "incomplete response", False
    record_direct_probe(
        state, _provider_key("claude", digest), now, runtime_config,
        "success", windows, identity=identity, clock=clock,
    )
    log.write("Claude stored usage refreshed digest=%s" % digest[:12])
    return tuple(windows), None, True


_CLAUDE_PROFILE_CACHE: Dict[str, Tuple[float, Optional[str], Dict[str, Any]]] = {}


def _claude_profile_cache(slot: str, identity: Optional[str], now: float) -> Optional[Dict[str, Any]]:
    """Read the physical-slot profile cache, invalidating it on identity change."""

    key = str(slot)
    cached = _CLAUDE_PROFILE_CACHE.get(key)
    digest = _identity_digest(identity)
    if not cached:
        return None
    observed_at, cached_identity, data = cached
    if cached_identity != digest or not 0 <= now - observed_at <= 3600.0:
        _CLAUDE_PROFILE_CACHE.pop(key, None)
        return None
    return data


def _read_provider_bytes(response: Any) -> bytes:
    """Consume and close one provider response passed from provider_call."""

    with response:
        return response.read()


def _record_claude_lane_verified_profile(
    state: Optional[Dict[str, Any]], config: Any, slot: str, token: str,
    data: Any, now: float,
) -> Optional[Dict[str, Any]]:
    """Persist the complete provider identity tied to this exact access token."""

    claude_config = (
        config.get("claude") if isinstance(config, dict)
        and isinstance(config.get("claude"), dict) else config
    )
    if (
        not isinstance(state, dict)
        or not isinstance(claude_config, dict)
        or not isinstance(data, dict)
    ):
        return None
    account = data.get("account")
    account_data = account if isinstance(account, dict) else {}
    organization_data = (
        data.get("organization")
        if isinstance(data.get("organization"), dict) else {}
    )
    email = str(account_data.get("email") or "")
    organization = str(
        account_data.get("organizationUuid")
        or account_data.get("organization_uuid")
        or organization_data.get("uuid")
        or organization_data.get("id")
        or ""
    )
    try:
        digest = account_digest(organization, email)
    except LaneError:
        if not email:
            return None
        digest = ""
    profile = {
        "email": email,
        "organizationUuid": organization,
        "digest": digest,
        "accessTokenDigest": hashlib.sha256(token.encode("utf-8")).hexdigest(),
        "at": float(now),
    }
    live_digest = _claude_home_access_token_digest(claude_config, str(slot))
    if (_claude_slot_home(str(slot), claude_config) or live_digest) and live_digest != profile["accessTokenDigest"]:
        return None
    state.setdefault("claudeVerifiedProfiles", {})[str(slot)] = profile
    if digest and _claude_lane_homes(claude_config):
        _ensure_claude_lane_state(state)
        state["claudeLaneVerifiedProfiles"][str(slot)] = profile
    return profile


def _record_claude_lane_profile_evidence(
    state: Dict[str, Any], config: Dict[str, Any], slot: str,
    evidence: Any, now: float,
) -> Optional[Dict[str, Any]]:
    """Persist a cSwap profile result only while it still matches the home token."""

    claude_config = config.get("claude") if isinstance(config, dict) else None
    if (
        not isinstance(claude_config, dict)
        or not _claude_lane_homes(claude_config)
        or lane_mode(claude_config) != "enforce"
        or not isinstance(evidence, dict)
    ):
        return None
    email = str(evidence.get("email") or "")
    organization = str(evidence.get("organizationUuid") or "")
    token_digest = str(evidence.get("accessTokenDigest") or "")
    if not re.fullmatch(r"[0-9a-f]{64}", token_digest):
        return None
    try:
        home = resolve_claude_homes(claude_config)[int(slot) - 1]
        with oauth_locks((Path(home),)):
            oauth = read_lane_credential(Path(home)).get("claudeAiOauth") or {}
            current_digest = hashlib.sha256(
                str(oauth.get("accessToken") or "").encode("utf-8")
            ).hexdigest()
        if not hmac.compare_digest(current_digest, token_digest):
            return None
        digest = account_digest(organization, email)
    except (IndexError, LaneError, OSError, ValueError):
        return None
    profile = {
        "email": email, "organizationUuid": organization, "digest": digest,
        "accessTokenDigest": token_digest, "at": float(now),
    }
    _ensure_claude_lane_state(state)
    state["claudeLaneVerifiedProfiles"][str(slot)] = profile
    return profile


def _claude_token_email(
    token: str,
    now: float = 0.0,
    state: Optional[Dict[str, Any]] = None,
    slot: str = "profile",
    config: Any = None,
    log: Optional[Log] = None,
    identity: Optional[str] = None,
    force: bool = False,
    episode_id: Optional[str] = None,
    clock: Optional[Clock] = None,
    with_result: bool = False,
    control_lock: Optional["ControlLock"] = None,
):
    """Which account a token actually belongs to.

    The live credential store entry carries no email, and `activeAccountNumber` can go
    stale (a known ~/.claude.json drift). Attributing one account's usage to
    another slot would be worse than having no reading at all, so the live
    token is only trusted once the provider confirms whose it is.
    """
    token_digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    identity = "token:%s" % token_digest
    # Storage and admission remain physically scoped. The token tag belongs
    # only to profile-cache lookup; it must not invalidate account usage while
    # identity is unresolved.
    cached = _claude_profile_cache(slot, identity, now)
    if cached is not None:
        data = cached
        account = data.get("account") if isinstance(data, dict) else None
        email = account.get("email") if isinstance(account, dict) else None
        _record_claude_lane_verified_profile(
            state, config, str(slot), token, data, now,
        )
        if email:
            _clear_claude_direct_token_block(state, str(slot), token_digest)
        value = str(email) if email else None
        if with_result:
            return value, ProviderCallResult(False, "profile-cache")
        return value
    request = urllib.request.Request(
        "https://api.anthropic.com/api/oauth/profile",
        headers={
            "Authorization": "Bearer %s" % token,
            "anthropic-beta": CLAUDE_OAUTH_BETA,
            "User-Agent": "subswitch/1.0",
        },
    )
    result = provider_call(
        state or default_state(), _provider_key("claude", slot), "identity",
        now, config or {}, log,
        lambda: _read_provider_bytes(urllib.request.urlopen(request, timeout=10)),
        force=force, identity=None, episode_id=episode_id, clock=clock,
        control_lock=control_lock,
    )
    if not result.attempted:
        return (None, result) if with_result else None
    data = json.loads(result.value.decode())
    if not isinstance(data, dict):
        return (None, result) if with_result else None
    account = data.get("account")
    if not isinstance(account, dict):
        return (None, result) if with_result else None
    email = account.get("email")
    if not email:
        return (None, result) if with_result else None
    _CLAUDE_PROFILE_CACHE[str(slot)] = (now, _identity_digest(identity), data)
    _record_claude_lane_verified_profile(
        state, config, str(slot), token, data, now,
    )
    _clear_claude_direct_token_block(state, str(slot), token_digest)
    value = str(email)
    return (value, result) if with_result else value


# Verdicts live in `state` (persisted atomically each tick), NOT in a module
# dict. A process-only cache meant a daemon restart re-admitted a confirmed
# free account until the next successful read — and restarts happen (7 today).
# _PLAN_CACHE remains only as the store for callers that pass no state.
_PLAN_CACHE: Dict[str, Dict[str, Any]] = {}


def prune_plan_verdicts(state: Dict[str, Any], live_keys: Sequence[str]) -> None:
    """Drop verdicts for accounts that no longer exist.

    Without this, removing a lapsed slot from configuration leaves its
    DOWNGRADED verdict in state forever and the doctor FAILs permanently for an
    account that is gone.
    """
    store = state.get("planVerdicts")
    if not isinstance(store, dict):
        return
    keep = set(live_keys)
    for key in [k for k in store if k not in keep]:
        store.pop(key, None)


def _plan_store(state: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Where verdicts are kept. Prefers persisted state over process memory."""
    if state is None:
        return _PLAN_CACHE
    store = state.setdefault("planVerdicts", {})
    return store if isinstance(store, dict) else _PLAN_CACHE
_PLAN_TTL_SECONDS = 3600.0         # 1h. 6h could admit a newly lapsed account,
                                   # or exclude a resubscribed one, for most of a
                                   # working day. ~1 call/account/hour is trivial.
_PLAN_UNREADABLE_ALERT = 86400.0   # 24h unreadable is itself a signal
_PLAN_RETRY_SECONDS = 1800.0       # back off a FAILED read; a blocked endpoint
                                   # must not be retried every tick
_PLAN_STALE_EXCLUSION = 86400.0    # an exclusion nobody can re-verify must not be
                                   # permanent — release it after a day and alert

# A lapsed subscription does NOT remove the account: it becomes free tier with a
# fresh, tiny window, so "0% used" makes it the most attractive target in the
# fleet and the daemon routes work onto an account that immediately walls.
#
# The verdict is CAPABILITY-based, never intent-based. `subscription_status` is
# recorded but never triggers: a cancelled-but-not-yet-lapsed account (slot 2,
# cancelled 2026-07-27, still full Max until 2026-08-01) is paid-for capacity,
# and excluding it early would destroy capacity to protect against nothing.
#
# Tri-state on purpose. Only "downgraded" acts; "unknown" keeps the last known
# verdict and otherwise allows. Measured 2026-07-27: 2 of 6 Claude accounts were
# unreadable credential data, so treating unreadable as "not paid" would
# have removed a third of a healthy fleet.
PLAN_USABLE = "usable"
PLAN_DOWNGRADED = "downgraded"
PLAN_UNKNOWN = "unknown"


def _plan_from_signals(
    has_max: Any,
    tier: Any,
    has_pro: Any = None,
    org_type: Any = None,
) -> str:
    """Capability verdict from Claude's profile fields.

    `has_claude_max` is CORROBORATING EVIDENCE, never a standalone trigger. The
    profile carries `has_claude_max` and `has_claude_pro` as symmetric booleans,
    so a paid Claude **Pro** subscriber sends has_claude_max=false — and letting
    that alone mean "downgraded" excluded a fully paid account. Same for a Team
    seat (both flags false). That is the worst bug this feature could have: it
    destroys capacity instead of protecting it, and an all-Pro fleet would go
    fully_blocked and rotate credentials every 60s forever.

    Only POSITIVE evidence of a free/absent plan downgrades. Anything
    ambiguous is UNKNOWN, which fails open.
    """
    text = " ".join(str(value or "").lower() for value in (tier, org_type))
    # POSITIVE EVIDENCE WINS. Checking "free" first meant any contradiction —
    # has_claude_pro=true alongside a stale/odd tier string, or has_claude_max=true
    # with tier "free_tier" — excluded PAID capacity. Fail OPEN on disagreement:
    # a wrongly excluded paid account is the worst outcome this guard can produce.
    if has_max is True or has_pro is True:
        return PLAN_USABLE
    if any(word in text for word in ("max", "pro", "team", "enterprise")):
        return PLAN_USABLE
    if "free" in text:
        return PLAN_DOWNGRADED
    # NOTE: there is deliberately no "neither flag positive" downgrade branch.
    # It excluded paid orgs whose tier string simply was not in the paid word
    # list ("default", "claude_work", any future rename), and it caught nothing
    # the "free" test above misses. Pure downside — an unrecognised tier is
    # UNKNOWN, which fails open.
    return PLAN_UNKNOWN


def _claude_plan_verdict(
    token: str,
    state: Optional[Dict[str, Any]] = None,
    slot: str = "plan",
    now: float = 0.0,
    config: Any = None,
    log: Optional[Log] = None,
    identity: Optional[str] = None,
    force: bool = False,
    episode_id: Optional[str] = None,
    clock: Optional[Clock] = None,
) -> Tuple[str, Dict[str, Any]]:
    """(verdict, observed fields) for one Claude account.

    The observed fields are returned so the daemon can LOG them verbatim. Nobody
    has yet seen what these look like after a real lapse, so the logs from slot
    2 lapsing on 2026-08-01 are what will let the rule be tightened against
    reality instead of a guess.
    """
    request = urllib.request.Request(
        "https://api.anthropic.com/api/oauth/profile",
        headers={
            "Authorization": "Bearer %s" % token,
            "anthropic-beta": CLAUDE_OAUTH_BETA,
            "User-Agent": "subswitch/1.0",
        },
    )
    token_identity = "token:" + hashlib.sha256(token.encode("utf-8")).hexdigest()
    cached = _claude_profile_cache(slot, token_identity, now)
    if cached is not None:
        data = cached
    else:
        result = provider_call(
            state or default_state(), _provider_key("claude", slot), "plan",
            now, config or {}, log,
            lambda: _read_provider_bytes(urllib.request.urlopen(request, timeout=10)),
            force=force, identity=identity, episode_id=episode_id, clock=clock,
        )
        if not result.attempted:
            return PLAN_UNKNOWN, {"refusal_reason": result.reason}
        data = json.loads(result.value.decode())
        if isinstance(data, dict):
            _CLAUDE_PROFILE_CACHE[str(slot)] = (now, _identity_digest(token_identity), data)
    if not isinstance(data, dict):
        return PLAN_UNKNOWN, {}
    account = data.get("account") if isinstance(data.get("account"), dict) else {}
    org = data.get("organization") if isinstance(data.get("organization"), dict) else {}
    fields = {
        "has_claude_max": account.get("has_claude_max"),
        "has_claude_pro": account.get("has_claude_pro"),
        "rate_limit_tier": org.get("rate_limit_tier"),
        "organization_type": org.get("organization_type"),
        # Recorded for observation ONLY — never a trigger (see module note).
        "subscription_status": org.get("subscription_status"),
    }
    return (
        _plan_from_signals(
            fields["has_claude_max"], fields["rate_limit_tier"],
            fields["has_claude_pro"], fields["organization_type"],
        ),
        fields,
    )


def _codex_plan_verdict(
    home: str, now: float, auth_payload: Any = None,
) -> Tuple[str, Dict[str, Any]]:
    """(verdict, observed fields) for one Codex home — read LOCALLY.

    This deliberately does NO network call. `/backend-api/accounts/check` is
    Cloudflare-throttled and returned 403 on every single attempt (9/9 in the
    live log), so the HTTP version delivered nothing while adding up to 30s of
    blocking I/O to a 60s tick and driving a notification storm off its own
    failures.

    The id_token already in auth.json carries the plan claim. Its companion
    `chatgpt_subscription_active_until` is NOT used: it lags renewals badly (a
    live Pro account currently advertises an expiry four days in the past), and
    an inferred negative must never exclude paid capacity.

    Codex's real protection remains `allowed=false` from wham/usage, which is
    already read every tick and synthesises a blocking window.
    """
    payload = auth_payload
    if payload is None:
        payload, _ = _codex_auth_snapshot(home)
    if not isinstance(payload, dict):
        return PLAN_UNKNOWN, {}
    tokens = payload.get("tokens") or {}
    if not isinstance(tokens, dict):
        return PLAN_UNKNOWN, {}
    raw = str(tokens.get("id_token") or "")
    parts = raw.split(".")
    if len(parts) != 3:
        return PLAN_UNKNOWN, {}
    try:
        padded = parts[1] + "=" * (-len(parts[1]) % 4)
        claims = json.loads(base64.urlsafe_b64decode(padded))
    except Exception:  # noqa: BLE001 - a malformed token is UNKNOWN, never a downgrade
        return PLAN_UNKNOWN, {}
    # JWTs are bearer credentials, not a current entitlement assertion.  Do
    # not exclude an account based on an expired/future-issued local token.
    exp, iat = claims.get("exp"), claims.get("iat")
    if (not isinstance(exp, (int, float)) or float(exp) <= now
            or (isinstance(iat, (int, float)) and float(iat) > now + 60)):
        return PLAN_UNKNOWN, {"source": "id_token", "fresh": False}
    auth_claims = claims.get("https://api.openai.com/auth")
    auth_claims = auth_claims if isinstance(auth_claims, dict) else {}
    plan = auth_claims.get("chatgpt_plan_type")
    fields = {
        "chatgpt_plan_type": plan,
        # Observation only — known to lag renewals, never a trigger.
        "chatgpt_subscription_active_until": auth_claims.get(
            "chatgpt_subscription_active_until"
        ),
        "source": "id_token",
    }
    if not isinstance(plan, str) or not plan.strip():
        return PLAN_UNKNOWN, fields
    if "free" in plan.lower():
        # Reported, never acted on. Nothing in the daemon refreshes a Codex
        # home's auth.json — only the codex CLI does, when that home is USED.
        # An excluded home is never pointed to, so its token is never
        # refreshed, so it would read "free" forever with no path back. Codex
        # exclusion relies solely on `allowed=false` from wham/usage, which is
        # live, authoritative, and re-read every tick.
        fields["note"] = "local claim says free; not acted on (stale-token risk)"
        return PLAN_UNKNOWN, fields
    return PLAN_USABLE, fields


def _plan_gate(
    cache_key: str,
    label: str,
    reader,
    state: Dict[str, Any],
    now: float,
    log: Log,
    enabled: bool = True,
    notifications_enabled: bool = True,
    provider: Optional[str] = None,
    subject: Optional[str] = None,
    operator_command: Optional[str] = None,
    reset_at: Optional[float] = None,
    hostname: Optional[str] = None,
    incident_phase: bool = False,
    control_lock: Optional[ControlLock] = None,
) -> str:
    """Cached tri-state plan check with fail-open semantics.

    Returns the verdict to act on. A read failure NEVER downgrades an account —
    it reuses the last known verdict, and only raises an alert once the account
    has been unreadable for a full day, which is itself worth knowing.
    """
    if not enabled:
        return PLAN_USABLE
    # `notify` indexes state["notifications"]; a caller passing a partial state
    # must not turn a tier check into a KeyError inside the collector.
    state.setdefault("notifications", {})
    store = _plan_store(state)

    key_parts = cache_key.split("|")
    incident_provider = provider or (key_parts[0] if key_parts else "provider")
    incident_subject = subject or (key_parts[1] if len(key_parts) > 1 else cache_key)
    command = operator_command or "inspect plan for %s" % label

    def _observe(action: str, detail: str = "", observed_reset: Optional[float] = None) -> bool:
        if not incident_phase:
            return False
        observations = state.setdefault("planObservations", {})
        observations[cache_key] = {
            "action": action, "provider": incident_provider,
            "subject": incident_subject, "detail": detail, "command": command,
            "resetAt": reset_at if reset_at is not None else observed_reset,
        }
        return True

    def _open_plan(detail: str, observed_reset: Optional[float] = None) -> None:
        if _observe("open", detail, observed_reset):
            return
        try:
            open_incident(
                state, incident_provider, incident_subject, "plan-tier", "plan",
                detail, command,
                reset_at if reset_at is not None else observed_reset,
                now, log, notifications_enabled,
                hostname, control_lock,
            )
        except Exception:  # noqa: BLE001 - an alert must never break a tick
            log.write("plan alert failed for %s" % label, "WARN")

    def _resolve_plan() -> None:
        if _observe("resolve"):
            return
        try:
            resolve_incident(
                state, incident_provider, incident_subject, "plan-tier", now,
                log, notifications_enabled, hostname, control_lock,
            )
        except Exception:  # noqa: BLE001 - an alert must never break a tick
            log.write("plan resolve failed for %s" % label, "WARN")
    entry = store.setdefault(cache_key, {})
    # Stagger per account: every verdict was written in the same tick, so all
    # TTLs expired in the same tick too — up to 6 sequential 10s profile calls
    # landing on one tick that also makes switching decisions. This repo already
    # removed retired provider from the hot path for exactly that reason.
    spread = _PLAN_TTL_SECONDS * (
        int(hashlib.sha256(cache_key.encode()).hexdigest()[:8], 16) % 1000
    ) / 1000.0
    if entry.get("verdict") and now - float(entry.get("at", 0.0)) < _PLAN_TTL_SECONDS + spread:
        if str(entry["verdict"]) == PLAN_DOWNGRADED:
            _observe("open", "%s is no longer on a paid plan; excluded from rotation" % label)
        return str(entry["verdict"])
    # A FAILED read must back off too. Without this a persistently blocked
    # endpoint (observed: /accounts/check is Cloudflare-throttled) was retried
    # every single tick — three blocked HTTP calls a minute, forever, and a WARN
    # line each time drowning the log.
    if now < float(entry.get("retry_after", 0.0)):
        return str(entry.get("verdict") or PLAN_USABLE)
    try:
        verdict, fields = reader()
    except Exception as error:  # noqa: BLE001 - a tier read must never break a tick
        if _http_429_error(error):
            # provider_call already counted the 429 and armed its physical-slot
            # backoff. Endpoint pressure is not plan evidence and must not start
            # or advance an incident fuse.
            log.write("plan check throttled for %s: %s" % (label, error), "WARN")
            return str(entry.get("verdict") or PLAN_USABLE)
        entry.setdefault("unreadable_since", now)
        entry["retry_after"] = now + _PLAN_RETRY_SECONDS
        since = float(entry["unreadable_since"])
        if now - since >= _PLAN_UNREADABLE_ALERT:
            _open_plan(
                "%s plan tier unreadable for %.0fh; downgrade guard inactive"
                % (label, (now - since) / 3600.0)
            )
        log.write("plan check failed for %s: %s" % (label, error), "WARN")
        previous = str(entry.get("verdict") or PLAN_USABLE)
        # An exclusion nobody can re-verify must not become permanent: repeated
        # failures would otherwise renew the backoff forever while holding a
        # possibly-obsolete downgrade, locking a paid account out for good.
        if previous == PLAN_DOWNGRADED and now - since >= _PLAN_STALE_EXCLUSION:
            _resolve_plan()
            log.write("plan exclusion RELEASED for %s (unverifiable %.0fh)"
                      % (label, (now - since) / 3600.0), "WARN")
            entry["verdict"] = PLAN_USABLE
            return PLAN_USABLE
        return previous   # fail OPEN
    if isinstance(fields, dict) and fields.get("refusal_reason") == "backoff":
        # A provider_call refusal is the already-counted continuation of an
        # earlier 429. It is counter-only and leaves every alert timestamp and
        # incident field untouched.
        log.write("plan check backoff active for %s" % label, "WARN")
        return str(entry.get("verdict") or PLAN_USABLE)
    observed_reset = None
    if isinstance(fields, dict):
        for name in (
            "reset_at", "resets_at", "expires_at",
            "chatgpt_subscription_active_until",
        ):
            raw_reset = fields.get(name)
            if isinstance(raw_reset, (int, float)):
                observed_reset = float(raw_reset)
                break
            parsed_reset = iso_epoch(raw_reset)
            if parsed_reset is not None:
                observed_reset = parsed_reset
                break
    entry.pop("unreadable_since", None)
    entry.pop("retry_after", None)
    previous = entry.get("verdict")
    # An ambiguous reading must not ADMIT a known-free account. Only a positive
    # USABLE reading clears a downgrade; UNKNOWN leaves the exclusion standing
    # (bounded by _PLAN_STALE_EXCLUSION above, so it cannot be permanent).
    if verdict == PLAN_UNKNOWN and previous == PLAN_DOWNGRADED:
        entry["at"] = now
        # ...but an exclusion that is never RE-CONFIRMED must not be permanent.
        # A resubscribed account whose profile stops carrying the plan signal
        # would otherwise stay locked out forever on successful reads.
        confirmed = float(entry.get("downgraded_since", now))
        if now - confirmed >= _PLAN_STALE_EXCLUSION:
            _resolve_plan()
            log.write("plan exclusion RELEASED for %s (unconfirmed 24h)" % label, "WARN")
            entry.update({"verdict": PLAN_USABLE, "fields": fields})
            entry.pop("downgraded_since", None)
            return PLAN_USABLE
        entry.setdefault("downgraded_since", confirmed)
        log.write("plan check %s -> unknown; keeping prior DOWNGRADED %s"
                  % (label, json.dumps(fields, default=str)), "WARN")
        return PLAN_DOWNGRADED
    entry.update({"at": now, "verdict": verdict, "fields": fields})
    if verdict == PLAN_DOWNGRADED:
        entry["downgraded_since"] = now       # re-confirmed just now
    else:
        entry.pop("downgraded_since", None)
    # Observation: log the raw fields verbatim every time they are read, so the
    # true post-lapse shape is captured rather than guessed.
    log.write("plan check %s -> %s %s" % (label, verdict, json.dumps(fields, default=str)))
    if verdict == PLAN_DOWNGRADED and previous != PLAN_DOWNGRADED:
        _open_plan(
            "%s is no longer on a paid plan; excluded from rotation" % label,
            observed_reset,
        )
        log.write("PLAN DOWNGRADED %s — excluding from rotation %s"
                  % (label, json.dumps(fields, default=str)), "WARN")
    elif verdict == PLAN_USABLE and previous == PLAN_DOWNGRADED:
        _resolve_plan()
    return verdict


def _claude_direct_windows(
    token: str,
    state: Optional[Dict[str, Any]] = None,
    slot: str = "usage",
    now: float = 0.0,
    config: Any = None,
    log: Optional[Log] = None,
    identity: Optional[str] = None,
    force: bool = False,
    episode_id: Optional[str] = None,
    with_result: bool = False,
    clock: Optional[Clock] = None,
    control_lock: Optional[ControlLock] = None,
):
    """Fetch usage straight from the Anthropic endpoint and parse it fully.

    The schema exposes the universal windows at the TOP LEVEL (``five_hour`` /
    ``seven_day``) and per-model windows in ``limits`` (weekly_scoped→Fable).
    Both sources are read (limits preferred, top-level as backstop). A result is
    accepted ONLY if it contains the 5h session window — otherwise a response
    that omitted 5h could make a session-blocked account look healthy. Returns
    an empty tuple on an incomplete/uncertain parse, so the caller keeps the
    account UNKNOWN rather than inventing headroom.
    """
    request = urllib.request.Request(
        CLAUDE_USAGE_URL,
        headers={
            "Authorization": "Bearer %s" % token,
            "anthropic-beta": CLAUDE_OAUTH_BETA,
            "User-Agent": "subswitch/1.0",
        },
    )
    result = provider_call(
        state or default_state(), _provider_key("claude", slot), "direct",
        now, config or {}, log,
        lambda: _read_provider_bytes(urllib.request.urlopen(request, timeout=10)),
        force=force, identity=identity, episode_id=episode_id, clock=clock,
        control_lock=control_lock,
    )
    if not result.attempted:
        return (result.cached_windows, result) if with_result else result.cached_windows
    data = json.loads(result.value.decode())
    if not isinstance(data, dict):
        return (tuple(), result) if with_result else tuple()

    five: Optional[Window] = None
    weekly: Optional[Window] = None
    scoped: List[Window] = []
    limits = data.get("limits")
    for limit in limits if isinstance(limits, list) else []:
        if not isinstance(limit, dict):
            continue
        pct = number(limit.get("percent"))
        if pct is None:
            continue
        resets = iso_epoch(limit.get("resets_at"))
        kind = limit.get("kind")
        if kind == "session":
            five = Window("fiveHour", float(pct), WindowKind.FIVE_HOUR, resets)
        elif kind == "weekly_all":
            weekly = Window("sevenDay", float(pct), WindowKind.WEEKLY, resets)
        elif kind == "weekly_scoped":
            scope = limit.get("scope") if isinstance(limit.get("scope"), dict) else {}
            model = scope.get("model") if isinstance(scope.get("model"), dict) else {}
            name = model.get("display_name")
            if name:  # never invent an unidentified scoped window
                scoped.append(Window("scoped:%s" % name, float(pct), WindowKind.WEEKLY, resets))

    # Backstop from the top-level universal fields if limits omitted them.
    def _top(field: str, name: str, kind: WindowKind) -> Optional[Window]:
        block = data.get(field)
        if not isinstance(block, dict):
            return None
        pct = number(block.get("utilization"))
        if pct is None:
            return None
        return Window(name, float(pct), kind, iso_epoch(block.get("resets_at")))

    if five is None:
        five = _top("five_hour", "fiveHour", WindowKind.FIVE_HOUR)
    if weekly is None:
        weekly = _top("seven_day", "sevenDay", WindowKind.WEEKLY)

    # Keep the required session field separate from reset-evidence hygiene.
    # An idle 0% window legitimately has no active reset clock, including a
    # complete all-zero/null response immediately after a provider reset.
    parsed_windows = [
        window for window in [five, weekly, *scoped] if window is not None
    ]
    if five is None or not usage_reset_evidence_complete(parsed_windows):
        return (tuple(), result) if with_result else tuple()
    windows = [five]
    if weekly is not None:
        windows.append(weekly)
    windows.extend(scoped)
    parsed = tuple(windows)
    return (parsed, result) if with_result else parsed


def scan_invisible_claude_accounts(
    config: Dict[str, Any], state: Dict[str, Any], snapshot: ProviderSnapshot,
    now: float, log: Log, notifications_enabled: bool = True,
    control_lock: Optional[ControlLock] = None,
    runtime_config: Optional[Dict[str, Any]] = None,
    refresh_pending_slots: Optional[Sequence[str]] = None,
) -> None:
    """Alert when a Claude account stays unusable despite the direct fallback.

    The fallback recovers the observed cswap-cache glitch, but if some FUTURE
    failure mode ever escapes it (endpoint down, token expired past refresh,
    credential store locked), a good account must never sit invisible to rotation
    SILENTLY. This surfaces any account that is unavailable for longer than a
    threshold, and clears the moment it recovers.
    """
    tracked = state["claudeInvisible"]
    threshold = float(config.get("invisibleThresholdSeconds", 300))
    # A transport outage gets a LONGER fuse than a broken account. Most blips
    # clear on their own — the 2026-08-14 outage ran 18 minutes and shorter ones
    # are the norm — and an alert whose only honest instruction is "wait" costs
    # more attention than it saves.
    network_threshold = float(config.get("networkIncidentThresholdSeconds", 600))
    stale_max = observation_freshness_seconds(runtime_config or {}, "claude")
    identities = state.get("claudeIdentities", {})
    policy_auth_dead = policy_state(
        state.get("providers", {}).get("claude", {})
    ).auth_dead_accounts.get("claude", {})
    walled_slots = _claude_walled_slots(config, state, now)
    refresh_pending = {str(slot) for slot in (refresh_pending_slots or ())}
    stored_slots = {
        account.account_id for account in snapshot.accounts
        if _stored_claude_roster_account(config, state, account.account_id)
        is not None
    }
    # Resolve old legacy incidents immediately.  These subjects deliberately
    # stay physical-slot shaped for backwards-compatible incident ids.
    for slot in stored_slots:
        tracked.pop(slot, None)
        _clear_unreachable(slot)
        resolve_incident(
            state, "claude", slot, "account-unusable", now, log,
            notifications_enabled=False, control_lock=control_lock,
            detail="stored-account",
        )
    if not config.get("invisibleAccountNotify", True):
        return
    present = set()
    invisible_slots = []
    accounts_by_slot = {account.account_id: account for account in snapshot.accounts}
    for account in snapshot.accounts:
        slot = account.account_id
        present.add(slot)
        if slot in stored_slots:
            continue
        if slot in walled_slots:
            # A provider wall already owns this account's exact incident
            # and reset deadline. Refusing requests is not invisibility.
            tracked.pop(slot, None)
            resolve_incident(
                state, "claude", slot, "account-unusable", now, log,
                notifications_enabled=False, control_lock=control_lock,
                detail="classified as provider wall until %s" % _reset_label(
                    number((_claude_home_wall_latch(
                        state, walled_slots[slot], now,
                    ) or {}).get("resetAt"))
                ),
            )
            continue
        # "Invisible" mirrors the policy's UNKNOWN test — an account is unusable
        # for rotation if it errored, has no windows, OR its data is stale — not
        # only when cswap set an explicit error.
        invisible = (
            account.error is not None
            or not account.windows
            or not account.reset_evidence_complete
            or account.observed_at is None
            or (now - account.observed_at) > stale_max
        )
        if invisible and (_http_429_error(account.error) or _http_429_error(account.probe_error)):
            # Endpoint pressure is neither an account incident nor proof that a
            # Historical context removed
            continue
        if invisible and slot in refresh_pending:
            # An expiring access token with a live refresh token is a refresh
            # the daemon has already reserved, not an unusable account. This
            # RESETS any clock already accrued -- the same `pop` the walled
            # branch above does -- and the reset is safe only because
            # pendingness is bounded: `request_claude_expiry_refreshes` stops
            # naming this slot past CLAUDE_REFRESH_PENDING_MAX_SECONDS, so a
            # daemon killed mid-refresh cannot hold the clock at zero forever.
            # The clock starts once that refresh answers -- a failure reaches
            # this scan as the existing auth-401 evidence on the next tick, and
            # a run that never answered is orphaned by the runner.
            tracked.pop(slot, None)
            continue
        if invisible:
            invisible_slots.append(slot)
            if not isinstance(tracked.get(slot), dict):
                tracked[slot] = {"since": now}
        else:
            tracked.pop(slot, None)  # recovered → allow a future alert
            if slot not in policy_auth_dead:
                resolve_incident(
                    state, "claude", slot, "account-unusable", now, log,
                    notifications_enabled=False, control_lock=control_lock,
                )
    # Prune only against a snapshot that actually listed accounts. `collect_claude`
    # returns an EMPTY snapshot when cswap exits non-zero or emits invalid JSON, and
    # treating that as "every account is gone" silently reset every fuse — a dead
    # account could then never reach its threshold as long as cswap hiccupped
    # occasionally. Absence of evidence is not evidence of absence.
    if snapshot.accounts:
        for slot in list(tracked):
            if slot not in present:
                tracked.pop(slot, None)
                resolve_incident(
                    state, "claude", slot, "account-unusable", now, log,
                    notifications_enabled, control_lock=control_lock,
                )

    # COMMON-MODE COLLAPSE — accounts do not break together, networks do.
    # Two or more accounts failing in TRANSPORT is one incident with one cause.
    # Reporting it as N broken accounts is both wrong and corrosive: it teaches
    # the owner to ignore the exact wording that, on a real dead login, is the
    # signal to act.
    #
    # Only the TRANSPORT-FLAGGED accounts are folded in. An account that is dark
    # for any other reason keeps its own "Check it" even mid-outage — otherwise a
    # genuinely dead login hides behind a DNS blip, and the alert would claim
    # "the accounts are fine" while one of them is not.
    def _joined_this_outage(slot: str) -> bool:
        entry = _CLAUDE_UNREACHABLE.get(slot)
        if entry is None:
            return False
        record = tracked.get(slot)
        since = float(record.get("since", now)) if isinstance(record, dict) else now
        # Went dark around the time the transport failure appeared, rather than
        # days earlier for its own reasons.
        return float(entry.get("first_at", entry.get("at", now))) - since <= network_threshold

    state["claudeUnreachable"] = dict(_CLAUDE_UNREACHABLE)
    network_slots = [slot for slot in invisible_slots if _joined_this_outage(slot)]
    outage = len(network_slots) >= 2
    if outage:
        # Measured over the FLAGGED accounts only. Including every invisible slot
        # let one long-dead account — whose `since` is days old and never clears —
        # satisfy the fuse on the first tick of any blip and report a 192-hour
        # outage.
        starts = [
            float(tracked[slot].get("since", now))
            for slot in network_slots
            if isinstance(tracked.get(slot), dict)
        ]
        oldest = min(starts) if starts else now
        if now - oldest >= network_threshold:
            entry = _CLAUDE_UNREACHABLE.get(network_slots[0]) or {}
            message = (
                "NETWORK UNREACHABLE — %d Claude accounts unreadable for %d min (%s). "
                "Those accounts are fine and no action is needed; if it persists, check "
                "DNS/connectivity."
                % (
                    len(network_slots),
                    int((now - oldest) / 60),
                    entry.get("error", "transport failure"),
                )
            )
            log.write("CLAUDE NETWORK INCIDENT: %s" % message, "WARN")
            adopt_legacy_open_incident(
                state, "claude", "fleet", "provider-network", "transport",
                state["notifications"].get("claude-network-unreachable"),
            )
            open_incident(
                state, "claude", "fleet", "provider-network", "transport",
                "%d accounts unreadable; %s" % (
                    len(network_slots), entry.get("error", "transport failure")
                ),
                "ping -c 1 api.anthropic.com", None, now, log,
                notifications_enabled, control_lock=control_lock,
            )
    else:
        resolve_incident(
            state, "claude", "fleet", "provider-network", now, log,
            notifications_enabled, control_lock=control_lock,
        )

    for slot in invisible_slots:
        if slot in policy_auth_dead:
            continue
        # Folded into the incident above. Left deliberately UNSENT so that if the
        # network returns and this account is still dark, it raises its own
        # "Check it" on a later tick.
        if outage and slot in network_slots:
            continue
        record = tracked.get(slot)
        if not isinstance(record, dict):
            continue
        if now - float(record.get("since", now)) < threshold:
            continue
        email = (identities.get(slot) or {}).get("email") or slot
        minutes = int((now - float(record["since"])) / 60)
        message = (
            "Claude account %s (%s) has been unavailable for %d min despite the "
            "direct fallback — it cannot be used for rotation. Check it." % (slot, email, minutes)
        )
        log.write("INVISIBLE CLAUDE ACCOUNT: %s" % message, "WARN")
        iid = open_incident(
            state, "claude", slot, "account-unusable", _incident_class(account.error),
            message, "cswap list --json", _account_reset(snapshot, slot), now, log,
            notifications_enabled, control_lock=control_lock,
        )
        incident = (state.get("incidents") or {}).get(iid) or {}
        record["attemptedAt"] = incident.get("attemptedAt", now)
        if incident.get("openSent"):
            record["notifiedAt"] = now


def _run_claude_roster() -> Tuple[int, str, str]:
    """Read cswap's roster/cache without creating provider traffic."""

    if sys.platform.startswith("linux"):
        return run_command([
            sys.executable,
            str(REPO_DIR / "bin" / "claude_pointer.py"),
            "roster",
            "--json",
        ])

    cswap = shutil.which("cswap")
    if not cswap:
        return 127, "", "cswap executable not found"
    try:
        first_line = Path(cswap).read_text(encoding="utf-8").splitlines()[0]
        if not first_line.startswith("#!"):
            raise ValueError("missing interpreter shebang")
        interpreter = shlex.split(first_line[2:].strip())
        if not interpreter:
            raise ValueError("empty interpreter shebang")
        if Path(interpreter[0]).name == "env":
            resolved = shutil.which(interpreter[-1])
            if not resolved:
                raise ValueError("cswap interpreter not found")
            interpreter = [resolved]
    except (OSError, UnicodeError, ValueError, IndexError) as error:
        return 127, "", "cannot resolve cswap interpreter: %s" % error
    program = (
        "import json; "
        "from claude_swap.switcher import ClaudeAccountSwitcher; "
        "payload=ClaudeAccountSwitcher().list_accounts(json_output=True, fetch=set()); "
        "print(json.dumps(payload))"
    )
    return run_command(interpreter + ["-c", program])


def collect_claude(
    config: Dict[str, Any],
    now: float,
    log: Log,
    state: Optional[Dict[str, Any]] = None,
    telemetry: bool = True,
    runtime_config: Optional[Dict[str, Any]] = None,
    force_probes: bool = False,
    probe_slots: Optional[Sequence[str]] = None,
    clock: Optional[Clock] = None,
    lane_inventory_source: Optional[
        Callable[[], Dict[str, Dict[str, Any]]]
    ] = None,
) -> ProviderSnapshot:
    # Expire only: entries are cleared by positive evidence (see below), not by
    # the passage of one tick. This bound stops a flag surviving indefinitely for
    # an account that is never fetched again.
    if state is None:
        state = default_state()
    telemetry_fresh = False
    if state is not None and not _CLAUDE_UNREACHABLE:
        _load_unreachable(state)
    _expire_unreachable(now, _cfg_num(config, "transportLatchMaxSeconds", 900))
    if telemetry:
        # Cache-only roster discovery cannot make a provider call. Network
        # telemetry remains in the per-slot direct lane below, so an outer
        # roster failure never invents or backs off a guessed account.
        code, stdout, stderr = _run_claude_roster()
        telemetry_fresh = code == 0
        if code != 0:
            stored = state.get("claudeTelemetry") or {}
            payload = stored.get("payload") if isinstance(stored, dict) else None
            if not isinstance(payload, dict):
                log.write(
                    "Claude telemetry roster failed without cached payload: %s"
                    % stderr.strip(),
                    "WARN",
                )
                return ProviderSnapshot(provider="claude", active_account_id="", accounts=tuple())
            code, stdout, stderr = 0, json.dumps(payload), ""
            log.write("Claude telemetry roster failed; using cached roster", "WARN")
        try:
            payload = json.loads(stdout)
        except ValueError as error:
            log.write("Claude collection returned invalid JSON: %s" % error, "WARN")
            return ProviderSnapshot(provider="claude", active_account_id="", accounts=tuple())
        if telemetry_fresh:
            state["claudeTelemetry"] = {"at": now, "payload": payload}
    else:
        stored = state.get("claudeTelemetry") or {}
        payload = stored.get("payload") if isinstance(stored, dict) else None
        if not isinstance(payload, dict):
            log.write("Claude direct pass skipped: no persisted telemetry roster", "WARN")
            return ProviderSnapshot(provider="claude", active_account_id="", accounts=tuple())

    if not isinstance(payload, dict):
        log.write("Claude collection: cswap payload is not an object", "WARN")
        return ProviderSnapshot(provider="claude", active_account_id="", accounts=tuple())
    active = payload.get("activeAccountNumber")
    active_id = str(active) if active is not None else None
    accounts: List[AccountSnapshot] = []
    raw_accounts = payload.get("accounts")
    if not isinstance(raw_accounts, list):
        log.write("Claude collection: 'accounts' is %s, not a list"
                  % type(raw_accounts).__name__, "WARN")
        return ProviderSnapshot(provider="claude", active_account_id=active_id or "", accounts=tuple())
    # `cswap list` has been observed to retain its active pointer while omitting
    # that slot from its account list.  The active credential is still live
    # policy input: materialize an UNKNOWN record so the normal direct probe,
    # cache, and backoff path can establish a confirmed auth failure instead of
    # leaving the active pointer forever absent.
    raw_accounts = list(raw_accounts)
    _sync_claude_lane_bindings(config, state, payload, now, log)
    if active_id is not None and not any(
        isinstance(raw, dict) and str(raw.get("number")) == active_id
        for raw in raw_accounts
    ):
        identities = state.get("claudeIdentities", {}) if state is not None else {}
        known_identity = identities.get(active_id) if isinstance(identities, dict) else None
        known_email = known_identity.get("email") if isinstance(known_identity, dict) else None
        raw_accounts.append({
            "number": active_id,
            "active": True,
            "usageStatus": "missing",
            "email": known_email or "",
        })
    if not telemetry and probe_slots is not None:
        probe_order = {str(slot): index for index, slot in enumerate(probe_slots)}
        raw_accounts.sort(key=lambda raw: (
            probe_order.get(str(raw.get("number")), len(probe_order))
            if isinstance(raw, dict) else len(probe_order)
        ))
    for raw in raw_accounts:
        if not isinstance(raw, dict):
            continue
        identifier = str(raw.get("number"))
        stored_account = _stored_claude_roster_account(config, state, identifier)
        home_token_digest = (
            _claude_home_access_token_digest(config, identifier)
            if stored_account is None else None
        )
        verified_profile = _claude_home_profile(config, state, identifier)
        roster_identity_mismatch = bool(home_token_digest and not
            _claude_roster_matches_token(raw, home_token_digest))
        if roster_identity_mismatch:
            raw = dict(raw)
            for field in ("usage", "email", "emailAddress", "organizationUuid", "usageAgeSeconds"):
                raw.pop(field, None)
            raw["usageStatus"] = "identity-unverified"
        if home_token_digest and verified_profile:
            raw = dict(raw, email=verified_profile["email"],
                       organizationUuid=verified_profile["organizationUuid"])
        stored_probe_error = None
        stored_fresh_direct = False
        if (
            stored_account is not None
            and not telemetry
            and (probe_slots is None or identifier in probe_slots)
        ):
            _windows, stored_probe_error, stored_fresh_direct = (
                _refresh_stored_claude_usage(
                    config, state, stored_account, now, log,
                    runtime_config or {}, force_probes,
                    "claude:stored:%s:%s:%s" % (
                        stored_account.get("digest", ""), os.getpid(),
                        next(_PROBE_EPISODE_SEQUENCE),
                    ),
                    clock,
                )
            )
        if stored_account is not None:
            # Retain the roster shape for lane selection, but replace the
            # drained file's empty/cache labels with the store identity and its
            # last digest-owned usage.  This mutates persisted telemetry in the
            # same tick, so status never reports the old blank account.
            raw["usageStatus"] = "stored"
            raw["email"] = str(stored_account.get("email") or "")
            raw["organizationUuid"] = str(
                stored_account.get("organizationUuid") or ""
            )
            stored_usage, stored_age = _stored_claude_usage(
                state, stored_account, raw, now,
            )
            if stored_usage is not None:
                raw["usage"] = stored_usage
            if stored_age is not None:
                raw["usageAgeSeconds"] = stored_age
            # This slot is a store representative, not a failed credential.
            # Retire stale legacy latches before policy ranks the store record
            # as an exchange candidate in this very tick.
            provider_state = state.setdefault("providers", {}).setdefault(
                "claude", {}
            )
            for key in ("auth_dead_accounts", "auth_dead_at"):
                by_provider = provider_state.get(key)
                if isinstance(by_provider, dict):
                    entries = by_provider.get("claude")
                    if isinstance(entries, dict):
                        entries.pop(identifier, None)
            _clear_unreachable(identifier)
        episode_id = "claude:%s:%s:%s" % (
            identifier, os.getpid(), next(_PROBE_EPISODE_SEQUENCE)
        )
        status = raw.get("usageStatus")
        email = str(raw.get("email") or raw.get("emailAddress") or "")
        identity = _claude_usage_identity(raw.get("organizationUuid"), email)
        age = number(raw.get("usageAgeSeconds"))
        if not telemetry_fresh and age is not None:
            telemetry_at = number((state.get("claudeTelemetry") or {}).get("at"))
            if telemetry_at is not None:
                age += max(0.0, now - telemetry_at)
        error = None if status in ("ok", "stored") else "usageStatus=%s" % status
        probe_error = stored_probe_error or error
        probe_succeeded_at = None
        credential_home = _claude_slot_home(identifier, config)
        _, local_auth_failure = _credential_file_tokens(
            Path(credential_home) / ".credentials.json", "claude"
        ) if credential_home and stored_account is None else (None, None)
        windows: List[Window] = []
        usage = raw.get("usage") if isinstance(raw.get("usage"), dict) else {}
        if error is None:
            five = usage.get("fiveHour") if isinstance(usage.get("fiveHour"), dict) else {}
            weekly = usage.get("sevenDay") if isinstance(usage.get("sevenDay"), dict) else {}
            if number(five.get("pct")) is not None:
                windows.append(
                    Window(
                        "fiveHour", float(five["pct"]), WindowKind.FIVE_HOUR,
                        iso_epoch(five.get("resetsAt")),
                    )
                )
            if number(weekly.get("pct")) is not None:
                windows.append(
                    Window(
                        "sevenDay", float(weekly["pct"]), WindowKind.WEEKLY,
                        iso_epoch(weekly.get("resetsAt")),
                    )
                )
            scoped = usage.get("scoped") if isinstance(usage.get("scoped"), list) else []
            for item in scoped:
                if isinstance(item, dict) and number(item.get("pct")) is not None:
                    name = str(item.get("name") or "scoped")
                    windows.append(
                        Window(
                            "scoped:%s" % name, float(item["pct"]), WindowKind.WEEKLY,
                            iso_epoch(item.get("resetsAt")),
                        )
                    )
        if error is None and not any(window.kind is WindowKind.FIVE_HOUR for window in windows):
            error = "missing policy usage windows"
        # Missing age is NOT treated as fresh — undated data could be arbitrarily
        # old, so it is aged past the policy stale window unless the fallback
        # produces a genuinely current reading below.
        stale_max = observation_freshness_seconds(runtime_config or {}, "claude")
        observed_at = now - (age if age is not None else stale_max + 1.0)
        if error is None and windows and age is not None:
            # A dated cswap success is positive account-authenticated evidence
            # just like a successful direct probe. A relogged/replaced slot must
            # clear an older credential's auth-dead latch in this same policy tick.
            # Order that evidence by when cswap observed it, not when this
            # collector happened to read the cached record.
            probe_succeeded_at = observed_at
        # Direct fallback runs on BOTH exception paths that hide a good account
        # from failover: (a) cswap reports it "unavailable" (list-cache glitch),
        # and (b) cswap reports it ok but with STALE/undated data — which the
        # policy would drop as unknown. Either way, read usage straight from the
        # endpoint so a usable account is never invisible to rotation.
        stale = age is None or (age or 0.0) > _cfg_num(config, "staleRefreshSeconds", 600)
        roster_usage_stale = bool(
            error is None and age is not None
            and age > CLAUDE_ROSTER_USAGE_FRESHNESS_SECONDS
        )
        fresh_direct = stored_fresh_direct
        cache_current = False
        cache_valid = False
        backup_token = None
        credential_usable = stored_account is not None or not bool(local_auth_failure)
        identity_probe_error = None
        selected_for_probe = probe_slots is None or identifier in probe_slots
        wall_latch = (
            _claude_home_wall_latch(state, credential_home, now)
            if isinstance(state, dict) and credential_home else None
        )
        if wall_latch is not None and (error is not None or stale):
            # A keepalive/pane wall is provider truth. An expired access
            # token is expected while Claude refuses requests at that wall,
            # and the refresh request itself cannot repair it. Preserve the
            # wall as the sole diagnosis until its deadline instead of
            # manufacturing the no-usable-token -> invisible chain.
            probe_error = "walled until %s" % _reset_label(
                number(wall_latch.get("resetAt"))
            )
        elif (error is not None or stale) and stored_account is None:
            # Linux has no Keychain fallback: the configured slot home is the
            # sole credential authority. Reading it is bounded and local.
            backup_token = _claude_home_access_token(config, identifier, now)
            credential_usable = bool(backup_token)
        if (
            wall_latch is None
            and (error is not None or stale)
            and stored_account is None
            and config.get("directFallback", True)
        ):
            reason = status if error is not None else "stale %.0fs" % (age or 0.0)
            if probe_error is None:
                probe_error = reason
            # Admission/backoff use only the physical provider+slot key. Account
            # identity is an invalidation tag for cached usage and nothing else.
            slot_key = identifier
            ledger_key = slot_key
            cached = _physical_ledger_entry(
                _probe_ledger(state, "claude"), _provider_key("claude", slot_key)
            )
            _invalidate_usage_cache(cached, identity)
            cache_windows = _ledger_windows(cached)
            cache_at = float(cached.get("observed_at", 0.0))
            direct_interval = _probing_config(
                runtime_config or {}
            )["directMinIntervalSeconds"]
            cache_current = _direct_observation_fresh(
                cached, now, direct_interval
            )
            cache_valid = _ledger_cache_valid(
                cached, config, now, direct_interval
            )
            # Retain an unresolved home's cache on disk, but do not serve the
            # previous principal's capacity until this token has profile proof.
            if home_token_digest and verified_profile is None:
                cache_current = False
                cache_valid = False
            cached_probe_error = _probe_error_from_reason(
                _direct_outcome_reason(cached)
            )
            if cached_probe_error:
                probe_error = cached_probe_error
            fetched = False
            def _record_unwrapped_outcome(kind: str, outcome: str) -> None:
                """Test doubles/local failures still update the one ledger once."""

                current = _probe_ledger(state, "claude").get(ledger_key) or {}
                recorded = (current.get("call_outcomes") or {}).get(kind) or {}
                if recorded.get("reason") != outcome:
                    _record_provider_call_outcome(
                        state, _provider_key("claude", slot_key), kind,
                        runtime_config or {}, outcome, clock or SYSTEM_CLOCK,
                    )

            # A tick is telemetry-only OR direct-only. Every endpoint within the
            # selected direct episode enters provider_call itself.
            if not telemetry and selected_for_probe:
                try:
                    token = _claude_home_access_token(config, identifier, now)
                    token_digest = hashlib.sha256(token.encode("utf-8")).hexdigest() if token else None
                    outcome_recorded = False
                    if token and _claude_direct_token_is_blocked(
                        state, identifier, token_digest, now, identity,
                    ):
                        # Do not spend another provider request merely to
                        # re-check a confirmed auth failure.  A previously
                        # successful profile cache is positive evidence for
                        # this exact token, though, and may clear the block.
                        if _claude_profile_cache(
                            slot_key, "token:%s" % token_digest, now,
                        ) is None:
                            token = None
                            outcome_recorded = True
                            probe_error = "HTTP 401"
                    # Linux stores one credential per configured ~/.claude*
                    # home. Confirm each selected token's provider identity
                    # before attributing usage; the roster label is only a
                    # display cache and may name the prior token occupant.
                    if token:
                        try:
                            identity_observation = _claude_token_email(
                                token, now, state, slot_key,
                                runtime_config or {}, log,
                                "token:%s" % token_digest,
                                force_probes, episode_id, clock, True,
                            )
                            if (
                                isinstance(identity_observation, tuple)
                                and len(identity_observation) == 2
                                and isinstance(
                                    identity_observation[1], ProviderCallResult
                                )
                            ):
                                owner, identity_result = identity_observation
                            else:
                                owner = identity_observation
                                identity_result = ProviderCallResult(
                                    True, "injected"
                                )
                        except urllib.error.HTTPError as identity_http_error:
                            owner = None
                            token = None
                            identity_probe_error = "HTTP %s" % identity_http_error.code
                            _record_unwrapped_outcome(
                                "identity",
                                "http-%s" % identity_http_error.code
                            )
                            outcome_recorded = True
                            if identity_http_error.code == 401:
                                record_direct_probe(
                                    state, _provider_key("claude", slot_key), now,
                                    runtime_config or {}, "HTTP 401",
                                    identity=identity, clock=clock,
                                    access_token_digest=token_digest,
                                )
                            _clear_unreachable(identifier)
                            log.write(
                                "Claude credential identity check HTTP %s for account %s"
                                % (identity_http_error.code, identifier), "WARN"
                            )
                        except Exception as identity_error:  # noqa: BLE001
                            owner = None
                            token = None
                            identity_probe_error = "transport: %s" % identity_error
                            _record_unwrapped_outcome(
                                "identity", "transport:%s" % identity_error
                            )
                            outcome_recorded = True
                            _mark_unreachable(identifier, identity_error, now)
                            log.write(
                                "Claude credential identity check failed for account %s: %s"
                                % (identifier, identity_error), "WARN"
                            )
                        else:
                            if not identity_result.attempted and not owner:
                                # Admission/backoff denial is not an identity
                                # mismatch. Keep the slot's own Linux token and
                                # let the usage call return the ledger cache
                                # through the same gate.
                                pass
                            elif owner:
                                profile = (
                                    (state.get("claudeVerifiedProfiles") or state.get("claudeLaneVerifiedProfiles") or {}).get(slot_key)
                                )
                                profile_digest = str(
                                    profile.get("accessTokenDigest") or ""
                                ) if isinstance(profile, dict) else ""
                                if isinstance(profile, dict) and hmac.compare_digest(
                                    profile_digest, token_digest,
                                ):
                                    email = str(profile.get("email") or owner)
                                    organization = str(profile.get("organizationUuid") or "")
                                else:
                                    token = None
                                    outcome_recorded = True
                                    identity_probe_error = "profile digest mismatch"
                                if token:
                                    raw["email"] = email
                                    raw["organizationUuid"] = organization
                                    raw["usageStatus"] = "identity-verified"
                                    identity = _claude_usage_identity(organization, email)
                                    _invalidate_usage_cache(cached, identity)
                                    state.setdefault("claudeIdentities", {})[slot_key] = {
                                        "org": organization, "email": email,
                                    }
                                    _clear_unreachable(identifier)
                            else:
                                token = None
                                outcome_recorded = True
                                identity_probe_error = "profile missing owner"
                    if not token and not outcome_recorded:
                        # Previously a SILENT dead end: no token meant no fetch,
                        # no log, no backoff — the account simply went stale
                        # forever. Never let that be quiet again.
                        probe_error = probe_error or "no usable token"
                        record_direct_probe(
                            state, _provider_key("claude", slot_key), now,
                            runtime_config or {}, "no-usable-token",
                            identity=identity, clock=clock,
                            access_token_digest=token_digest,
                        )
                        log.write(
                            "Claude direct fallback has NO usable token for account %s (%s) — "
                            "cannot refresh; account will go stale" % (identifier, email), "WARN"
                        )
                    if token and not outcome_recorded:
                        # Exactly one usage-endpoint request for this reservation.
                        observation = _claude_direct_windows(
                            token, state, slot_key, now, runtime_config or {}, log,
                            identity, force_probes, episode_id, with_result=True,
                            clock=clock,
                        )
                        if (
                            isinstance(observation, tuple)
                            and len(observation) == 2
                            and isinstance(observation[1], ProviderCallResult)
                        ):
                            fallback, usage_result = observation
                        else:  # compatibility with injected window-only test doubles
                            fallback = observation
                            usage_result = ProviderCallResult(True, "injected")
                        if not usage_result.attempted:
                            if not cache_current:
                                probe_error = _probe_error_from_reason(
                                    _direct_outcome_reason(
                                        _probe_ledger(state, "claude").get(
                                            ledger_key
                                        ) or {}
                                    )
                                ) or "direct probe skipped: %s" % usage_result.reason
                        elif fallback:
                            windows = list(fallback)
                            error = None
                            probe_error = None
                            probe_succeeded_at = now
                            observed_at = now
                            record_direct_probe(
                                state, _provider_key("claude", slot_key), now,
                                runtime_config or {}, "success", fallback,
                                identity=identity, clock=clock,
                            )
                            _claude_usage_cache_from_ledger(
                                config, state, slot_key,
                            )
                            fetched = True
                            fresh_direct = True
                            _clear_unreachable(identifier)
                            log.write(
                                "Claude direct fallback refreshed account %s (%s) from '%s'"
                                % (identifier, email, reason), "WARN"
                            )
                        elif usage_result.attempted:
                            # Valid JSON but incomplete (e.g. missing 5h) — back
                            # off rather than hammer the endpoint every tick.
                            probe_error = "incomplete response"
                            record_direct_probe(
                                state, _provider_key("claude", slot_key), now,
                                runtime_config or {}, "incomplete-response",
                                identity=identity, clock=clock,
                            )
                            log.write("Claude direct fallback incomplete for account %s — backing off"
                                      % identifier, "WARN")
                        else:
                            probe_error = _probe_error_from_reason(
                                _direct_outcome_reason(
                                    _probe_ledger(state, "claude").get(ledger_key) or {}
                                )
                            ) or "direct probe skipped: %s" % usage_result.reason
                except urllib.error.HTTPError as http_error:
                    probe_error = (
                        "auth-401" if http_error.code == 401 else
                        "HTTP %s" % http_error.code
                    )
                    _record_unwrapped_outcome(
                        "direct", "http-%s" % http_error.code
                    )
                    if http_error.code == 401:
                        record_direct_probe(
                            state, _provider_key("claude", slot_key), now,
                            runtime_config or {}, "HTTP 401",
                            identity=identity, clock=clock,
                            access_token_digest=token_digest,
                        )
                    # We were ANSWERED — whatever else is wrong, the network works.
                    _clear_unreachable(identifier)
                    log.write("Claude direct fallback HTTP %s for account %s — backing off %ss"
                              % (
                                  http_error.code,
                                  identifier,
                                  int(
                                      _probing_config(runtime_config or {})[
                                          "http429BackoffSeconds"
                                      ]
                                      if http_error.code == 429 else
                                      _probing_config(runtime_config or {})[
                                          "directMinIntervalSeconds"
                                      ]
                                  ),
                              ), "WARN")
                except (
                    urllib.error.URLError,
                    http.client.HTTPException,   # IncompleteRead/BadStatusLine are
                                                 # NOT OSError and NOT ValueError;
                                                 # uncaught they killed the whole
                                                 # tick (Codex included) every 60s
                                                 # with no backoff recorded.
                    TimeoutError,
                    OSError,
                    ValueError,
                ) as fallback_error:
                    invalid_grant = "invalid_grant" in str(fallback_error).lower()
                    probe_error = (
                        "auth-401" if invalid_grant else
                        "transport: %s" % fallback_error
                    )
                    _record_unwrapped_outcome(
                        "direct",
                        "auth-401" if invalid_grant else "transport:%s" % fallback_error,
                    )
                    if invalid_grant:
                        _clear_unreachable(identifier)
                    else:
                        _mark_unreachable(identifier, fallback_error, now)
                    log.write("Claude direct fallback failed for account %s: %s"
                              % (identifier, fallback_error), "WARN")
            # A failed attempt cannot advance or erase the observation clock.
            cache_current = _direct_observation_fresh(
                _probe_ledger(state, "claude").get(ledger_key) or {},
                now,
                direct_interval,
            ) and (not home_token_digest or _claude_home_profile(config, state, identifier) is not None)
            if not fetched and cache_current:
                # A scheduler denial is not a probe failure. The matching
                # persisted observation remains positive authenticated evidence
                # even when a newer roster limit wins the timestamp comparison.
                probe_error = None
                probe_succeeded_at = cache_at
            # If we didn't fetch fresh, serve the newer policy-valid observation:
            # an older direct cache must never hide cswap's current limit signal.
            current_valid = (
                error is None and windows
                and (
                    max(0.0, now - observed_at) <= stale_max
                    or _policy_actionable_windows(windows, config)
                )
            )
            if not fetched and cache_valid and (
                not current_valid or cache_at > observed_at
            ):
                windows = list(cache_windows)
                error = None
                observed_at = cache_at
                if cache_current:
                    probe_error = None
                    probe_succeeded_at = cache_at
            if identity_probe_error and not current_valid and not cache_current:
                probe_error = identity_probe_error
        if roster_usage_stale and not fresh_direct and not cache_valid:
            # A stale roster is telemetry only.  It cannot retain usable
            # capacity after a direct read was unavailable or incomplete.
            windows = []
            error = "stale roster usage"
            probe_succeeded_at = None
        if local_auth_failure and wall_latch is None:
            # Local credential truth is synchronous and stronger than cached
            # usage. A token-less file cannot serve even if yesterday's roster
            # still carries healthy percentages.
            windows = []
            error = local_auth_failure
            probe_error = local_auth_failure
            probe_succeeded_at = None
            observed_at = now
            credential_usable = False
        elif local_auth_failure:
            # The wall owns the diagnosis: an access token expiring while the
            # provider refuses requests is not independent auth death.
            windows = []
            error = probe_error or "provider wall"
            observed_at = now
            credential_usable = False
        # cswap itself produced fresh, usable data for this account, so the
        # network demonstrably works for it — retire any stale transport flag
        # even when the fallback never ran this pass.
        if error is None and windows and now - observed_at <= stale_max:
            _clear_unreachable(identifier)
        # PLAN GATE — a lapsed subscription becomes FREE tier with a fresh, tiny
        # window, so "0% used" would make it the most attractive target in the
        # fleet. Only a CONFIRMED capability loss acts; a cancellation that has
        # not yet lapsed is still paid-for capacity and must keep working.
        if (
            not telemetry and selected_for_probe and windows
            and config.get("planGuard", True)
        ):
            plan_state = state if state is not None else {"notifications": {}}
            # `email` is scoped to the fallback block above; read it from the
            # account record so the gate works on every path.
            plan_email = str(raw.get("email") or raw.get("emailAddress") or "")
            def _read_plan(slot=identifier):
                # A stored slot deliberately has a drained physical home. Use
                # the same digest-owned token source as its stored-usage probe;
                # reading the home would turn a valid store record into a
                # spurious, repeatedly failing plan check.
                token = (
                    _stored_claude_access_token(
                        config, state, stored_account, now, log,
                    )
                    if stored_account is not None
                    else _claude_home_access_token(config, slot, now)
                )
                if not token:
                    raise RuntimeError("no usable token for plan check")
                return _claude_plan_verdict(
                    token, state, slot, now, runtime_config or {}, log,
                    identity, force_probes, episode_id, clock,
                )

            if _plan_gate(
                "claude|%s|%s" % (identifier, plan_email), "Claude %s (%s)" % (identifier, plan_email),
                _read_plan, plan_state, now, log, bool(config.get("planGuard", True)),
                bool(config.get("_notifyEnabled", True)),
                provider="claude", subject=identifier,
                operator_command="%s %s" % (
                    REPO_DIR / "bin" / "claude-relogin.sh", plan_email or identifier
                ),
                incident_phase=True,
            ) == PLAN_DOWNGRADED:
                # Universal (NOT scoped:) so `fully_blocked` fires: never chosen
                # as a target, and force-evicted if it is the active account.
                windows = list(windows) + [Window("plan-downgraded", 100.0, WindowKind.WEEKLY, None)]

        usage_windows = [
            window for window in windows if window.name != "plan-downgraded"
        ]
        reset_evidence_complete = usage_reset_evidence_complete(usage_windows)
        accounts.append(
            AccountSnapshot(
                account_id=identifier,
                windows=tuple(windows),
                observed_at=observed_at,
                error=error,
                probe_error=probe_error,
                probe_succeeded_at=probe_succeeded_at,
                valid_observation=bool(
                    not local_auth_failure
                    and reset_evidence_complete
                    and (
                    fresh_direct
                    or (
                        cache_current
                        and _direct_outcome_reason(
                            _probe_ledger(state, "claude").get(ledger_key) or {}
                        ) == "success"
                    )
                    or (
                        telemetry and telemetry_fresh
                        and error is None and bool(windows)
                        and age is not None and age <= stale_max
                    )
                    or (
                        stored_account is not None
                        and error is None and bool(windows)
                        and age is not None and age <= stale_max
                    )
                    )
                ),
                credential_usable=credential_usable,
                reset_evidence_complete=reset_evidence_complete,
            )
        )
    # Direct collection may have just obtained the first provider profile
    # proof.  Consume it in the same tick for first-enable lane bootstrap;
    # this remains a no-op when all identities are only cached roster labels.
    _sync_claude_lane_bindings(
        config, state, payload, now, log, bootstrap=True,
        inventory_source=lane_inventory_source,
    )
    return _exclude_duplicate_claude_accounts(
        ProviderSnapshot(provider="claude", active_account_id=active_id or "", accounts=tuple(accounts)),
        config, state,
    )


def _exclude_duplicate_claude_accounts(
    snapshot: ProviderSnapshot, config: Dict[str, Any], state: Dict[str, Any],
) -> ProviderSnapshot:
    seen = {}
    excluded = {}
    preferred = snapshot.active_account_id
    lanes = _claude_lane_homes(config)
    homes = resolve_claude_homes(config)
    if lanes and lane_mode(config) == "enforce" and lanes[0] in homes:
        # The locked decision phase pins lane A. Use that same owner before
        # collection exclusions erase windows; a stale roster pointer must
        # not exclude A first and then exclude its duplicate after pinning.
        preferred = str(homes.index(lanes[0]) + 1)
    ordered = sorted(snapshot.accounts, key=lambda account: account.account_id != preferred)
    for account in ordered:
        profile = _claude_home_profile(config, state, account.account_id)
        identity = profile or (state.get("claudeIdentities") or {}).get(account.account_id)
        if not isinstance(identity, dict):
            continue
        try:
            digest = account_digest(str(identity.get("organizationUuid") or identity.get("org") or ""),
                                    str(identity.get("email") or ""))
        except LaneError:
            continue
        if digest in seen:
            excluded[account.account_id] = "duplicate of " + seen[digest]
        else:
            seen[digest] = account.account_id
    return _apply_target_exclusions(snapshot, excluded)


def claude_collection_mode(
    config: Dict[str, Any],
    state: Dict[str, Any],
    now: float,
    force: bool = False,
    clock: Optional[Clock] = None,
    bootstrap_stale_cache: bool = False,
) -> Tuple[str, Tuple[str, ...]]:
    """Choose one mutually-exclusive Claude collection mode for this tick.

    A direct pass is based on the previous telemetry roster, keeping
    telemetry-only and direct-only ticks mutually exclusive. Startup uses the
    same persisted direct-observation cache and provider interval as steady
    state; roster cache age is never direct-observation evidence.
    """

    stored = state.get("claudeTelemetry") or {}
    payload = stored.get("payload") if isinstance(stored, dict) else None
    collected_at = number(stored.get("at")) if isinstance(stored, dict) else None
    if not isinstance(payload, dict) or collected_at is None:
        return "telemetry", tuple()
    raw_accounts = payload.get("accounts")
    if not isinstance(raw_accounts, list):
        return "telemetry", tuple()
    interval = _probing_config(config)["directMinIntervalSeconds"]
    regular_phase_ready = _probe_phase_ready(config, now)
    active = payload.get("activeAccountNumber")
    active_id = str(active) if active is not None else None
    roster_accounts = list(raw_accounts)
    if active_id is not None and not any(
        isinstance(raw, dict) and str(raw.get("number")) == active_id
        for raw in roster_accounts
    ):
        roster_accounts.append({"number": active_id, "usageStatus": "missing"})
    claude_config = config.get("claude") if isinstance(config, dict) else None
    if not isinstance(claude_config, dict):
        claude_config = config
    lane_homes = set(_claude_lane_homes(claude_config))
    due: List[Tuple[str, Optional[float], str, bool]] = []
    for raw in roster_accounts:
        if not isinstance(raw, dict) or raw.get("number") is None:
            continue
        identifier = str(raw.get("number"))
        stored_account = _stored_claude_roster_account(config, state, identifier)
        profile = _claude_home_profile(claude_config, state, identifier)
        identity_source = stored_account or profile or (
            {} if _claude_home_access_token_digest(claude_config, identifier) else raw
        )
        identity = _claude_usage_identity(
            identity_source.get("organizationUuid"),
            identity_source.get("email") or identity_source.get("emailAddress"),
        )
        ledger_slot = str(stored_account.get("digest") or "") \
            if stored_account is not None else identifier
        if not ledger_slot:
            continue
        cached = _physical_ledger_entry(
            _probe_ledger(state, "claude"), _provider_key("claude", ledger_slot)
        )
        _invalidate_usage_cache(cached, identity)
        # Direct scheduling is driven by our persisted authenticated
        # observation, never by the roster's cache timestamp.
        if not _usage_probe_due(cached, now, interval):
            continue
        handoff_probe_due = isinstance(cached.get("handoff_generation"), int)
        decision = direct_probe_budget(
            state,
            _provider_key("claude", ledger_slot),
            now,
            config,
            Log(LOG_PATH),
            force=force,
            reserve=False,
            # Linux startup may widen only the host phase. The ledger freshness
            # predicate and provider backoff remain authoritative.
            phase_ready=(
                force or regular_phase_ready or bootstrap_stale_cache
                or handoff_probe_due
            ),
            count_denial=True,
            identity=identity,
            clock=clock,
        )
        if decision.allowed:
            due.append((
                identifier,
                number(cached.get("observed_at")),
                _claude_slot_home(identifier, claude_config),
                stored_account is not None,
            ))
        elif handoff_probe_due and not cached.get("handoff_probe_gate_logged"):
            cached["handoff_probe_gate_logged"] = True
            Log(LOG_PATH).write(
                "Claude handoff usage probe skipped slot=%s reason=%s"
                % (identifier, decision.reason),
                "WARN",
            )
    if not due:
        return "telemetry", tuple()
    # Both live lanes are the daemon's service capacity.  Schedule each due
    # lane before a non-lane slot (including a non-lane active pointer), then
    # retain the active/oldest ordering within each class.
    due.sort(key=lambda item: (
        0 if item[2] in lane_homes or item[3] else 1,
        0 if item[0] == active_id else 1,
        float("-inf") if item[1] is None else item[1],
    ))
    return "direct", tuple(
        identifier for identifier, _observed_at, _home, _stored in due
    )


def codex_active_home(homes: Sequence[str]) -> str:
    default = str(Path(homes[0]).expanduser().resolve())
    try:
        lines = (CONFIG_ROOT / "codex-current").read_text(encoding="utf-8").splitlines()
        if len(lines) == 1 and os.path.isabs(lines[0]):
            return str(Path(lines[0]).resolve())
    except OSError:
        pass
    return default


def _codex_identity_from_auth(data: Any) -> Optional[Dict[str, str]]:
    """Extract {accountId, email} from a parsed codex auth.json payload.

    ``account_id`` comes from tokens.account_id, falling back to the id_token
    JWT claim; email is best-effort from the same JWT. Returns None when no
    account id can be recovered.
    """
    tokens = data.get("tokens") if isinstance(data, dict) else None
    tokens = tokens if isinstance(tokens, dict) else {}
    account_id = tokens.get("account_id")
    email = None
    parts = str(tokens.get("id_token") or "").split(".")
    if len(parts) == 3:
        try:
            payload = parts[1] + "=" * (-len(parts[1]) % 4)
            claims = json.loads(base64.urlsafe_b64decode(payload))
            email = claims.get("email")
            if not account_id:
                auth_claim = claims.get("https://api.openai.com/auth") or {}
                account_id = auth_claim.get("chatgpt_account_id")
        except (ValueError, TypeError):
            pass
    if not account_id:
        return None
    return {"accountId": str(account_id), "email": str(email or "")}


def codex_home_identity(home: str, auth_payload: Any = None) -> Optional[Dict[str, str]]:
    """Read the account identity a codex home is logged into (no network).

    Returns None when the home has no parseable auth.json.
    """
    data = auth_payload
    if data is None:
        data, _ = _codex_auth_snapshot(home)
    return _codex_identity_from_auth(data)


def resolve_codex_homes(config: Dict[str, Any]) -> List[str]:
    """Discover deduped Codex homes, with an explicit-list compatibility path.

    New Linux installs use ``homeGlob`` (default ``~/.codex*``) and admit only
    matching directories that contain ``auth.json``. Existing ``homes`` lists
    remain an override so upgrades do not silently change an operator's fleet.
    """
    homes: List[str] = []
    seen: set = set()
    raw_homes = config.get("homes") if isinstance(config, dict) else None
    discovered = not isinstance(raw_homes, list)
    if discovered:
        pattern = config.get("homeGlob", DEFAULT_CODEX_HOME_GLOB)
        if not isinstance(pattern, str) or not pattern:
            return []
        raw_homes = sorted(glob.glob(os.path.expanduser(pattern)))
    for item in raw_homes:
        if not isinstance(item, (str, os.PathLike)):
            continue
        try:
            resolved = str(Path(item).expanduser().resolve())
        except (OSError, ValueError, RuntimeError):
            continue
        if discovered and not (Path(resolved) / "auth.json").is_file():
            continue
        if resolved not in seen:
            seen.add(resolved)
            homes.append(resolved)
    return homes


def _codex_home_is_configured(config: Any, home: Any) -> bool:
    """Test membership in the configured fleet, not current auth discovery."""

    if not isinstance(config, dict) or not isinstance(home, (str, os.PathLike)):
        return False
    try:
        candidate = Path(home).expanduser().resolve()
    except (OSError, ValueError, RuntimeError):
        return False
    raw_homes = config.get("homes")
    if isinstance(raw_homes, list):
        for configured in raw_homes:
            if not isinstance(configured, (str, os.PathLike)):
                continue
            try:
                if candidate == Path(configured).expanduser().resolve():
                    return True
            except (OSError, ValueError, RuntimeError):
                continue
        return False

    pattern = config.get("homeGlob", DEFAULT_CODEX_HOME_GLOB)
    if not isinstance(pattern, str) or not pattern:
        return False
    expanded = os.path.abspath(os.path.expanduser(pattern))
    for matched in glob.glob(expanded):
        try:
            if candidate == Path(matched).resolve():
                return True
        except (OSError, ValueError, RuntimeError):
            continue
    return False


def _prune_unknown_codex_home_state(
    config: Dict[str, Any], state: Dict[str, Any], log: Log,
) -> int:
    """Drop Codex latch/probe state outside the configured home envelope."""

    codex_config = config.get("codex") if isinstance(config, dict) else None
    providers = state.get("providers")
    codex_state = providers.get("codex") \
        if isinstance(providers, dict) else None
    exhausted = codex_state.get("exhausted") \
        if isinstance(codex_state, dict) else None
    ledger_root = state.get("probeLedger")
    ledger = ledger_root.get("codex") \
        if isinstance(ledger_root, dict) else None
    generations = state.get("codexGenerations")
    stores = [
        store for store in (exhausted, ledger, generations)
        if isinstance(store, dict)
    ]
    homes = sorted({key for store in stores for key in store}, key=str)
    pruned = 0
    for home in homes:
        if _codex_home_is_configured(codex_config, home):
            continue
        for store in stores:
            store.pop(home, None)
        _increment_operational_counter(state, "codex_pruned_unknown_homes")
        log.write(
            "Pruned unknown Codex home from durable state home=%s" % home,
            "WARN",
        )
        pruned += 1
    return pruned


def guard_codex_identities(
    config: Dict[str, Any],
    state: Dict[str, Any],
    now: float,
    log: Log,
    notifications_enabled: bool = True,
) -> Dict[str, str]:
    """Detect login overwrites and collapse duplicate-account homes.

    ``codex login`` writes auth.json into whatever CODEX_HOME it runs under,
    silently replacing that home's account (this is how gus@'s login was lost
    on Jul 17). Track each home's identity across ticks and notify the moment
    one changes; when two homes hold the SAME account, exclude the non-active
    one so rotation never "fails over" onto the account it just left.
    Returns {home: reason} for homes to exclude this tick.
    """
    homes = resolve_codex_homes(config)  # deduped: aliases/symlinks -> real dup-count
    active = codex_active_home(homes) if homes else None
    registry = state["codexIdentities"]
    identities: Dict[str, Dict[str, str]] = {}
    for home in homes:
        identity = codex_home_identity(home)
        if identity is not None:
            identities[home] = identity

    for home, identity in identities.items():
        previous = registry.get(home)
        if (
            isinstance(previous, dict)
            and previous.get("accountId")
            and previous["accountId"] != identity["accountId"]
        ):
            message = "codex home %s changed account: %s -> %s (a login overwrote auth.json)" % (
                home,
                previous.get("email") or previous["accountId"],
                identity["email"] or identity["accountId"],
            )
            log.write(message, "WARN")
            state.setdefault("identityCollisions", {})["codex:%s" % home] = {
                "provider": "codex", "subject": home, "detail": message,
                "command": "bin/codex-relogin.sh %s" % home,
                "active": home == active,
            }
        registry[home] = identity

    excluded: Dict[str, str] = {}
    canonical: Dict[str, str] = {}
    for home in homes:
        if home not in identities:
            continue
        account_id = identities[home]["accountId"]
        holder = canonical.get(account_id)
        if holder is None:
            canonical[account_id] = home
            continue
        keep, drop = (home, holder) if home == active else (holder, home)
        canonical[account_id] = keep
        email = identities[drop]["email"] or account_id
        excluded[drop] = "duplicate of %s (%s)" % (keep, email)
        log.write(
            "codex duplicate homes: %s and %s hold the same account (%s); %s excluded from rotation"
            % (keep, drop, email, drop),
            "WARN",
        )
        state.setdefault("identityCollisions", {})["codex-duplicate:%s" % drop] = {
            "provider": "codex", "subject": drop,
            "detail": "codex homes %s and %s are the SAME account (%s); %s excluded from rotation" % (keep, drop, email, drop),
            "command": "bin/codex-relogin.sh %s" % drop,
            "active": False,
        }

    return excluded


def _codex_direct_observation(
    home: str,
    state: Optional[Dict[str, Any]] = None,
    now: float = 0.0,
    config: Any = None,
    log: Optional[Log] = None,
    force: bool = False,
    phase_ready: bool = True,
    with_result: bool = False,
    clock: Optional[Clock] = None,
    auth_payload: Any = None,
    cache_identity: Optional[str] = None,
):
    """Read one Codex home's usage with that home's own token.

    Returns an empty tuple on any incomplete/uncertain parse, so the caller
    keeps the account UNKNOWN rather than inventing headroom — a wrong 0%
    is exactly the failure this function exists to prevent.

    Two things are extracted:
      * ``primary_window`` — Codex's weekly window (Codex has no 5h concept;
        ``requireFiveHour`` is false for this provider). A ``secondary_window``
        is emitted as the 5h window when the API ever reports one.
      * ``allowed`` — the provider's OWN verdict on whether this account can
        serve at all. When it is false we synthesise a universal window at
        100% so the existing ``universal_blocked``/``fully_blocked`` policy
        machinery treats the account as serving nothing. Percentages can lie
        or lag; this flag is the provider stating the account is cut off.
    """
    payload = auth_payload
    if payload is None:
        payload, _ = _codex_auth_snapshot(home)
    tokens = (payload.get("tokens") or {}) if isinstance(payload, dict) else {}
    if not isinstance(tokens, dict):
        empty = ProviderCallResult(False, "missing-auth")
        return (tuple(), None, empty) if with_result else (tuple(), None)
    token = tokens.get("access_token")
    if not token:
        empty = ProviderCallResult(False, "missing-token")
        return (tuple(), None, empty) if with_result else (tuple(), None)
    identity_data = _codex_identity_from_auth({"tokens": tokens}) or {}
    identity = cache_identity or "%s|%s" % (
        identity_data.get("accountId") or tokens.get("account_id") or "",
        identity_data.get("email") or "",
    )
    request = urllib.request.Request(
        CODEX_USAGE_URL,
        headers={
            "Authorization": "Bearer %s" % token,
            "ChatGPT-Account-ID": tokens.get("account_id") or "",
            "User-Agent": "subswitch/1.0",
        },
    )
    result = provider_call(
        state or default_state(), _provider_key("codex", home), "direct",
        now, config or {}, log,
        lambda: _read_provider_bytes(urllib.request.urlopen(request, timeout=10)),
        force=force, identity=identity, phase_ready=phase_ready, clock=clock,
    )
    if not result.attempted:
        cached = (result.cached_windows, result.cached_probe_allowed)
        return cached + (result,) if with_result else cached
    data = json.loads(result.value.decode())
    if not isinstance(data, dict):
        empty = (tuple(), None)
        return empty + (result,) if with_result else empty
    rate_limit = data.get("rate_limit")
    if not isinstance(rate_limit, dict):
        empty = (tuple(), None)
        return empty + (result,) if with_result else empty

    windows: List[Window] = []
    for key in ("primary_window", "secondary_window"):
        block = rate_limit.get(key)
        if not isinstance(block, dict):
            continue
        pct = number(block.get("used_percent"))
        if pct is None:
            continue
        # Classify by the window's OWN declared length, never by field name.
        # Verified live 2026-07-27: wham's primary_window is
        # limit_window_seconds=604800 (weekly), the opposite of what retired provider
        # calls "primary". Trusting the name would mis-file every window and
        # corrupt reset-aware ranking and harvesting.
        span = number(block.get("limit_window_seconds"))
        if span is not None:
            kind = WindowKind.FIVE_HOUR if span <= 21600 else WindowKind.WEEKLY
        else:
            kind = WindowKind.WEEKLY if key == "primary_window" else WindowKind.FIVE_HOUR
        resets = block.get("reset_at")
        windows.append(
            Window(
                "weekly" if kind is WindowKind.WEEKLY else "fiveHour",
                float(pct),
                kind,
                float(resets) if isinstance(resets, (int, float)) else None,
            )
        )

    # The provider says this account is cut off. This is authoritative and must
    # survive a response that carries NO percentages at all — returning early on
    # an empty window list discarded `allowed=false` and let a stale cached
    # reading present the account as healthy.
    allowed = rate_limit.get("allowed") if isinstance(rate_limit.get("allowed"), bool) else None
    blocked = allowed is False
    if blocked:
        # Named WITHOUT a "scoped:" prefix so policy treats it as universal —
        # this account serves nothing, not merely one model.
        windows.append(Window("blocked", 100.0, WindowKind.WEEKLY, None))

    if not windows:
        empty = (tuple(), allowed)
        return empty + (result,) if with_result else empty
    # Codex's meaningful window is the weekly one. A response carrying only a
    # short window would otherwise present as a known, healthy account with
    # weekly=None — an incomplete reading dressed up as good news. Unknown is
    # the honest answer; the daemon never treats unknown as spare capacity.
    if not any(w.kind is WindowKind.WEEKLY for w in windows):
        empty = (tuple(), allowed)
        return empty + (result,) if with_result else empty
    observation = (tuple(windows), allowed)
    return observation + (result,) if with_result else observation


def _codex_direct_windows(home: str) -> Tuple[Window, ...]:
    """Compatibility wrapper for callers/tests that need only usage windows."""
    return _codex_direct_observation(home)[0]


def _direct_admission_generation(entry: Any) -> Optional[int]:
    """Read the validated per-home Codex admission sequence from its ledger."""

    value = entry.get("direct_admission_generation") if isinstance(entry, dict) else None
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _codex_latch_observation_is_exhausted(entry: Dict[str, Any]) -> bool:
    """Whether the cache is safe exhausted evidence across a latch write."""

    if not _direct_observation_matches_latest_probe(entry):
        return False
    if entry.get("probe_allowed") is False:
        return True
    return any(
        window.used_percent >= 100.0 and not window.name.startswith("scoped:")
        for window in _ledger_windows(entry)
    )


def _record_codex_latched_home_deferred(
    state: Dict[str, Any], home: str, now: float, phase_ready: bool,
    reason: str, log: Log, clock: Optional[Clock],
) -> None:
    """Record one scheduler-only deferred stale-latch observation."""

    deferred_entry = _probe_ledger(state, "codex").get(home) or {}
    reading = _clock_reading(clock or SYSTEM_CLOCK)
    episode_clock = deferred_entry.get("last_call_clock")
    same_episode = bool(
        isinstance(episode_clock, dict)
        and episode_clock.get("boot_id") == reading["boot_id"]
        and episode_clock.get("process_clock_id") == reading["process_clock_id"]
    )
    observed_at = number(deferred_entry.get("observed_at"))
    age = "%.1fs" % max(0.0, now - observed_at) if observed_at is not None else "unknown"
    _increment_operational_counter(state, "codex_latched_home_deferred")
    log.write(
        "Codex latched-home deferred home=%s reason=%s age=%s "
        "phase=%s backoff=%s interval=%s episode=%s"
        % (
            home, reason, age, phase_ready,
            _deadline_active(dict(deferred_entry), "backoff", reading),
            _deadline_active(dict(deferred_entry), "direct", reading),
            "same" if same_episode else "new",
        ),
        "WARN",
    )


_SCHEDULER_DEFERRAL_REASONS = frozenset((
    "backoff", "interval", "phase", "same-tick", "same-episode-kind",
))


def collect_codex(
    config: Dict[str, Any],
    state: Dict[str, Any],
    now: float,
    log: Log,
    excluded: Optional[Dict[str, str]] = None,
    runtime_config: Optional[Dict[str, Any]] = None,
    force_probes: bool = False,
    phase_ready: bool = True,
    bootstrap_empty_cache: bool = False,
    clock: Optional[Clock] = None,
) -> ProviderSnapshot:
    expanded_homes = resolve_codex_homes(config)  # deduped: never poll an alias twice
    active_id = codex_active_home(expanded_homes) if expanded_homes else None
    if active_id in expanded_homes:
        expanded_homes = [active_id] + [
            home for home in expanded_homes if home != active_id
        ]
    accounts: List[AccountSnapshot] = []
    backoffs = state["codexBackoff"]
    for home in expanded_homes:
        auth_path = Path(home) / "auth.json"
        _, local_auth_failure = _credential_file_tokens(auth_path, "codex")
        if local_auth_failure:
            backoffs.pop(home, None)
            accounts.append(AccountSnapshot(
                home,
                tuple(),
                now,
                local_auth_failure,
                probe_error=local_auth_failure,
                credential_usable=False,
            ))
            continue
        if excluded and home in excluded:
            backoffs.pop(home, None)
            accounts.append(
                AccountSnapshot(
                    home,
                    tuple(),
                    None,
                    excluded[home],
                    probe_error=excluded[home],
                    credential_usable=False,
                )
            )
            continue
        backoff = backoffs.get(home, {})
        ledger = _probe_ledger(state, "codex")
        auth_payload, _auth_sha = _codex_auth_snapshot(home)
        identity_record = codex_home_identity(home, auth_payload) or {}
        account_identity = "%s|%s" % (
            identity_record.get("accountId") or "",
            identity_record.get("email") or "",
        )
        # Physical-slot admission/backoff remains keyed by home. Usage identity
        # is the stable provider account UUID plus email; token rotation alone
        # cannot invalidate a valid observation.
        cache_identity = account_identity
        ledger_key = home
        entry = _physical_ledger_entry(ledger, _provider_key("codex", home))
        had_entry = bool(entry)
        _invalidate_usage_cache(entry, cache_identity)
        if not had_entry and isinstance(backoff, dict) and backoff:
            legacy_error = str(backoff.get("lastError") or "legacy collector backoff")
            legacy_until = float(backoff.get("nextAttemptAt", 0.0))
            if "429" in legacy_error:
                legacy_until = max(
                    legacy_until,
                    now + _probing_config(runtime_config or {})[
                        "http429BackoffSeconds"
                    ],
                )
            ledger[ledger_key] = {
                "last_direct_probe_at": now,
                "backoff_until_wall": legacy_until,
                "backoff_epoch": "legacy",
                "reason": "http-429" if "429" in legacy_error else legacy_error,
                "cache_identity": _identity_digest(cache_identity),
            }
        windows: List[Window] = []
        error = None

        # AUTHORITY: read this home's usage with its own token. codexbar cannot
        # be trusted for per-account figures (it ignores CODEX_HOME), so it is
        # never an alternate provider lane.
        direct_windows: Tuple[Window, ...] = tuple()
        direct_allowed: Optional[bool] = None
        direct_succeeded = False
        cached_entry = _probe_ledger(state, "codex").get(ledger_key) or {}
        cached_at = number(cached_entry.get("observed_at"))
        direct_interval = observation_freshness_seconds(
            runtime_config or {}, "codex"
        )
        cache_current = _direct_observation_fresh(
            cached_entry, now, direct_interval
        )
        cache_valid = _ledger_cache_valid(
            cached_entry, config, now, direct_interval
        )
        cached_windows = (
            _ledger_windows(cached_entry) if cache_valid else tuple()
        )
        # Linux startup may widen only the host phase for a ledger-due slot.
        # Matching observations and provider backoff remain authoritative.
        bootstrap_probe = bool(
            bootstrap_empty_cache
            and _usage_cache_due(cached_entry, now, direct_interval)
        )
        provider_data = state.get("providers") or {}
        codex_provider_data = (
            provider_data.get("codex") or {}
            if isinstance(provider_data, dict) else {}
        )
        exhausted = (
            codex_provider_data.get("exhausted") or {}
            if isinstance(codex_provider_data, dict) else {}
        )
        latch = exhausted.get(home) if isinstance(exhausted, dict) else None
        # A latch excludes this home from admission, never from observation.
        # Once its evidence is due, do not require the daemon tick to land in
        # the narrow host phase as well. Per-home interval and provider
        # backoff remain enforced by _provider_gate, bounding this to one read
        # per home per cadence even across restarts.
        latched_probe = bool(
            isinstance(latch, dict)
            and _usage_cache_due(cached_entry, now, direct_interval)
        )
        observation_phase_ready = phase_ready or bootstrap_probe or latched_probe
        direct_attempted = False
        direct_failure: Optional[str] = None
        preview = direct_probe_budget(
            state, _provider_key("codex", ledger_key), now,
            runtime_config or {}, log,
            force=force_probes, reserve=False,
            phase_ready=observation_phase_ready,
            count_denial=True,
            identity=cache_identity,
            clock=clock,
        )
        try:
            observation = (
                _codex_direct_observation(
                    home, state, now, runtime_config or {}, log,
                    force_probes,
                    observation_phase_ready, with_result=True, clock=clock,
                    auth_payload=auth_payload, cache_identity=cache_identity,
                )
                if preview.allowed
                else (
                    cached_windows,
                    cached_entry.get("probe_allowed")
                    if isinstance(cached_entry.get("probe_allowed"), bool) else None,
                    _cached_provider_result(cached_entry, preview.reason),
                )
            )
            if len(observation) == 3:
                direct_windows, direct_allowed, call_result = observation
                direct_attempted = call_result.attempted
                if not call_result.attempted:
                    if (
                        isinstance(latch, dict)
                        and _usage_cache_due(cached_entry, now, direct_interval)
                        and call_result.reason in _SCHEDULER_DEFERRAL_REASONS
                    ):
                        _record_codex_latched_home_deferred(
                            state, home, now, observation_phase_ready,
                            call_result.reason, log, clock,
                        )
                    if not cache_current:
                        direct_failure = _probe_error_from_reason(
                            _direct_outcome_reason(cached_entry)
                        ) or "direct probe skipped: %s" % call_result.reason
            else:  # compatibility with injected two-field test doubles
                direct_windows, direct_allowed = observation
                direct_attempted = True
            if direct_attempted:
                if direct_windows:
                    direct_succeeded = True
                    record_direct_probe(
                        state, _provider_key("codex", home), now,
                        runtime_config or {},
                        "success", direct_windows, direct_allowed,
                        identity=cache_identity, clock=clock,
                    )
                else:
                    direct_failure = "incomplete response"
                    record_direct_probe(
                        state, _provider_key("codex", home), now,
                        runtime_config or {},
                        "incomplete-response", identity=cache_identity, clock=clock,
                    )
        except urllib.error.HTTPError as direct_http_error:
            direct_attempted = True
            direct_failure = _http_probe_error(direct_http_error.code)
            log.write(
                "Codex direct usage failed home=%s error=%s"
                % (home, direct_failure),
                "WARN",
            )
        except Exception as direct_error:  # noqa: BLE001 - never fatal
            direct_attempted = True
            direct_failure = (
                "auth-401"
                if "invalid_grant" in str(direct_error).lower()
                else "transport: %s" % direct_error
            )
            log.write(
                "Codex direct usage failed home=%s error=%s"
                % (home, direct_error),
                "WARN",
            )
        if not direct_windows and cache_valid:
            direct_windows = cached_windows
            direct_allowed = (
                cached_entry.get("probe_allowed")
                if isinstance(cached_entry.get("probe_allowed"), bool) else None
            )
            direct_failure = direct_failure or _probe_error_from_reason(
                _direct_outcome_reason(cached_entry)
            )

        if direct_attempted and isinstance(latch, dict):
            _increment_operational_counter(
                state, "codex_probe_latched_homes"
            )
            outcome = "unreadable"
            if direct_succeeded:
                current_entry = (
                    _probe_ledger(state, "codex").get(ledger_key) or {}
                )
                evidence = AccountSnapshot(
                    home,
                    tuple(direct_windows),
                    number(current_entry.get("observed_at")),
                    probe_succeeded_at=number(
                        current_entry.get("observed_at")
                    ),
                    probe_started_at=number(
                        current_entry.get("direct_observation_started_at")
                    ),
                    probe_generation=_direct_admission_generation(current_entry),
                    probe_allowed=direct_allowed,
                )
                config_value = dataclasses.replace(
                    policy_config(config, runtime_config, "codex"),
                    require_five_hour=False,
                )
                outcome = (
                    "cleared"
                    if codex_exhaustion_latch_clear_proven(
                        latch, evidence, config_value, now
                    )
                    else "still-limited"
                )
            log.write(
                "Codex latched-home probe home=%s outcome=%s"
                % (home, outcome)
            )

        # The per-home token read wins outright: codexbar's numbers are not
        # per-account and must never override it (nor mark it failed).
        if direct_windows:
            windows = list(direct_windows)
            error = None
        elif direct_attempted or not cache_valid:
            # The direct read FAILED. codexbar is not an acceptable substitute:
            # it is known to ignore CODEX_HOME and return another account's
            # cached figures, which is exactly how a blocked active account was
            # reported healthy. Accepting it here would reinstate that bug, so
            # discard its usage and let the account go UNKNOWN — the daemon
            # never treats unknown as spare capacity, and an unknown ACTIVE
            # account now triggers the blind fail-safe.
            windows = []
            # Keep the REAL cause on the account. Collapsing every direct-read
            # failure into one generic sentence is why the dead-auth matcher
            # never fired for .codex-3: it looks for provider phrasing that only
            # ever appears in the underlying error, and that error was thrown
            # away here. 851 log lines, zero alerts, 11 days dead.
            error = error or (
                direct_failure
                if direct_failure and direct_failure.startswith("auth:")
                else "direct per-account usage unavailable: %s" % direct_failure
                if direct_failure
                else "direct per-account usage unavailable"
            )

        if error or not windows:
            backoffs.pop(home, None)
            log.write("Codex collection unavailable home=%s error=%s" % (home, error), "WARN")
            failure = error or "no known policy windows"
            accounts.append(
                AccountSnapshot(home, tuple(), None, failure, probe_error=failure)
            )
        else:
            backoffs.pop(home, None)
            # PLAN GATE (same contract as Claude). Codex additionally exposes
            # expires_at, so a lapse can be seen BEFORE it happens. Best-effort:
            # /accounts/check is Cloudflare-throttled under repeated calls, which
            # is precisely why the gate fails OPEN. Codex's primary protection
            # remains the `allowed=false` flag already read from wham/usage.
            if config.get("planGuard", True):
                plan_state = state if state is not None else {"notifications": {}}
                if _plan_gate(
                    "codex|%s" % home, "Codex %s" % home,
                    lambda h=home, p=auth_payload: _codex_plan_verdict(h, now, p),
                    plan_state, now, log, bool(config.get("planGuard", True)),
                    bool(config.get("_notifyEnabled", True)),
                    provider="codex", subject=home,
                    operator_command="%s %s" % (
                        REPO_DIR / "bin" / "codex-relogin.sh", home
                    ),
                    incident_phase=True,
                ) == PLAN_DOWNGRADED:
                    windows = list(windows) + [
                        Window("plan-downgraded", 100.0, WindowKind.WEEKLY, None)
                    ]
            current_entry = _probe_ledger(state, "codex").get(ledger_key) or {}
            current_observed_at = number(current_entry.get("observed_at"))
            accounts.append(
                AccountSnapshot(
                    home,
                    tuple(windows),
                    current_observed_at if direct_succeeded else cached_at,
                    None,
                    probe_error=direct_failure,
                    probe_succeeded_at=(
                        current_observed_at if direct_succeeded
                        else cached_at if cache_current else None
                    ),
                    probe_started_at=number(
                        current_entry.get(
                            "direct_observation_started_at"
                        )
                    ),
                    probe_generation=_direct_admission_generation(current_entry),
                    probe_allowed=direct_allowed,
                )
            )
    return ProviderSnapshot(provider="codex", active_account_id=active_id or "", accounts=tuple(accounts))


def _cfg_num(raw: Any, key: str, default: float) -> float:
    """A config number that cannot raise.

    Operator-supplied values reach these call sites every tick. A single bad
    value ("9oo", null) used to raise and lose the whole iteration — switching
    stops while the process stays alive, which is the hardest failure to spot.
    """
    try:
        value = float((raw or {}).get(key, default))
    except (TypeError, ValueError, AttributeError):
        return float(default)
    if value != value or value in (float("inf"), float("-inf")):
        return float(default)
    return value


def _resume_ready_timeout(watcher: Any) -> float:
    """Return the bounded duplicate-transcript readiness window."""

    return min(
        RESUME_READY_TIMEOUT_MAX_SECONDS,
        max(
            1.0,
            _cfg_num(
                watcher, "resumeReadyTimeoutSeconds",
                RESUME_READY_TIMEOUT_SECONDS,
            ),
        ),
    )


def policy_config(
    raw: Any,
    runtime_config: Optional[Dict[str, Any]] = None,
    provider: str = "",
) -> PolicyConfig:
    # A provider section set to null/list is valid JSON but exploded on every
    # tick, outside the collector boundary, losing the whole iteration.
    if not isinstance(raw, dict):
        raw = {}
    harvest = raw.get("harvest", {})
    if not isinstance(harvest, dict):
        harvest = {}
    return PolicyConfig(
        five_hour_threshold=_cfg_num(raw.get("thresholds") if isinstance(raw.get("thresholds"), dict) else {}, "fiveHour", 95),
        weekly_threshold=_cfg_num(raw.get("thresholds") if isinstance(raw.get("thresholds"), dict) else {}, "weekly", 95),
        ladder_percent=_cfg_num(raw, "ladderPct", 99),
        cooldown_seconds=_cfg_num(raw, "cooldownSeconds", 300),
        hysteresis=_cfg_num(raw, "hysteresis", 0.05),
        unknown_ticks=int(raw.get("unknownTicks", 3)),
        stale_max_seconds=observation_freshness_seconds(
            runtime_config or {}, provider
        ),
        rideable_five_hour_pct=_cfg_num(raw, "rideableFiveHourPct", 75),
        require_five_hour=bool(raw.get("requireFiveHour", True)),
        session_pressure_switch=bool(raw.get("sessionPressureSwitch", True)),
        session_pressure_margin=_cfg_num(raw, "sessionPressureMargin", 20),
        fable_exchange_threshold=(
            _cfg_num(raw, "fableThreshold", 95)
            if isinstance(raw.get("lanes"), list) and raw.get("lanes") else None
        ),
        fable_reserve_floor_pct=_cfg_num(raw, "fableReserveFloorPct", 20),
        # Must be well ABOVE pollSeconds. Hardcoded at 60 it equalled the poll
        # interval, so `interval_ready` was true on every tick and the all-red
        # ladder was gated only by the ranking comparison — which the ride
        # itself kept satisfying (see `_ladder_key`). Two independent brakes.
        ladder_rotation_seconds=_cfg_num(raw, "ladderRotationSeconds", 900),
        harvest_enabled=bool(harvest.get("enabled", True)),
        harvest_window_seconds=float(harvest.get("windowHours", 24)) * 3600.0,
        harvest_min_weekly_left_pct=float(harvest.get("minWeeklyLeftPct", 40)),
        harvest_max_five_hour_pct=float(harvest.get("maxFiveHourPct", 50)),
        harvest_cooldown_seconds=float(harvest.get("cooldownSeconds", 10800)),
    )


def _load_unreachable(state: Dict[str, Any]) -> None:
    """Restore transport flags from state — see `_CLAUDE_UNREACHABLE`."""
    stored = state.get("claudeUnreachable")
    if isinstance(stored, dict):
        _CLAUDE_UNREACHABLE.update(
            {k: v for k, v in stored.items() if isinstance(v, dict)}
        )


def _expire_unreachable(now: float, max_age: float) -> None:
    """Drop transport flags older than `max_age`.

    A safety bound, not the normal removal path: flags are meant to be cleared by
    positive evidence. This only catches an account that stops being fetched
    entirely while its flag is set.
    """
    for slot in [
        slot for slot, entry in _CLAUDE_UNREACHABLE.items()
        if now - float(entry.get("at", 0.0)) > max_age
    ]:
        _CLAUDE_UNREACHABLE.pop(slot, None)


def _mark_unreachable(identifier: str, error: BaseException, now: float) -> None:
    """Record a transport failure; ignore anything the provider answered."""
    if isinstance(error, _TRANSPORT_ERRORS) and not isinstance(
        error, urllib.error.HTTPError
    ):
        existing = _CLAUDE_UNREACHABLE.get(identifier) or {}
        _CLAUDE_UNREACHABLE[identifier] = {
            "error": str(error),
            "at": now,
            # When this slot FIRST failed. `at` tracks the latest failure (it is
            # what the expiry bound needs); outage membership needs the start.
            "first_at": float(existing.get("first_at", now)),
        }


def _clear_unreachable(identifier: str) -> None:
    """Positive evidence that the network works for this account."""
    _CLAUDE_UNREACHABLE.pop(identifier, None)


def policy_state(raw: Dict[str, Any]) -> PolicyState:
    fields = {field.name for field in dataclasses.fields(PolicyState)}
    return PolicyState(**{key: value for key, value in raw.items() if key in fields})


def snapshot_json(snapshot: ProviderSnapshot) -> Dict[str, Any]:
    return dataclasses.asdict(snapshot)


def decision_json(decision: Decision, now: float, dry_run: bool) -> Dict[str, Any]:
    value = dataclasses.asdict(decision)
    if isinstance(decision, SwitchDecision):
        value["kind"] = "switch"
    elif isinstance(decision, NotifyDecision):
        value["kind"] = "notify"
    else:
        value["kind"] = "none"
    value["at"] = now
    value["atIso"] = utc_stamp(now)
    value["dryRun"] = dry_run
    return value


def decision_attr(decision: Decision, name: str, default: Any = None) -> Any:
    return getattr(decision, name, default)


def _host_name() -> str:
    try:
        return os.uname().nodename or "unknown"
    except (AttributeError, OSError):
        return "unknown"


def incident_id(provider: str, subject: str, kind: str) -> str:
    """Stable, credential-free identity for one operator-action incident."""

    payload = "%s\0%s\0%s" % (provider, subject, kind)
    return "inc-" + hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def adopt_legacy_open_incident(
    state: Dict[str, Any], provider: str, subject: str, kind: str,
    incident_class: str, sent_at: Any,
) -> None:
    """Migrate an already-delivered legacy latch without sending a new OPEN."""

    if not isinstance(sent_at, (int, float)):
        return
    iid = incident_id(provider, subject, kind)
    incidents = state.setdefault("incidents", {})
    if iid in incidents:
        return
    incidents[iid] = {
        "id": iid,
        "provider": provider,
        "subject": subject,
        "kind": kind,
        "class": incident_class,
        "status": "open",
        "generation": 1,
        "openedAt": float(sent_at),
        "updatedAt": float(sent_at),
        "notifiedAt": float(sent_at),
        "openSent": True,
        "legacy": True,
    }


def record_operational_event(
    state: Dict[str, Any], event_type: str, at: float, provider: str, detail: str
) -> Dict[str, Any]:
    """Retain a bounded event ledger for exact rolling-24-hour proof counts."""

    events = state.setdefault("operationalEvents", [])
    if not isinstance(events, list):
        events = []
        state["operationalEvents"] = events
    cutoff = float(at) - 8 * 86400.0
    events[:] = [
        event for event in events
        if isinstance(event, dict) and float(event.get("at", 0.0)) >= cutoff
    ][-4999:]
    event = {
        "id": hashlib.sha256(
            ("%s|%.6f|%s|%s|%s|%s" % (
                event_type, at, provider, detail, os.getpid(), time.monotonic_ns()
            )).encode("utf-8")
        ).hexdigest()[:20],
        "type": str(event_type),
        "at": float(at),
        "provider": str(provider),
        "detail": str(detail),
    }
    events.append(event)
    return event


def _persist_delivery_state(
    state: Dict[str, Any], control_lock: Optional[ControlLock] = None
) -> None:
    """Durably merge the latches changed by one successful delivery."""

    handle = _acquire_persistence_lock(control_lock)
    try:
        persisted = merge_state(load_json(STATE_PATH, {}))
        for key in ("notifications", "incidents", "wallCounters"):
            disk = persisted.setdefault(key, {})
            memory = state.get(key) or {}
            if isinstance(disk, dict) and isinstance(memory, dict):
                disk.update(memory)
        persisted["lastStuckHeartbeatAt"] = max(
            float(persisted.get("lastStuckHeartbeatAt") or 0.0),
            float(state.get("lastStuckHeartbeatAt") or 0.0),
        )
        persisted["stuckPanes"] = dict(state.get("stuckPanes") or {})
        disk_operational = persisted.setdefault("operationalCounters", {})
        memory_operational = state.get("operationalCounters") or {}
        for key in (
            "stuck_panes_now", "stuck_heartbeats_sent", "stuck_resolved"
        ):
            disk_operational[key] = int(memory_operational.get(key, 0))
        _merge_daily_proof_state(persisted, state)
        _merge_daily_proof_state(state, persisted)
        _merge_operational_events(persisted, state)
        atomic_write(STATE_PATH, json.dumps(persisted, indent=2, sort_keys=True) + "\n")
    finally:
        if handle is not None:
            release_control_lock(handle)


def _daily_proof_store(state: Dict[str, Any]) -> Dict[str, Any]:
    store = state.setdefault("dailyProof", {})
    if not isinstance(store, dict):
        store = {}
        state["dailyProof"] = store
    for key in ("sent", "delivered", "highWater"):
        if not isinstance(store.get(key), dict):
            store[key] = {}
    return store


def _daily_proof_days(store: Dict[str, Any], provider: str) -> List[str]:
    """Return a bounded, validated delivery history for one provider."""

    delivered = store.get("delivered") or {}
    values = delivered.get(provider) if isinstance(delivered, dict) else []
    days = values if isinstance(values, list) else []
    # Existing installations persisted only `sent`; preserve that one known
    # delivery while migrating them to the bounded history shape.
    sent = store.get("sent") or {}
    if isinstance(sent, dict):
        days = list(days) + [sent.get(provider)]
    return sorted({
        value for value in days
        if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value)
    })[-DAILY_PROOF_HISTORY_DAYS:]


def _daily_proof_high_water(store: Dict[str, Any], provider: str) -> Optional[str]:
    high_water = store.get("highWater") or {}
    candidates = _daily_proof_days(store, provider)
    if isinstance(high_water, dict):
        value = high_water.get(provider)
        if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            candidates.append(value)
    return max(candidates) if candidates else None


def _record_daily_proof_delivery(store: Dict[str, Any], provider: str, day: str) -> None:
    days = sorted(set(_daily_proof_days(store, provider) + [day]))[-DAILY_PROOF_HISTORY_DAYS:]
    prior_high_water = _daily_proof_high_water(store, provider)
    high_water = max(day, prior_high_water) if prior_high_water is not None else day
    store["delivered"][provider] = days
    store["highWater"][provider] = high_water
    # `sent` remains as a compatibility projection for status consumers.
    store["sent"][provider] = high_water


def _merge_daily_proof_state(target: Dict[str, Any], source: Dict[str, Any]) -> None:
    """Union durable proof deliveries without regressing a provider's day."""

    target_store = _daily_proof_store(target)
    source_store = _daily_proof_store(source)
    providers = set()
    for store in (target_store, source_store):
        for key in ("sent", "delivered", "highWater"):
            values = store.get(key) or {}
            if isinstance(values, dict):
                providers.update(str(provider) for provider in values)
    for provider in providers:
        days = sorted(set(
            _daily_proof_days(target_store, provider)
            + _daily_proof_days(source_store, provider)
        ))[-DAILY_PROOF_HISTORY_DAYS:]
        high_waters = [
            value for value in (
                _daily_proof_high_water(target_store, provider),
                _daily_proof_high_water(source_store, provider),
            ) if value is not None
        ]
        high_water = max(high_waters) if high_waters else None
        if days:
            target_store["delivered"][provider] = days
        if high_water is not None:
            target_store["highWater"][provider] = high_water
            target_store["sent"][provider] = high_water


def _merge_operational_events(target: Dict[str, Any], source: Dict[str, Any]) -> None:
    target_events = target.setdefault("operationalEvents", [])
    source_events = source.get("operationalEvents") or []
    if not isinstance(target_events, list) or not isinstance(source_events, list):
        return
    merged = {
        str(event.get("id")): event
        for event in target_events + source_events
        if isinstance(event, dict) and event.get("id")
    }
    target["operationalEvents"] = sorted(
        merged.values(), key=lambda event: float(event.get("at", 0.0))
    )[-5000:]


def _merge_numeric_max_map(target: Dict[str, Any], source: Dict[str, Any]) -> None:
    """Fold monotonic scalar counters/timestamps without losing unknown keys."""

    for key in set(target) | set(source):
        left = target.get(key)
        right = source.get(key)
        if isinstance(left, dict) or isinstance(right, dict):
            left_map = left if isinstance(left, dict) else {}
            right_map = right if isinstance(right, dict) else {}
            combined = dict(left_map)
            _merge_numeric_max_map(combined, right_map)
            target[key] = combined
        elif isinstance(right, (int, float)) and not isinstance(right, bool):
            if not isinstance(left, (int, float)) or isinstance(left, bool):
                target[key] = right
            else:
                target[key] = max(left, right)


def _incident_updated_at(entry: Any) -> float:
    if not isinstance(entry, dict):
        return 0.0
    updated = number(entry.get("updatedAt"))
    if updated is not None:
        return updated
    # Legacy incidents predate updatedAt. Their newest lifecycle timestamp is
    # the only safe ordering signal during the upgrade window.
    return max(
        (
            number(entry.get(field)) or 0.0
            for field in (
                "resolvedAt", "notifiedAt", "resolveAttemptedAt",
                "attemptedAt", "openedAt",
            )
        ),
        default=0.0,
    )


def _merge_control_incidents(state: Dict[str, Any], disk: Dict[str, Any]) -> None:
    incidents = state.setdefault("incidents", {})
    disk_incidents = disk.get("incidents") or {}
    if not isinstance(incidents, dict) or not isinstance(disk_incidents, dict):
        return
    for iid, disk_entry in disk_incidents.items():
        memory_entry = incidents.get(iid)
        if (
            isinstance(disk_entry, dict)
            and (
                not isinstance(memory_entry, dict)
                or _incident_updated_at(disk_entry) >= _incident_updated_at(memory_entry)
            )
        ):
            incidents[iid] = dict(disk_entry)
    # A Claude wall incident reports exactly one latch. Once the walls merge
    # above has confirmed that latch is durably gone, a stale in-memory open
    # copy must not survive to reopen the incident with a bumped generation
    # and deliver a fresh alert for a wall an operator already cleared.
    walled = (
        ((state.get("providers") or {}).get("claude") or {}).get("walled") or {}
    )
    for iid, disk_entry in disk_incidents.items():
        memory_entry = incidents.get(iid)
        if (
            not isinstance(disk_entry, dict)
            or disk_entry.get("status") != "resolved"
            or not isinstance(memory_entry, dict)
            or memory_entry.get("status") != "open"
            or memory_entry.get("provider") != "claude"
            or memory_entry.get("kind") != "walled-account"
            or isinstance(
                walled.get(str(memory_entry.get("subject") or "")), dict
            )
        ):
            continue
        incidents[iid] = dict(disk_entry)


def _merge_control_exhaustion(state: Dict[str, Any], disk: Dict[str, Any]) -> None:
    providers = state.setdefault("providers", {})
    disk_providers = disk.get("providers") or {}
    if not isinstance(providers, dict) or not isinstance(disk_providers, dict):
        return
    for provider in set(providers) | set(disk_providers):
        memory_provider = providers.setdefault(provider, {})
        disk_provider = disk_providers.get(provider) or {}
        if not isinstance(memory_provider, dict) or not isinstance(disk_provider, dict):
            continue
        memory_exhausted = memory_provider.setdefault("exhausted", {})
        disk_exhausted = disk_provider.get("exhausted") or {}
        if not isinstance(memory_exhausted, dict) or not isinstance(disk_exhausted, dict):
            continue
        for subject, disk_entry in disk_exhausted.items():
            memory_entry = memory_exhausted.get(subject)
            memory_at = number(memory_entry.get("observedAt")) \
                if isinstance(memory_entry, dict) else None
            disk_at = number(disk_entry.get("observedAt")) \
                if isinstance(disk_entry, dict) else None
            if provider == "codex":
                memory_generation = codex_latch_generation(memory_entry)
                disk_generation = codex_latch_generation(disk_entry)
                newer = disk_generation > memory_generation or (
                    disk_generation == memory_generation
                    and disk_at is not None
                    and (memory_at is None or disk_at >= memory_at)
                )
            else:
                newer = disk_at is not None and (memory_at is None or disk_at >= memory_at)
            if memory_entry is None or newer:
                memory_exhausted[subject] = disk_entry
        if provider != "claude":
            continue
        # A Claude account is exhausted by a wall only while that wall is
        # latched: both are written together and cleared together. The walls
        # merger runs first and drops cleared latches, so a disk entry union
        # here is the one way the pair can come apart — an account frozen out
        # of rotation with no wall left to explain it.
        walled = memory_provider.get("walled")
        walled_accounts = {
            str(latch.get("accountId") or "")
            for latch in (walled.values() if isinstance(walled, dict) else ())
            if isinstance(latch, dict)
        }
        for subject, entry in list(memory_exhausted.items()):
            if (
                isinstance(entry, dict)
                and entry.get("reason") == "provider-wall"
                and str(subject) not in walled_accounts
            ):
                del memory_exhausted[subject]


def _merge_control_codex_generations(
    state: Dict[str, Any], disk: Dict[str, Any],
) -> None:
    """Keep every concurrent writer's Codex generation high-water mark."""

    _merge_codex_generations(state, disk)


def _claude_wall_latch_is_cleared(
    tombstones: Any, home: str, latch: Dict[str, Any],
    homes: Any = None,
) -> bool:
    """Return whether a durable clearance already consumed this exact latch.

    Identity is the pair the tombstone table is keyed by — the framed home and
    the canonical banner — and a latch that never recorded a banner falls back
    to its home, since every tombstone on it post-dates this observation. The
    clock is the whole test: only a STRICTLY newer tombstone is a clearance,
    because the writers that latch a wall consume the same identity at the
    very instant they observe it, so an equal clock is that latch's own hit
    record while a wall observed after a clearance is a fresh hit. Which
    fingerprints that clearance happened to list is not part of the test:
    another pane's identity is still the same banner on the same home. A stale
    rejection is NOT in this table at all -- it is a sighting, never a
    clearance, so nothing a keepalive reports can void an `operator-clear`.
    """

    if not isinstance(tombstones, dict):
        return False
    observed_at = number(latch.get("observedAt"))
    if observed_at is None:
        return False
    hit_hash = _claude_wall_hit_hash(
        str(home), str(latch.get("wallStatus") or ""),
    )
    if hit_hash is not None:
        candidates = [tombstones.get(hit_hash)]
    elif isinstance(homes, dict):
        candidates = [
            tombstones.get(key)
            for key, entry_home in homes.items()
            if str(entry_home) == str(home)
        ]
    else:
        candidates = []
    for entry in candidates:
        if not isinstance(entry, dict):
            continue
        tombstoned_at = number(entry.get("tombstonedAt"))
        if tombstoned_at is not None and float(tombstoned_at) > float(observed_at):
            return True
    return False


def _merged_claude_wall_tombstones(
    state: Dict[str, Any], disk: Dict[str, Any],
) -> Dict[str, Any]:
    """Read both writers' tombstones before their own merge runs later."""

    tombstones = dict(
        state.get("wallHitTombstones")
        if isinstance(state.get("wallHitTombstones"), dict) else {}
    )
    disk_tombstones = disk.get("wallHitTombstones")
    if isinstance(disk_tombstones, dict):
        for hit_hash, entry in disk_tombstones.items():
            if isinstance(entry, dict):
                tombstones[str(hit_hash)] = _merge_claude_wall_tombstone_entries(
                    tombstones.get(hit_hash), entry,
                )
    return tombstones


def _merged_claude_wall_tombstone_homes(
    state: Dict[str, Any], disk: Dict[str, Any],
) -> Dict[str, Any]:
    """Read both writers' tombstone home index for the banner-less fallback."""

    homes = dict(
        state.get("wallHitTombstoneHomes")
        if isinstance(state.get("wallHitTombstoneHomes"), dict) else {}
    )
    disk_homes = disk.get("wallHitTombstoneHomes")
    if isinstance(disk_homes, dict):
        for hit_hash, entry_home in disk_homes.items():
            homes.setdefault(str(hit_hash), entry_home)
    return homes


def _merge_control_walled(state: Dict[str, Any], disk: Dict[str, Any]) -> None:
    """Union every physical-home wall, then drop the cleared Claude ones.

    The union alone can never delete, so a clearance that lands on disk while
    this tick collects unlocked would be undone by writing memory back — the
    resolved incident reopens and delivers a fresh alert. Every clearance path
    writes a ``wallHitTombstones`` entry, so that durable structure is the
    authority on which latches this union must not resurrect.
    """

    providers = state.setdefault("providers", {})
    disk_providers = disk.get("providers") or {}
    if not isinstance(providers, dict) or not isinstance(disk_providers, dict):
        return
    for provider in set(providers) | set(disk_providers):
        memory_provider = providers.setdefault(provider, {})
        disk_provider = disk_providers.get(provider) or {}
        if not isinstance(memory_provider, dict) or not isinstance(disk_provider, dict):
            continue
        memory_walled = memory_provider.setdefault("walled", {})
        disk_walled = disk_provider.get("walled") or {}
        if not isinstance(memory_walled, dict) or not isinstance(disk_walled, dict):
            continue
        for home, disk_entry in disk_walled.items():
            memory_entry = memory_walled.get(home)
            memory_at = number(memory_entry.get("observedAt")) \
                if isinstance(memory_entry, dict) else None
            disk_at = number(disk_entry.get("observedAt")) \
                if isinstance(disk_entry, dict) else None
            if memory_entry is None or (
                disk_at is not None and (memory_at is None or disk_at >= memory_at)
            ):
                memory_walled[home] = disk_entry
        if provider != "claude":
            continue
        tombstones = _merged_claude_wall_tombstones(state, disk)
        homes = _merged_claude_wall_tombstone_homes(state, disk)
        exhausted = memory_provider.setdefault("exhausted", {})
        for home, latch in list(memory_walled.items()):
            if not isinstance(latch, dict) or not _claude_wall_latch_is_cleared(
                tombstones, str(home), latch, homes,
            ):
                continue
            del memory_walled[home]
            # Clearance drops the account latch this wall raised, exactly as
            # the clearing path does. Leaving it would keep policy treating a
            # cleared account as exhausted with no wall left to explain it.
            account_id = str(latch.get("accountId") or "")
            if isinstance(exhausted, dict) and isinstance(
                exhausted.get(account_id), dict
            ) and exhausted[account_id].get("reason") == "provider-wall":
                del exhausted[account_id]


CONTROL_OWNED_PROVIDER_SWITCH_BOOKKEEPING_FIELDS = (
    "last_switch_at",
    "last_ladder_rotation_at",
    "ladder_active",
    "unknown_active_ticks",
    "unknown_active_baselines",
    "unknown_active_accounts",
    "last_harvest_at",
    "harvested_resets",
    "auth_dead_accounts",
    "auth_dead_at",
    "unlanded_switch_attempts",
)


def _merge_control_switch_bookkeeping(
    state: Dict[str, Any], disk: Dict[str, Any]
) -> None:
    """Keep a not-older control-side provider policy group than this tick's base.

    ``codex-rotate`` evaluates and persists its switch before an unlocked tick
    reaches final policy evaluation. ``apply_result_state`` serializes every
    ``PolicyState`` field, so preserve the complete, explicitly enumerated
    policy group whenever its provider's disk switch clock is not older. A tie
    belongs to the durable control write: the tick may replace it only after a
    strictly newer switch. Exhausted subjects and physical-home walls retain
    their independent union strategies.
    """

    providers = state.setdefault("providers", {})
    disk_providers = disk.get("providers") or {}
    if not isinstance(providers, dict) or not isinstance(disk_providers, dict):
        return
    for provider in set(providers) | set(disk_providers):
        memory_provider = providers.setdefault(provider, {})
        disk_provider = disk_providers.get(provider) or {}
        if not isinstance(memory_provider, dict) or not isinstance(disk_provider, dict):
            continue
        memory_switches = memory_provider.get("last_switch_at") or {}
        disk_switches = disk_provider.get("last_switch_at") or {}
        if not isinstance(memory_switches, dict) or not isinstance(disk_switches, dict):
            continue
        memory_stamp = number(memory_switches.get(provider))
        disk_stamp = number(disk_switches.get(provider))
        if disk_stamp is None or (
            memory_stamp is not None and disk_stamp < memory_stamp
        ):
            continue
        for field in CONTROL_OWNED_PROVIDER_SWITCH_BOOKKEEPING_FIELDS:
            if field in disk_provider:
                memory_provider[field] = copy.deepcopy(disk_provider[field])


def _merge_control_probe_ledger(state: Dict[str, Any], disk: Dict[str, Any]) -> None:
    for provider in ("claude", "codex"):
        memory_ledger = _probe_ledger(state, provider)
        for slot, disk_entry in _probe_ledger(disk, provider).items():
            memory_ledger[slot] = _merge_probe_entry(
                memory_ledger.get(slot), disk_entry
            )


def _merge_control_probe_counters(state: Dict[str, Any], disk: Dict[str, Any]) -> None:
    _merge_probe_counter_totals(_probe_counters(state), _probe_counters(disk))


def _merge_control_operational_counters(
    state: Dict[str, Any], disk: Dict[str, Any]
) -> None:
    memory = state.setdefault("operationalCounters", {})
    persisted = disk.get("operationalCounters") or {}
    if isinstance(memory, dict) and isinstance(persisted, dict):
        _merge_numeric_max_map(memory, persisted)
        # `tick_failures` is intentionally a per-exception map, unlike the
        # ordinary scalar counters. A control write during collection must not
        # erase an error type that only the other writer observed.
        memory_failures = memory.get("tick_failures")
        disk_failures = persisted.get("tick_failures")
        if isinstance(memory_failures, dict) or isinstance(disk_failures, dict):
            merged = dict(disk_failures) if isinstance(disk_failures, dict) else {}
            for name, value in (memory_failures or {}).items():
                try:
                    merged[str(name)] = max(int(merged.get(name, 0)), int(value))
                except (TypeError, ValueError):
                    continue
            memory["tick_failures"] = merged


def _lane_entry_clock(value: Any) -> float:
    if not isinstance(value, dict):
        return 0.0
    return max(
        (number(value.get(key)) or 0.0)
        for key in ("updatedAt", "at", "completedAt", "startedAt")
    )


def _merge_late_control_state(
    state: Dict[str, Any], control_lock: "ControlLock",
    persisted: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Rebase stale lane work immediately after a late control-lock acquire."""

    if not _has_control_lock(control_lock):
        raise RuntimeError("late state merge requires control.lock")
    if persisted is None:
        persisted = merge_state(load_json(STATE_PATH, {}))
        merge_control_owned_state(state, persisted)
    lane_state_present = any(
        key in state or key in persisted for key in _CLAUDE_LANE_STATE_KEYS
    )
    if not lane_state_present:
        mark_merged = getattr(control_lock, "mark_state_merged", None)
        if callable(mark_merged):
            mark_merged(state)
        return persisted
    _ensure_claude_lane_state(state)
    _ensure_claude_lane_state(persisted)
    for key in _CLAUDE_LANE_STATE_KEYS:
        memory = state.setdefault(key, {})
        disk = persisted.get(key) or {}
        if not isinstance(memory, dict) or not isinstance(disk, dict):
            continue
        if key == "claudeLaneCounterOperations":
            for operation, applied in disk.items():
                combined = list(memory.get(operation) or [])
                for counter in list(applied or []):
                    if counter not in combined:
                        combined.append(counter)
                memory[operation] = combined
            continue
        for subject, disk_entry in disk.items():
            memory_entry = memory.get(subject)
            if (
                not isinstance(memory_entry, dict)
                or _lane_entry_clock(disk_entry) >= _lane_entry_clock(memory_entry)
            ):
                memory[subject] = copy.deepcopy(disk_entry)
    mark_merged = getattr(control_lock, "mark_state_merged", None)
    if callable(mark_merged):
        mark_merged(state)
    return persisted


def _persist_claude_lane_state(
    state: Dict[str, Any], control_lock: Optional["ControlLock"] = None,
) -> None:
    """Durably acknowledge a lane operation before its journal is cleared.

    Lane counters are reconstructed during recovery, so the disk state is the
    base and the in-memory state wins each monotonic counter/operation merge.
    This is intentionally the opposite direction from the old startup helper.
    """

    handle = _acquire_persistence_lock(control_lock)
    if handle is None:
        if not getattr(control_lock, "state_was_merged", lambda _state: False)(state):
            persisted = _merge_late_control_state(state, control_lock)
            for key in _CLAUDE_LANE_STATE_KEYS:
                if key in state:
                    persisted[key] = copy.deepcopy(state[key])
            persisted["operationalCounters"] = copy.deepcopy(
                state.get("operationalCounters") or {}
            )
            for key, value in state.items():
                if key not in persisted:
                    persisted[key] = copy.deepcopy(value)
            state.clear()
            state.update(persisted)
        _write_control_state(state)
        return
    try:
        persisted = _merge_late_control_state(state, handle)
        for key in _CLAUDE_LANE_STATE_KEYS:
            if key in state:
                persisted[key] = copy.deepcopy(state[key])
        persisted["operationalCounters"] = copy.deepcopy(
            state.get("operationalCounters") or {}
        )
        for key, value in state.items():
            if key not in persisted:
                persisted[key] = copy.deepcopy(value)
        state.clear()
        state.update(persisted)
        _write_control_state(state)
    finally:
        release_control_lock(handle)


def _merge_control_notifications(state: Dict[str, Any], disk: Dict[str, Any]) -> None:
    memory = state.setdefault("notifications", {})
    persisted = disk.get("notifications") or {}
    if isinstance(memory, dict) and isinstance(persisted, dict):
        _merge_numeric_max_map(memory, persisted)


def _merge_control_events(state: Dict[str, Any], disk: Dict[str, Any]) -> None:
    _merge_operational_events(state, disk)


def _merge_control_wall_hit_tombstones(
    state: Dict[str, Any], disk: Dict[str, Any]
) -> None:
    """Union consumed Claude hits without losing either writer's identities."""

    memory = state.setdefault("wallHitTombstones", {})
    persisted = disk.get("wallHitTombstones") or {}
    if not isinstance(memory, dict) or not isinstance(persisted, dict):
        return
    memory_homes = state.setdefault("wallHitTombstoneHomes", {})
    persisted_homes = disk.get("wallHitTombstoneHomes") or {}
    if not isinstance(memory_homes, dict):
        memory_homes = {}
        state["wallHitTombstoneHomes"] = memory_homes
    if not isinstance(persisted_homes, dict):
        persisted_homes = {}
    for hit_hash, disk_entry in persisted.items():
        if not isinstance(disk_entry, dict):
            continue
        memory[str(hit_hash)] = _merge_claude_wall_tombstone_entries(
            memory.get(hit_hash), disk_entry,
        )
        if hit_hash in persisted_homes:
            memory_homes[str(hit_hash)] = str(persisted_homes[hit_hash])
    _migrate_fold38_wall_hit_tombstone_table(state)
    _enforce_claude_wall_hit_tombstone_cap(state)


def _merge_control_wall_stale_sightings(
    state: Dict[str, Any], disk: Dict[str, Any]
) -> None:
    """Union stale banner sightings so one rejection is never counted twice.

    The keepalive control path and the tick both record here. Losing either
    writer's entry would make the next sighting look like the first and
    increment `claude_wall_stale_banners` again for the same banner.
    """

    memory = state.setdefault("wallStaleSightings", {})
    persisted = disk.get("wallStaleSightings") or {}
    if not isinstance(memory, dict) or not isinstance(persisted, dict):
        return
    for hit_hash, disk_entry in persisted.items():
        if not isinstance(disk_entry, dict):
            continue
        entry = memory.get(hit_hash)
        if not isinstance(entry, dict):
            memory[str(hit_hash)] = copy.deepcopy(disk_entry)
            continue
        first_seen = [
            number(item.get("firstSeenAt"))
            for item in (entry, disk_entry)
            if number(item.get("firstSeenAt")) is not None
        ]
        entry["home"] = str(entry.get("home") or disk_entry.get("home") or "")
        entry["firstSeenAt"] = min(first_seen) if first_seen else 0.0
        entry["lastSeenAt"] = max(
            float(number(entry.get("lastSeenAt")) or 0.0),
            float(number(disk_entry.get("lastSeenAt")) or 0.0),
        )
        entry["count"] = max(
            int(number(entry.get("count")) or 0),
            int(number(disk_entry.get("count")) or 0),
        )
    # The union can only grow the map, so the per-home bound is enforced here
    # exactly as the tombstone merger enforces its own: without this a home
    # whose keepalive and tick both wrote sightings crosses the cap and stays
    # there for the fourteen days the age pass takes to reach it.
    for home in {
        str(entry.get("home") or "")
        for entry in memory.values()
        if isinstance(entry, dict)
    }:
        _enforce_claude_wall_stale_sighting_cap(state, home)


def _prune_claude_nudge_reservations(
    state: Dict[str, Any], now: Optional[float] = None,
) -> None:
    """Apply the wall-ledger lifetime and per-home bound to nudge claims."""

    ledger = state.setdefault("claudeNudgeReservations", {})
    if not isinstance(ledger, dict):
        ledger = {}
        state["claudeNudgeReservations"] = ledger
    if now is not None:
        for key, entry in list(ledger.items()):
            reserved_at = number(entry.get("reservedAt")) \
                if isinstance(entry, dict) else None
            if reserved_at is None or float(now) - reserved_at >= \
                    CLAUDE_NUDGE_RESERVATION_SECONDS:
                ledger.pop(key, None)
    grouped: Dict[str, List[Tuple[str, float]]] = {}
    for key, entry in ledger.items():
        if not isinstance(entry, dict):
            continue
        grouped.setdefault(str(entry.get("home") or ""), []).append((
            str(key), float(number(entry.get("reservedAt")) or 0.0),
        ))
    for entries in grouped.values():
        entries.sort(key=lambda item: (item[1], item[0]), reverse=True)
        for key, _reserved_at in entries[CLAUDE_NUDGE_RESERVATIONS_PER_HOME:]:
            ledger.pop(key, None)


def _merge_control_nudge_reservations(
    state: Dict[str, Any], disk: Dict[str, Any],
) -> None:
    """Union durable nudge claims by identity/fingerprint, newest outcome wins."""

    memory = state.setdefault("claudeNudgeReservations", {})
    persisted = disk.get("claudeNudgeReservations") or {}
    if not isinstance(memory, dict) or not isinstance(persisted, dict):
        return
    for key, disk_entry in persisted.items():
        if not isinstance(disk_entry, dict):
            continue
        memory_entry = memory.get(key)
        memory_at = number(memory_entry.get("outcomeAt")) \
            if isinstance(memory_entry, dict) else None
        if memory_at is None and isinstance(memory_entry, dict):
            memory_at = number(memory_entry.get("reservedAt"))
        disk_at = number(disk_entry.get("outcomeAt"))
        if disk_at is None:
            disk_at = number(disk_entry.get("reservedAt"))
        if memory_entry is None or (
            disk_at is not None and (memory_at is None or disk_at >= memory_at)
        ):
            memory[str(key)] = copy.deepcopy(disk_entry)
    _prune_claude_nudge_reservations(state)


# Every field a mutating control command may write while the daemon collects
# without the lock. Adding another control-owned field means adding its
# strategy HERE; the tick has no second, hand-picked fold.
CONTROL_OWNED_STATE_MERGE_TABLE = {
    "operationalCounters": _merge_control_operational_counters,
    # Walls merge before incidents: an incident's resolution is only durable
    # once the latch it reports has been reconciled against its tombstones.
    "providers.*.walled": _merge_control_walled,
    "incidents": _merge_control_incidents,
    "notifications": _merge_control_notifications,
    "providers.*.exhausted": _merge_control_exhaustion,
    "codexGenerations": _merge_control_codex_generations,
    "providers.*.switch-bookkeeping": _merge_control_switch_bookkeeping,
    "probeLedger": _merge_control_probe_ledger,
    "probeCounters": _merge_control_probe_counters,
    "operationalEvents": _merge_control_events,
    "wallHitTombstones": _merge_control_wall_hit_tombstones,
    "wallStaleSightings": _merge_control_wall_stale_sightings,
    "claudeNudgeReservations": _merge_control_nudge_reservations,
}


def merge_control_owned_state(state: Dict[str, Any], disk: Dict[str, Any]) -> None:
    """Apply every collection-phase control merge from one auditable table."""

    for merge in CONTROL_OWNED_STATE_MERGE_TABLE.values():
        merge(state, disk)


def _reset_label(reset_at: Optional[float]) -> str:
    if not isinstance(reset_at, (int, float)):
        return "n/a"
    return utc_stamp(float(reset_at))


def open_incident(
    state: Dict[str, Any],
    provider: str,
    subject: str,
    kind: str,
    incident_class: str,
    detail: str,
    operator_command: str,
    reset_at: Optional[float],
    now: float,
    log: Log,
    notifications_enabled: bool = True,
    hostname: Optional[str] = None,
    control_lock: Optional["ControlLock"] = None,
    log_prefix: str = "",
) -> str:
    """Open once, retry only an undelivered OPEN, and re-alert on class change."""

    iid = incident_id(provider, subject, kind)
    incidents = state.setdefault("incidents", {})
    entry = incidents.get(iid)
    if not isinstance(entry, dict):
        entry = {}
        incidents[iid] = entry
    same_open = entry.get("status") == "open" and entry.get("class") == incident_class
    if same_open:
        # Delivery is one-shot, but operational proof is not frozen at OPEN.
        # Keep the durable incident current even while an undelivered OPEN is
        # inside its retry window, so its eventual retry/RESOLVE carries the
        # current operator remedy rather than the stale first observation.
        entry.update({
            "resetAt": reset_at,
            "operatorCommand": operator_command,
            "detail": detail,
            "updatedAt": float(now),
        })
    if same_open and (entry.get("openSent") or entry.get("deliverySuppressed")):
        return iid
    last_try = entry.get("attemptedAt")
    if same_open and last_try is not None and now - float(last_try) < UNDELIVERED_RETRY_SECONDS:
        return iid

    generation = int(entry.get("generation", 0))
    if not same_open:
        generation += 1
        # These latches belong to one incident generation.  Retaining them when
        # the same stable incident id reopens makes the next wall invisible to
        # both proof counters and RESOLVE delivery.
        for field in (
            "wallDetectedCounted",
            "wallResolvedCounted",
            "resolveAttemptedAt",
            "resolvedAt",
            "resolveSent",
            "deliverySuppressed",
        ):
            entry.pop(field, None)
    entry.update({
        "id": iid,
        "provider": provider,
        "subject": subject,
        "kind": kind,
        "class": incident_class,
        "status": "open",
        "generation": generation,
        "openedAt": float(now),
        "updatedAt": float(now),
        "resetAt": reset_at,
        "operatorCommand": operator_command,
        "detail": detail,
        "attemptedAt": float(now),
        "openSent": False,
    })
    message = (
        "SUBSWITCH event=OPEN incident=%s host=%s provider=%s slot=%s kind=%s "
        "class=%s reset=%s cmd=%s detail=%s"
        % (
            iid,
            hostname or _host_name(),
            provider,
            subject,
            kind,
            incident_class,
            _reset_label(reset_at),
            operator_command,
            detail.replace("\n", " "),
        )
    )
    log.write(log_prefix + message, "WARN")
    if not notifications_enabled:
        # This incident is deliberately observational. Remember that delivery
        # was suppressed so later evaluations do not retry it every 15 minutes.
        entry["deliverySuppressed"] = True
        return iid
    delivered = notify(
        message,
        "incident:%s:open:%s:%d" % (iid, incident_class, generation),
        state,
        now,
        log,
        whatsapp=True,
    )
    if delivered:
        entry["openSent"] = True
        entry["notifiedAt"] = float(now)
        record_operational_event(state, "alert_open", now, provider, kind)
        _persist_delivery_state(state, control_lock)
    return iid


def resolve_incident(
    state: Dict[str, Any],
    provider: str,
    subject: str,
    kind: str,
    now: float,
    log: Log,
    notifications_enabled: bool = True,
    hostname: Optional[str] = None,
    control_lock: Optional["ControlLock"] = None,
    detail: Optional[str] = None,
    log_prefix: str = "",
) -> Optional[str]:
    """Resolve an open incident once; an unseen OPEN resolves silently."""

    iid = incident_id(provider, subject, kind)
    entry = (state.get("incidents") or {}).get(iid)
    if not isinstance(entry, dict) or entry.get("status") != "open":
        return None
    if detail is not None:
        entry["detail"] = detail
        entry["resolvedDetail"] = detail
        entry["updatedAt"] = float(now)
    if not entry.get("openSent") or not notifications_enabled:
        entry.update({
            "status": "resolved", "resolvedAt": float(now),
            "updatedAt": float(now),
        })
        return iid
    last_try = entry.get("resolveAttemptedAt")
    if last_try is not None and now - float(last_try) < UNDELIVERED_RETRY_SECONDS:
        return iid
    entry["resolveAttemptedAt"] = float(now)
    entry["updatedAt"] = float(now)
    message = (
        "SUBSWITCH event=RESOLVE incident=%s host=%s provider=%s slot=%s kind=%s "
        "class=%s reset=%s detail=%s"
        % (
            iid,
            hostname or _host_name(),
            provider,
            subject,
            kind,
            entry.get("class", "unknown"),
            _reset_label(entry.get("resetAt")),
            str(entry.get("detail") or "none").replace("\n", " "),
        )
    )
    log.write(log_prefix + message)
    delivered = notify(
        message,
        "incident:%s:resolve:%d" % (iid, int(entry.get("generation", 1))),
        state,
        now,
        log,
        whatsapp=True,
    )
    if delivered:
        entry.update({
            "status": "resolved", "resolvedAt": float(now),
            "resolveSent": True, "updatedAt": float(now),
        })
        record_operational_event(state, "alert_resolve", now, provider, kind)
        _persist_delivery_state(state, control_lock)
    return iid


def _wall_counter(state: Dict[str, Any], provider: str, field: str) -> None:
    """Increment a persisted watcher counter, repairing partial old state."""

    counters = state.setdefault("wallCounters", {})
    if not isinstance(counters, dict):
        counters = {}
        state["wallCounters"] = counters
    provider_counters = counters.get(provider)
    if not isinstance(provider_counters, dict):
        provider_counters = {}
        counters[provider] = provider_counters
    for name in ("detected", "resolved"):
        value = provider_counters.get(name, 0)
        provider_counters[name] = (
            value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0
        )
    provider_counters[field] += 1


def _wall_subject(provider: str, hit: Dict[str, Any]) -> str:
    """Prefer a validated session identity; use slot metadata only as fallback."""

    session_id = str(hit.get("sessionId") or "").lower()
    session_source = str(hit.get("sessionIdSource") or "")
    if (
        provider == "claude"
        and session_source in ("argv", "jsonl-linux", "jsonl-macos")
        and CLAUDE_UUID_RE.fullmatch(session_id)
    ):
        return session_id
    for key in ("accountId", "slot", "home", "surface", "pane"):
        value = str(hit.get(key) or "")
        if value:
            return value
    return "unknown-%s-wall" % provider


def _claude_wall_reset_label(hit: Dict[str, Any]) -> str:
    """Render the provider deadline in the named zone shown by Claude."""

    reset_at = hit.get("resetsAt")
    if not isinstance(reset_at, (int, float)):
        return "unknown"
    status = str(hit.get("wallStatus") or "")
    zone_match = re.search(
        r"\((?P<zone>UTC|[A-Za-z0-9_+\-]+(?:/[A-Za-z0-9_+\-]+)+)\)\s*$",
        status,
    )
    try:
        zone = ZoneInfo(zone_match.group("zone")) if zone_match else timezone.utc
        return datetime.fromtimestamp(float(reset_at), zone).strftime(
            "%Y-%m-%d %I:%M%p %Z"
        )
    except (KeyError, ValueError, OverflowError, OSError):
        return utc_stamp(float(reset_at))


def evaluate_wall_incidents(
    state: Dict[str, Any], claude_hits: Sequence[Dict[str, Any]],
    codex_hits: Sequence[Dict[str, Any]], now: float, log: Log,
    notifications_enabled: bool, hostname: Optional[str] = None,
    claude_landed: bool = False, codex_landed: bool = False,
    raw_sessions: Optional[Sequence[str]] = None,
    control_lock: Optional[ControlLock] = None,
) -> None:
    """Turn watcher evidence into one stable incident per provider/slot.

    This deliberately runs after execution: the OPEN describes whether the
    managed pane is pending or has landed. Codex keeps the historical landed-
    resume resolution; a Claude account wall remains open through its parsed
    reset. Incidents are the only wall delivery mechanism, preventing a
    duplicate generic hard-limit alert.
    """

    active_ids = set()
    cleared_ids = {
        incident_id("claude", str(subject), "wall")
        for subject in state.get("wallClearedSubjects", [])
        if str(subject)
    }
    raw_session_names = {str(value) for value in (raw_sessions or [])}
    claude_sessions: Dict[str, List[str]] = {}
    for hit in claude_hits:
        subject = str(hit.get("home") or _wall_subject("claude", hit))
        raw_hit_sessions = hit.get("sessions")
        hit_sessions = [
            str(value) for value in raw_hit_sessions or () if str(value)
        ] if isinstance(raw_hit_sessions, (list, tuple)) else []
        hit_session = str(hit.get("session") or "")
        if hit_session and hit_session not in hit_sessions:
            hit_sessions.append(hit_session)
        claude_sessions.setdefault(subject, [])
        for session in hit_sessions:
            if session not in claude_sessions[subject]:
                claude_sessions[subject].append(session)
    for provider, hits, landed, pane_store in (
        ("claude", claude_hits, claude_landed, state.setdefault("claudePanes", {})),
        ("codex", codex_hits, codex_landed, state.setdefault("panes", {})),
    ):
        for hit in hits:
            subject = (
                str(hit.get("home") or _wall_subject(provider, hit))
                if provider == "claude" else _wall_subject(provider, hit)
            )
            kind = "walled-account" if provider == "claude" else "wall"
            iid = incident_id(provider, subject, kind)
            first_for_incident = iid not in active_ids
            active_ids.add(iid)
            session = str(hit.get("session") or "")
            raw_session = str(hit.get("rawSession") or "")
            if not raw_session and session in raw_session_names:
                raw_session = session
            shadow_remedy = str((pane_store.get(str(hit.get("pane") or "")) or {}).get("shadowManualRemedy") or "")
            pane = str(hit.get("pane") or "")
            pane_state = pane_store.get(pane) if pane else None
            pending_busy = bool(
                isinstance(pane_state, dict) and pane_state.get("pendingBusy")
            )
            operator_command = (
                "forge-resume %s" % raw_session if raw_session else
                "auto-resume pending (busy)" if pending_busy else
                "auto-resume %s" % ("landed" if landed else "pending")
            )
            reset_value = hit.get("resetsAt")
            reset_at = float(reset_value) if isinstance(reset_value, (int, float)) else None
            if first_for_incident:
                if provider == "claude":
                    sessions = sorted(
                        value for value in claude_sessions.get(subject, [])
                        if value and value != "unknown"
                        and re.fullmatch(r"%\d+", value) is None
                    )
                    remedy_parts: List[str]
                    try:
                        remedy_parts = shlex.split(shadow_remedy)
                    except ValueError:
                        remedy_parts = []
                    safe_shadow_remedy = bool(
                        len(remedy_parts) == 2
                        and Path(remedy_parts[0]).name == "forge-resume"
                        and re.fullmatch(r"%\d+", remedy_parts[1]) is None
                    )
                    resume_command = (
                        shadow_remedy
                        if sessions and safe_shadow_remedy else
                        "forge-resume %s" % sessions[0]
                        if sessions else ""
                    )
                    if hit.get("fableCapNoPeer"):
                        # No peer can serve Fable, so there is nothing to
                        # resume onto and a nudge would only re-hit the cap.
                        detail = (
                            "Fable weekly cap and no peer account above the "
                            "Fable reserve floor; switch the model in the "
                            "session (/model) or wait for %s; sessions on "
                            "this home: %s"
                            % (
                                _claude_wall_reset_label(hit),
                                ", ".join(sessions) or "unknown",
                            )
                        )
                        operator_command = "/model"
                    else:
                        detail = (
                            "the window resets at %s; sessions on this home: %s%s"
                            % (
                                _claude_wall_reset_label(hit),
                                ", ".join(sessions) or "unknown",
                                "; resume elsewhere: %s" % resume_command
                                if resume_command else "",
                            )
                        )
                        operator_command = resume_command
                else:
                    detail = "confirmed provider wall in pane %s" % (
                        hit.get("pane") or hit.get("surface") or "unknown"
                    )
                    if not raw_session and shadow_remedy:
                        detail += "; shadow mode manual remedy: %s" % shadow_remedy
                open_incident(
                    state, provider, subject, kind, "wall",
                    detail,
                    operator_command, reset_at, now, log, notifications_enabled,
                    hostname, control_lock=control_lock,
                )
            entry = state["incidents"].get(iid) or {}
            if not entry.get("wallDetectedCounted"):
                _wall_counter(state, provider, "detected")
                entry["wallDetectedCounted"] = True
                _persist_delivery_state(state, control_lock=control_lock)

            if pane:
                pane_store.setdefault(pane, {})["wallIncidentSubject"] = subject
            pane_state = pane_store.get(pane) if pane else None
            resumed = isinstance(pane_state, dict) and pane_state.get("lastResumeAt") == now
            if landed and resumed and kind != "walled-account":
                resolve_incident(
                    state, provider, subject, kind, now, log,
                    notifications_enabled, hostname, control_lock=control_lock,
                )
                if entry.get("status") == "resolved" and not entry.get("wallResolvedCounted"):
                    _wall_counter(state, provider, "resolved")
                    entry["wallResolvedCounted"] = True
                    _persist_delivery_state(state, control_lock=control_lock)

    # Claude account walls live until the provider deadline even after a pane
    # resumes elsewhere. Codex retains its historical clear-or-reset contract.
    for iid, entry in list((state.get("incidents") or {}).items()):
        if not isinstance(entry, dict) or entry.get("kind") not in (
            "wall", "walled-account"
        ):
            continue
        if entry.get("status") != "open":
            continue
        reset_at = entry.get("resetAt")
        reset_elapsed = isinstance(reset_at, (int, float)) and now >= float(reset_at)
        provider = str(entry.get("provider") or "")
        subject = str(entry.get("subject") or "")
        if provider == "claude" and entry.get("kind") == "walled-account":
            if subject in {
                str(home) for home in (state.get("claudeDialogWaitingHomes") or {})
            }:
                resolve_incident(
                    state, provider, subject, "walled-account", now, log,
                    notifications_enabled, hostname, control_lock=control_lock,
                    detail="usage-limit dialog is continuing shortly",
                )
                continue
            if not reset_elapsed:
                continue
            resolve_incident(
                state, provider, subject, "walled-account", now, log,
                notifications_enabled, hostname, control_lock=control_lock,
                detail="provider wall window reset",
            )
            if entry.get("status") == "resolved" and not entry.get("wallResolvedCounted"):
                _wall_counter(state, provider, "resolved")
                entry["wallResolvedCounted"] = True
                _persist_delivery_state(state, control_lock=control_lock)
            continue
        if iid in active_ids:
            continue
        if iid not in cleared_ids and not reset_elapsed:
            continue
        resolve_incident(
            state, provider, subject, str(entry.get("kind")), now, log,
            notifications_enabled, hostname, control_lock=control_lock,
        )
        if entry.get("status") == "resolved" and not entry.get("wallResolvedCounted"):
            _wall_counter(state, provider, "resolved")
            entry["wallResolvedCounted"] = True
            _persist_delivery_state(state, control_lock=control_lock)
    state.pop("wallClearedSubjects", None)


VISIBILITY_POINTER_AFTER_SECONDS = 60 * 60.0
VISIBILITY_WALLED_AFTER_SECONDS = 3 * 60.0
VISIBILITY_USAGE_STALE_SECONDS = 1800.0  # 2x the probe interval: the one-tick boundary overshoot is not staleness
VISIBILITY_TOKEN_EXPIRING_SECONDS = 48 * 60 * 60.0


def _visibility_guard_state(
    state: Dict[str, Any], create: bool = False,
) -> Dict[str, Any]:
    """Return observational guard state without creating quiet-tick state."""

    guards = state.get("visibilityGuards")
    if isinstance(guards, dict):
        return guards
    if not create:
        return {}
    guards = {}
    state["visibilityGuards"] = guards
    return guards


def _increment_visibility_guard_counter(state: Dict[str, Any], name: str) -> None:
    """Keep every visibility-guard mutation in its isolated state namespace."""

    counters = _visibility_guard_state(state, create=True).setdefault("counters", {})
    if not isinstance(counters, dict):
        counters = {}
        _visibility_guard_state(state, create=True)["counters"] = counters
    try:
        value = int(counters.get(name, 0))
    except (TypeError, ValueError):
        value = 0
    counters[name] = value + 1


def _visibility_expiry(value: Any) -> Optional[float]:
    expiry = number(value)
    if expiry is None:
        return None
    return expiry / 1000.0 if expiry > 10_000_000_000 else expiry


def evaluate_visibility_guards(
    state: Dict[str, Any], claude_config: Dict[str, Any],
    snapshot: ProviderSnapshot, result: PolicyResult,
    wall_hits: Sequence[Dict[str, Any]], landed: bool, now: float, log: Log,
    notifications_enabled: bool, control_lock: Optional["ControlLock"] = None,
) -> None:
    """Report prolonged routing/telemetry trouble; this never changes policy."""

    try:
        _evaluate_visibility_guards(
            state, claude_config, snapshot, result, wall_hits, landed, now, log,
            notifications_enabled, control_lock,
        )
    except Exception as error:  # noqa: BLE001 - guards are strictly observational
        try:
            _increment_visibility_guard_counter(state, "guard_skipped")
        except Exception:  # noqa: BLE001 - even broken guard bookkeeping is non-fatal
            pass
        try:
            log.write("VISIBILITY GUARD: skipped: %s" % error, "WARN")
        except Exception:  # noqa: BLE001 - logging must not turn a guard into a tick failure
            pass


def _evaluate_visibility_guards(
    state: Dict[str, Any], claude_config: Dict[str, Any],
    snapshot: ProviderSnapshot, result: PolicyResult,
    wall_hits: Sequence[Dict[str, Any]], landed: bool, now: float, log: Log,
    notifications_enabled: bool, control_lock: Optional["ControlLock"] = None,
) -> None:
    """Evaluate visibility guards after their input shape has been validated."""

    guards = _visibility_guard_state(state)
    config_value = policy_config(claude_config, {}, "claude")
    snapshot_ids = {account.account_id for account in snapshot.accounts}
    healthy_ids = {
        account.account_id for account in result.accounts if account.healthy
    }
    rank_available = bool(snapshot.accounts) and healthy_ids.issubset(snapshot_ids)
    if rank_available:
        ranked = rank_healthy_accounts(snapshot, result.accounts, config_value, now)
    else:
        _increment_visibility_guard_counter(state, "guard_skipped")
        ranked = ()
    pointer = str(snapshot.active_account_id or "")
    rank_one = ranked[0].account_id if ranked else ""
    if not pointer:
        _increment_visibility_guard_counter(state, "guard_skipped")
    elif rank_one and pointer != rank_one:
        guards = _visibility_guard_state(state, create=True)
        pointer_guard = guards.setdefault("pointerOffRank", {})
        _increment_visibility_guard_counter(state, "pointer_off_rank")
        if pointer_guard.get("pointer") != pointer or pointer_guard.get("rankOne") != rank_one:
            pointer_guard.update({"pointer": pointer, "rankOne": rank_one, "since": float(now)})
        if now - float(pointer_guard.get("since", now)) >= VISIBILITY_POINTER_AFTER_SECONDS:
            open_incident(
                state, "claude", "fleet", "pointer-off-rank", "visibility",
                "pointer account %s differs from rank-1 account %s for at least 60 minutes"
                % (pointer, rank_one),
                "cswap switch %s --json" % rank_one, None, now, log,
                notifications_enabled, control_lock=control_lock,
                log_prefix="VISIBILITY GUARD: ",
            )
    else:
        guards.pop("pointerOffRank", None)
        if rank_available:
            for entry in list((state.get("incidents") or {}).values()):
                if isinstance(entry, dict) and entry.get("kind") == "pointer-off-rank" \
                        and entry.get("status") == "open":
                    resolve_incident(state, "claude", str(entry.get("subject") or "fleet"),
                                     "pointer-off-rank", now, log, notifications_enabled,
                                     control_lock=control_lock,
                                     log_prefix="VISIBILITY GUARD: ")

    ledger = (state.get("probeLedger") or {}).get("claude") or {}
    stale_slots = set()
    telemetry_available = bool(snapshot.accounts)
    if not telemetry_available:
        _increment_visibility_guard_counter(state, "guard_skipped")
    else:
        for account in snapshot.accounts:
            entry = ledger.get(account.account_id) if isinstance(ledger, dict) else None
            observed_at = number(account.observed_at)
            if observed_at is None and isinstance(entry, dict):
                observed_at = number(entry.get("observed_at"))
            if (
                observed_at is not None and now - observed_at > VISIBILITY_USAGE_STALE_SECONDS
                and _direct_outcome_reason(entry) == "success"
            ):
                slot = str(account.account_id)
                stale_slots.add(slot)
                _increment_visibility_guard_counter(state, "usage_stale")
                open_incident(
                    state, "claude", slot, "usage-stale", "visibility",
                    "usage observation is %.0fs old after a successful direct call" % (now - observed_at),
                    "cswap list --json", None, now, log, notifications_enabled,
                    control_lock=control_lock, log_prefix="VISIBILITY GUARD: ",
                )
        for entry in list((state.get("incidents") or {}).values()):
            if isinstance(entry, dict) and entry.get("kind") == "usage-stale" \
                    and entry.get("status") == "open" and str(entry.get("subject")) not in stale_slots:
                resolve_incident(state, "claude", str(entry.get("subject") or ""),
                                 "usage-stale", now, log, notifications_enabled,
                                 control_lock=control_lock,
                                 log_prefix="VISIBILITY GUARD: ")

    panes = sorted({str(hit.get("pane") or "unknown") for hit in wall_hits})
    if panes and not landed:
        guards = _visibility_guard_state(state, create=True)
        wall_guard = guards.setdefault("walledNoTarget", {})
        _increment_visibility_guard_counter(state, "walled_no_target")
        dead = result.next_state.auth_dead_accounts.get("claude", {})
        candidates = [account for account in result.accounts if account.account_id != pointer]
        reason = (
            "lane shadow" if _claude_lane_homes(claude_config) and lane_mode(claude_config) == "shadow" else
            "auth-dead" if candidates and all(account.auth_dead or dead.get(account.account_id) for account in candidates) else
            "all candidates walled"
        )
        if wall_guard.get("panes") != panes or wall_guard.get("reason") != reason:
            wall_guard.update({"panes": panes, "reason": reason, "since": float(now)})
        if now - float(wall_guard.get("since", now)) >= VISIBILITY_WALLED_AFTER_SECONDS:
            open_incident(
                state, "claude", "fleet", "walled-no-target", "visibility",
                "walled panes: %s; target did not land: %s" % (", ".join(panes), reason),
                "cswap list --json", None, now, log, notifications_enabled,
                control_lock=control_lock, log_prefix="VISIBILITY GUARD: ",
            )
    else:
        guards.pop("walledNoTarget", None)
        resolve_incident(state, "claude", "fleet", "walled-no-target", now, log,
                         notifications_enabled, control_lock=control_lock,
                         log_prefix="VISIBILITY GUARD: ")

    expiring_slots = set()
    soonest: Optional[float] = None
    homes = resolve_claude_homes(claude_config)
    credentials_complete = bool(homes)
    if not homes:
        _increment_visibility_guard_counter(state, "guard_skipped")
    for index, home in enumerate(homes, 1):
        try:
            payload = load_private_json(Path(home) / ".credentials.json")
        except (OSError, ValueError):
            credentials_complete = False
            _increment_visibility_guard_counter(state, "guard_skipped")
            continue
        oauth = payload.get("claudeAiOauth") if isinstance(payload, dict) else None
        if not isinstance(oauth, dict):
            continue
        expiry = _visibility_expiry(oauth.get("refreshTokenExpiresAt"))
        if expiry is None:
            continue
        soonest = expiry if soonest is None else min(soonest, expiry)
        slot = str(index)
        if expiry - now < VISIBILITY_TOKEN_EXPIRING_SECONDS:
            expiring_slots.add(slot)
            _increment_visibility_guard_counter(state, "token_family_expiring")
            email = str(oauth.get("email") or oauth.get("emailAddress") or "slot-%s" % slot)
            open_incident(
                state, "claude", slot, "token-family-expiring", "visibility",
                "refresh token family expires %s" % utc_stamp(expiry),
                "~/Code/subswitch/bin/claude-relogin.sh %s" % email,
                expiry, now, log, notifications_enabled, control_lock=control_lock,
                log_prefix="VISIBILITY GUARD: ",
            )
    if soonest is not None:
        _visibility_guard_state(state, create=True)["soonestTokenExpiry"] = soonest
    if credentials_complete:
        for entry in list((state.get("incidents") or {}).values()):
            if isinstance(entry, dict) and entry.get("kind") == "token-family-expiring" \
                    and entry.get("status") == "open" and str(entry.get("subject")) not in expiring_slots:
                resolve_incident(state, "claude", str(entry.get("subject") or ""),
                                 "token-family-expiring", now, log, notifications_enabled,
                                 control_lock=control_lock,
                                 log_prefix="VISIBILITY GUARD: ")


def _http_429_error(value: Any) -> bool:
    return bool(re.search(r"(?:http(?: error)?\s*)?\b429\b", str(value or ""), re.IGNORECASE))


def _incident_class(error: Any) -> str:
    text = str(error or "")
    if DEAD_AUTH_RE.search(text) or AUTH_SHAPED_RE.search(text) or re.search(
        r"relogin|required login|sign.?in required", text, re.IGNORECASE
    ):
        return "auth-dead"
    if re.search(r"usage.?limit|hard.?wall|\bwalled\b|\bblocked\b", text, re.IGNORECASE):
        return "walled"
    if re.search(
        r"transport|network|timeout|timed out|dns|connection|"
        r"\bHTTP(?:\s+Error)?\s+403\b",
        text,
        re.IGNORECASE,
    ):
        return "transport"
    return "unavailable"


def _account_reset(snapshot: ProviderSnapshot, subject: str) -> Optional[float]:
    for account in snapshot.accounts:
        if account.account_id != subject:
            continue
        resets = [
            window.resets_at for window in account.windows
            if isinstance(window.resets_at, (int, float))
        ]
        return min(resets) if resets else None
    return None


def _proc_status(path: Path) -> Tuple[Optional[str], Optional[int]]:
    parent: Optional[str] = None
    effective_uid: Optional[int] = None
    try:
        for line in (path / "status").read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("PPid:"):
                value = line.split(":", 1)[1].strip()
                parent = value if value.isdigit() else None
            elif line.startswith("Uid:"):
                values = line.split()
                if len(values) >= 3 and values[2].isdigit():
                    effective_uid = int(values[2])
    except OSError:
        pass
    return parent, effective_uid


def _same_realpath(path: str, expected: Path) -> bool:
    try:
        return Path(path).expanduser().resolve() == expected.expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        return False


def _claude_identity(argv: Sequence[str]) -> bool:
    if not argv:
        return False
    if Path(argv[0]).name == "claude":
        return True
    return any(
        str(argument).replace("\\", "/").endswith(
            "/@anthropic-ai/claude-code/cli.js"
        )
        for argument in argv
    )


def _codex_identity(argv: Sequence[str], executable: str = "") -> bool:
    """Recognize Codex TUIs in the shared process inventory."""

    candidates = [executable] + [str(argument) for argument in argv]
    return any(
        Path(candidate).name.lower().startswith("codex")
        or "/@openai/codex/" in candidate.replace("\\", "/").lower()
        for candidate in candidates if candidate
    )


def _claude_diagnostic(argv: Sequence[str]) -> bool:
    return any(argument in ("--version", "-v", "doctor", "--help") for argument in argv[1:])


def _legacy_probe_arguments(argv: Sequence[str]) -> bool:
    """Identify only the exact pre-`SUBSWITCH_PROBE` one-shot shape."""

    if not argv or Path(str(argv[0])).name != "claude":
        return False
    body = list(argv[1:])
    prompt: Optional[str] = None
    if len(body) == 2 and body[0] == "-p":
        prompt = body[1]
    elif len(body) == 4 and body[0] == "--model" and body[2] == "-p":
        prompt = body[3]
    return isinstance(prompt, str) and prompt.startswith(LEGACY_PROBE_PROMPT_PREFIX)


def _legacy_probe_context(row: Dict[str, Any], argv: Sequence[str]) -> bool:
    """Constrain a markerless orphan to daemon-owned launch locations."""

    script_dir = Path(__file__).resolve().parent
    cwd = str(row.get("cwd") or "")
    return bool(cwd and (
        _same_realpath(cwd, script_dir) or _same_realpath(cwd, CONFIG_ROOT)
    ))


def _legacy_probe(row: Dict[str, Any], argv: Sequence[str]) -> bool:
    age = row.get("age_seconds")
    return bool(
        str(row.get("parent") or "") == "1"
        and isinstance(age, (int, float))
        and 0 <= float(age) < LEGACY_PROBE_MAX_AGE_SECONDS
        and _legacy_probe_arguments(argv)
        and _legacy_probe_context(row, argv)
    )


def _process_descends_from(
    pid: str, ancestor: str, inventory: Dict[str, Dict[str, Any]]
) -> bool:
    current = pid
    seen = set()
    while current and current not in seen:
        if current == ancestor:
            return True
        seen.add(current)
        current = str((inventory.get(current) or {}).get("parent") or "")
    return False


def _classify_claude_inventory(
    inventory: Dict[str, Dict[str, Any]], local_bin: Path,
    daemon_pid: int, daemon_uid: int, darwin: bool = False,
) -> Dict[str, Dict[str, Any]]:
    shim = local_bin / "claude"
    for pid, row in inventory.items():
        argv = row.get("argv") or []
        is_claude = _claude_identity(argv)
        excluded = (
            row.get("uid") != daemon_uid
            or _process_descends_from(pid, str(daemon_pid), inventory)
            or _claude_diagnostic(argv)
        )
        environment = row.get("environment") or []
        # Linux can read environ and excludes the explicit origin marker.
        # Darwin cannot read peer environments; the daemon PPID walk above is
        # the documented equivalent for subswitch-owned one-shots there.
        if not darwin and any(item == "SUBSWITCH_PROBE=1" for item in environment):
            excluded = True
        legacy_probe = bool(is_claude and not excluded and _legacy_probe(row, argv))
        if legacy_probe:
            excluded = True
        managed_env = any(item.startswith("CLAUDE_CONFIG_DIR=") for item in environment)
        executable = str(row.get("executable") or "")
        argv0 = str(argv[0]) if argv else ""
        managed_shim = _same_realpath(executable, shim) or _same_realpath(argv0, shim)
        row["legacy_probe"] = legacy_probe
        row["claude"] = bool(is_claude and not excluded)
        row["raw"] = bool(is_claude and not excluded and not (managed_env or managed_shim))
    return inventory


def _linux_uptime_seconds(proc_root: Path) -> Optional[float]:
    try:
        return float((proc_root / "uptime").read_text(encoding="utf-8").split()[0])
    except (OSError, ValueError, IndexError):
        return None


def _linux_process_age_seconds(
    process_dir: Path, uptime_seconds: Optional[float]
) -> Optional[float]:
    """Calculate age from `/proc/<pid>/stat` field 22 (starttime)."""

    if uptime_seconds is None:
        return None
    try:
        fields = (process_dir / "stat").read_text(encoding="utf-8", errors="replace").rsplit(")", 1)[1].split()
        start_ticks = float(fields[19])  # field 22; fields begin at state (3).
        ticks_per_second = float(os.sysconf("SC_CLK_TCK"))
        if ticks_per_second <= 0:
            return None
        return max(0.0, uptime_seconds - start_ticks / ticks_per_second)
    except (OSError, ValueError, IndexError, AttributeError):
        return None


def _linux_process_start_time(process_dir: Path) -> Optional[float]:
    """Return Linux's stable per-boot process start tick."""

    try:
        fields = (process_dir / "stat").read_text(
            encoding="utf-8", errors="replace"
        ).rsplit(")", 1)[1].split()
        return float(fields[19])
    except (OSError, ValueError, IndexError, AttributeError):
        return None


def _linux_claude_inventory(
    proc_root: Path, local_bin: Path, daemon_pid: int, daemon_uid: int
) -> Dict[str, Dict[str, Any]]:
    inventory: Dict[str, Dict[str, Any]] = {}
    try:
        process_dirs = list(proc_root.iterdir())
    except OSError:
        return inventory
    uptime_seconds = _linux_uptime_seconds(proc_root)
    for process_dir in process_dirs:
        if not process_dir.name.isdigit() or not process_dir.is_dir():
            continue
        try:
            command = (process_dir / "cmdline").read_bytes().split(b"\0")
            environment = (process_dir / "environ").read_bytes().split(b"\0")
        except OSError:
            continue
        argv = [item.decode("utf-8", "replace") for item in command if item]
        decoded_environment = [
            item.decode("utf-8", "replace") for item in environment if item
        ]
        try:
            executable = os.readlink(str(process_dir / "exe"))
        except OSError:
            executable = ""
        try:
            cwd = os.readlink(str(process_dir / "cwd"))
        except OSError:
            cwd = ""
        parent, effective_uid = _proc_status(process_dir)
        row = {
            "parent": parent, "uid": effective_uid, "argv": argv,
            "environment": decoded_environment, "executable": executable,
            "cwd": cwd,
            "age_seconds": _linux_process_age_seconds(process_dir, uptime_seconds),
            "start_time": _linux_process_start_time(process_dir),
        }
        if _claude_identity(argv) or _codex_identity(argv, executable):
            open_paths = _linux_resume_open_paths(process_dir.name, proc_root)
            if open_paths is not None:
                row["open_paths"] = open_paths
        inventory[process_dir.name] = row
    return _classify_claude_inventory(
        inventory, local_bin, daemon_pid, daemon_uid
    )


def _darwin_claude_inventory(
    local_bin: Path, daemon_pid: int, daemon_uid: int,
    ps_output: Optional[str] = None,
    include_resume_evidence: bool = False,
) -> Dict[str, Dict[str, Any]]:
    inventory: Dict[str, Dict[str, Any]] = {}
    if ps_output is None:
        code, ps_output, _ = run_command(
            ["ps", "-axo", "pid=,uid=,ppid=,etimes=,comm=,args="], timeout=10
        )
        if code != 0:
            return inventory
    for line in (ps_output or "").splitlines():
        parts = line.strip().split(None, 5)
        if len(parts) < 5 or not all(item.isdigit() for item in parts[:4]):
            continue
        pid, uid, parent, elapsed = parts[:4]
        body = parts[5] if len(parts) > 5 else parts[4]
        try:
            argv = shlex.split(body)
        except ValueError:
            argv = body.split()
        inventory[pid] = {
            "parent": parent, "uid": int(uid), "argv": argv,
            "environment": [], "executable": argv[0] if argv else "",
            "age_seconds": float(elapsed),
        }
    if include_resume_evidence:
        resume_pids = [
            pid for pid, row in inventory.items()
            if _claude_identity(row.get("argv") or [])
            or _codex_identity(
                row.get("argv") or [], str(row.get("executable") or "")
            )
        ]
        claude_pids = [
            pid for pid in resume_pids
            if _claude_identity((inventory.get(pid) or {}).get("argv") or [])
        ]
        for pid in claude_pids:
            code, expanded, _ = run_command(
                ["ps", "eww", "-o", "command=", "-p", pid], timeout=5
            )
            if code == 0:
                try:
                    words = shlex.split(expanded.strip())
                except ValueError:
                    words = expanded.split()
                inventory[pid]["environment"] = [
                    word for word in words
                    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", word)
                ]
        if resume_pids:
            lsof = "/usr/sbin/lsof" if Path("/usr/sbin/lsof").is_file() else (shutil.which("lsof") or "lsof")
            code, held_output, _ = run_command(
                [lsof, "-a", "-p", ",".join(resume_pids), "-Fn"], timeout=10
            )
            if code in (0, 1):
                for pid in resume_pids:
                    inventory[pid]["open_paths"] = []
                current_pid = ""
                for record in held_output.splitlines():
                    if record.startswith("p") and record[1:] in inventory:
                        current_pid = record[1:]
                    elif current_pid and record.startswith("n"):
                        inventory[current_pid].setdefault("open_paths", []).append(record[1:])
    # Darwin's `ps` inventory does not carry the process working directory.
    # Query only possible legacy one-shots in one bounded lsof call.  An lsof
    # failure deliberately leaves cwd unknown, which keeps the process raw.
    candidate_pids = [
        pid for pid, row in inventory.items()
        if row.get("uid") == daemon_uid
        and str(row.get("parent") or "") == "1"
        and isinstance(row.get("age_seconds"), (int, float))
        and 0 <= float(row["age_seconds"]) < LEGACY_PROBE_MAX_AGE_SECONDS
        and _legacy_probe_arguments(row.get("argv") or [])
    ]
    if candidate_pids:
        code, cwd_output, _ = run_command(
            ["lsof", "-a", "-p", ",".join(candidate_pids), "-d", "cwd", "-Fn"],
            timeout=5,
        )
        if code == 0:
            current_pid: Optional[str] = None
            is_cwd = False
            candidates = set(candidate_pids)
            for line in cwd_output.splitlines():
                if line.startswith("p"):
                    current_pid = line[1:]
                    is_cwd = False
                elif line.startswith("f"):
                    is_cwd = line[1:] == "cwd"
                elif line.startswith("n") and is_cwd and current_pid in candidates:
                    inventory[current_pid]["cwd"] = line[1:]
                    is_cwd = False
    return _classify_claude_inventory(
        inventory, local_bin, daemon_pid, daemon_uid, darwin=True
    )


def _system_claude_inventory_source() -> Dict[str, Dict[str, Any]]:
    """Read the host inventory for production ticks only."""

    local_bin = Path.home() / ".local" / "bin"
    daemon_pid = os.getpid()
    daemon_uid = os.geteuid()
    if CLAUDE_PROC_ROOT.is_dir():
        return _linux_claude_inventory(
            CLAUDE_PROC_ROOT, local_bin, daemon_pid, daemon_uid
        )
    return _darwin_claude_inventory(
        local_bin, daemon_pid, daemon_uid, include_resume_evidence=True
    )


def _live_claude_homes_from_inventory(
    inventory: Dict[str, Dict[str, Any]],
) -> set:
    """Return every home owned by a live, non-probe Claude process."""

    homes = set()
    for pid, row in inventory.items():
        if not isinstance(row, dict) or not row.get("claude"):
            continue
        info = _claude_process_argv(str(pid), inventory)
        if info is None:
            # An unclassifiable live Claude process makes idleness unprovable.
            homes.add("*")
            continue
        try:
            homes.add(str(Path(info[1]).expanduser().resolve()))
        except (OSError, RuntimeError, ValueError):
            homes.add("*")
    return homes


def _pane_contains_pid(
    pane_pid: str, candidate_pid: str, inventory: Dict[str, Dict[str, Any]]
) -> bool:
    current = candidate_pid
    seen = set()
    while current and current not in seen:
        if current == pane_pid:
            return True
        seen.add(current)
        current = str((inventory.get(current) or {}).get("parent") or "")
    return False


def measure_claude_session_hygiene(
    proc_root: Path = Path("/proc"),
    registry_path: Optional[Path] = None,
    tmux_output: Optional[str] = None,
    local_bin: Optional[Path] = None,
    darwin_ps_output: Optional[str] = None,
    daemon_pid: Optional[int] = None,
    daemon_uid: Optional[int] = None,
    inventory_source: Optional[Callable[[], Dict[str, Dict[str, Any]]]] = None,
) -> Dict[str, Any]:
    """Measure Claude processes the account shim/forge registry cannot manage."""

    local_bin = local_bin or (Path.home() / ".local" / "bin")
    daemon_pid = os.getpid() if daemon_pid is None else daemon_pid
    daemon_uid = os.geteuid() if daemon_uid is None else daemon_uid
    inventory = (
        inventory_source()
        if inventory_source is not None
        else (
            _linux_claude_inventory(proc_root, local_bin, daemon_pid, daemon_uid)
            if proc_root.is_dir()
            else _darwin_claude_inventory(
                local_bin, daemon_pid, daemon_uid, darwin_ps_output
            )
        )
    )
    if tmux_output is None:
        code, output, _ = run_command(
            tmux_argv_process_inventory_panes(), timeout=10,
        )
        tmux_output = output if code == 0 else ""
    registry_path = registry_path or (Path.home() / ".config" / "forge" / "registry.tsv")
    registered = set()
    try:
        for line in registry_path.read_text(encoding="utf-8", errors="replace").splitlines():
            session = line.split("\t", 1)[0]
            if session and not session.startswith("#"):
                registered.add(session)
    except OSError:
        pass

    claude_pids_all = {pid for pid, row in inventory.items() if row.get("claude")}
    raw_pids = {pid for pid, row in inventory.items() if row.get("raw")}
    unregistered = 0
    raw_sessions = set()
    raw_panes = set()
    for line in (tmux_output or "").splitlines():
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        session, pane_pid = parts[0], parts[1]
        claude_pids = {
            pid for pid in claude_pids_all
            if _pane_contains_pid(pane_pid, pid, inventory)
        }
        if not claude_pids:
            continue
        if session not in registered:
            unregistered += 1
        if claude_pids & raw_pids:
            raw_sessions.add(session)
            raw_panes.add(pane_pid)
    return {
        "raw_claude_processes": len(raw_pids),
        "unregistered_claude_panes": unregistered,
        "raw_sessions": sorted(raw_sessions),
        "raw_panes": sorted(raw_panes),
    }


def alert_raw_claude_processes(
    state: Dict[str, Any], metrics: Dict[str, Any], now: float, log: Log,
    notifications_enabled: bool = True, hostname: Optional[str] = None,
    control_lock: Optional[ControlLock] = None,
) -> None:
    count = int(metrics.get("raw_claude_processes", 0))
    if count <= 0:
        resolve_incident(
            state, "claude", "host", "unmanaged-session", now, log,
            notifications_enabled, hostname, control_lock,
        )
        return
    raw_sessions = [str(value) for value in metrics.get("raw_sessions") or []]
    raw_panes = [str(value) for value in metrics.get("raw_panes") or []]
    sessions = ",".join(raw_sessions) or "unknown"
    operator_command = (
        ",".join("forge-resume %s" % session for session in raw_sessions)
        if raw_sessions else
        "attach with forge pane=%s" % (",".join(raw_panes) or "unknown")
    )
    open_incident(
        state,
        provider="claude",
        subject="host",
        kind="unmanaged-session",
        incident_class="raw-process",
        detail=(
            "%d raw Claude process(es), sessions=%s; restart this session through "
            "forge so it is account-managed" % (count, sessions)
        ),
        operator_command=operator_command,
        reset_at=None,
        now=now,
        log=log,
        notifications_enabled=notifications_enabled,
        hostname=hostname,
        control_lock=control_lock,
    )


def _compact_counts(
    values: Dict[str, int], aliases: Optional[Dict[str, str]] = None,
    maximum: int = 32,
) -> str:
    if not values:
        return "none"
    aliases = aliases or {}
    pairs = [(aliases.get(key, key[:6]), int(values[key])) for key in sorted(values)]
    text = ",".join("%s:%d" % pair for pair in pairs)
    if len(text) <= maximum:
        return text
    # Known runtime kinds fit individually. This fallback keeps the total exact
    # if a future call kind is added before its compact code is documented.
    return "other:%d" % sum(count for _, count in pairs)


def _switch_reason(value: str) -> str:
    lowered = value.lower()
    for needle, label in (
        ("auth", "auth"), ("hard limit", "hard_limit"),
        ("ladder", "ladder"), ("harvest", "harvest"),
        ("threshold", "threshold"), ("unlanded", "retry"),
    ):
        if needle in lowered:
            return label
    compact = re.sub(r"[^a-z0-9]+", "_", lowered).strip("_")
    return compact[:20] or "other"


def _rolling_counts(
    state: Dict[str, Any], provider: str, event_type: str, now: float,
    normalize: Optional[Callable[[str], str]] = None,
) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    for event in state.get("operationalEvents") or []:
        if not isinstance(event, dict):
            continue
        if event.get("provider") != provider or event.get("type") != event_type:
            continue
        try:
            if float(event.get("at", 0.0)) < now - 86400.0:
                continue
        except (TypeError, ValueError):
            continue
        detail = str(event.get("detail") or "other")
        key = normalize(detail) if normalize else detail
        counts[key] = counts.get(key, 0) + 1
    return counts


def _wall_counts(state: Dict[str, Any], provider: str) -> Tuple[int, int, str]:
    raw = state.get("wallCounters")
    if not isinstance(raw, dict):
        return 0, 0, "n/a"
    if isinstance(raw.get(provider), dict):
        provider_raw = raw[provider]
    elif any(key in raw for key in ("detected", "walls_detected", "resolved", "walls_resolved")):
        provider_raw = raw
    else:
        return 0, 0, "n/a"
    if not any(
        key in provider_raw
        for key in ("detected", "walls_detected", "resolved", "walls_resolved")
    ):
        return 0, 0, "n/a"
    detected = provider_raw.get("detected", provider_raw.get("walls_detected", 0))
    resolved = provider_raw.get("resolved", provider_raw.get("walls_resolved", 0))
    try:
        return int(detected), int(resolved), "inc3"
    except (TypeError, ValueError):
        return 0, 0, "n/a"


def _usable_slot_counts(
    snapshot: Optional[ProviderSnapshot], now: float, freshness_seconds: float
) -> Tuple[int, int]:
    if snapshot is None:
        return 0, 0
    usable = sum(
        1 for account in snapshot.accounts
        if account.error is None and account.windows and account.observed_at is not None
        and now - float(account.observed_at) <= freshness_seconds
    )
    return usable, len(snapshot.accounts)


def daily_proof_line(
    config: Dict[str, Any], state: Dict[str, Any], snapshots: Dict[str, ProviderSnapshot],
    metrics: Dict[str, Any], provider: str, now: float, day: str,
    hostname: Optional[str] = None,
) -> str:
    switches = _rolling_counts(state, provider, "switch", now, _switch_reason)
    rate_limits = _rolling_counts(state, provider, "http_429", now)
    opened = sum(_rolling_counts(state, provider, "alert_open", now).values())
    resolved = sum(_rolling_counts(state, provider, "alert_resolve", now).values())
    walls_detected, walls_resolved, walls_source = _wall_counts(state, provider)
    usable, total = _usable_slot_counts(
        snapshots.get(provider), now,
        observation_freshness_seconds(config, provider),
    )
    counters = _probe_counters(state)
    visibility = state.get("visibilityGuards")
    visibility_counters = visibility.get("counters") if isinstance(visibility, dict) else {}
    if not isinstance(visibility_counters, dict):
        visibility_counters = {}
    token_expiry = number(visibility.get("soonestTokenExpiry")) if isinstance(visibility, dict) else None
    token_date = utc_stamp(token_expiry)[:10] if token_expiry is not None else "none"
    runtime = state.get("daemonRuntime") or {}
    started = runtime.get("startedAt")
    uptime = max(0, int(now - float(started))) if isinstance(started, (int, float)) else 0
    role = host_role(config)
    safe_host = re.sub(r"[^A-Za-z0-9_.-]", "_", hostname or _host_name())[:32] or "unknown"
    switch_text = _compact_counts(switches, {
                "auth": "a", "hard_limit": "h", "ladder": "l",
                "harvest": "v", "threshold": "t", "retry": "r",
            })
    rate_text = _compact_counts(rate_limits, {
                "credits": "c", "direct": "d", "identity": "i", "plan": "p",
                "redeem": "r", "switch": "s", "telemetry": "t",
            })

    def render(host: str, sw: str, rate: str) -> str:
        fields = (
            "proof=1 day=%s host=%s role=%s p=%s sw24=%s h429=%s pd=%d ps=%d "
            "w=%d/%d/%s a=%d/%d s=%d/%d l=%d raw=%d panes=%d stuck=%d d=%d/%d"
            % (
                day, host, role, provider, sw, rate,
                int(counters.get("probes_direct", 0)),
                int(counters.get("probes_skipped_budget", 0)), walls_detected,
                walls_resolved, walls_source, opened, resolved, usable, total,
                int((state.get("operationalCounters") or {}).get("ladder_entries", 0)),
                int(metrics.get("raw_claude_processes", 0)),
                int(metrics.get("unregistered_claude_panes", 0)),
                int((state.get("operationalCounters") or {}).get("stuck_panes_now", 0)),
                uptime,
                int(runtime.get("restarts", 0)),
            )
        )
        if isinstance(visibility, dict):
            fields += " vg=%d/%d/%d te=%s" % (
                int(visibility_counters.get("pointer_off_rank", 0)),
                int(visibility_counters.get("usage_stale", 0)),
                int(visibility_counters.get("walled_no_target", 0)),
                token_date,
            )
        return fields

    fields = render(safe_host, switch_text, rate_text)
    # Deterministic least-important-first compaction: shorten host, then replace
    # switch and 429 breakdowns with exact totals. Core counters are never lost.
    if len(fields) > 240:
        fields = render(safe_host[:12], switch_text, rate_text)
    if len(fields) > 240:
        fields = render(safe_host[:12], "all:%d" % sum(switches.values()), rate_text)
    if len(fields) > 240:
        fields = render(
            safe_host[:12], "all:%d" % sum(switches.values()),
            "all:%d" % sum(rate_limits.values()),
        )
    if len(fields) > 240:
        raise ValueError("daily proof line exceeds 240 characters")
    return fields


def maybe_send_daily_proof(
    config: Dict[str, Any], state: Dict[str, Any], snapshots: Dict[str, ProviderSnapshot],
    metrics: Dict[str, Any], now: float, log: Log, hostname: Optional[str] = None,
    control_lock: Optional[ControlLock] = None,
) -> None:
    settings = config.get("dailyProof") if isinstance(config, dict) else None
    if not isinstance(settings, dict) or not settings.get("enabled", False):
        return
    try:
        # Mexico City is intentionally pinned to UTC-6: no DST and no host
        # tzdata dependency. The configured name is a documented label only.
        zone = timezone(timedelta(hours=-6), "America/Mexico_City")
        hour = max(0, min(23, int(settings.get("hour", 9))))
    except (KeyError, TypeError, ValueError):
        log.write("daily proof configuration is invalid", "ERROR")
        return
    local = datetime.fromtimestamp(now, zone)
    if local.hour < hour:
        return
    day = local.strftime("%Y-%m-%d")
    store = _daily_proof_store(state)
    for provider in ("claude", "codex"):
        delivered = _daily_proof_days(store, provider)
        high_water = _daily_proof_high_water(store, provider)
        if day in delivered or (high_water is not None and day < high_water):
            continue
        line = daily_proof_line(
            config, state, snapshots, metrics, provider, now, day, hostname
        )
        if notify(
            line, "daily-proof:%s:%s:%s" % (hostname or _host_name(), provider, day),
            state, now, log, rotation=True, whatsapp=True, budgeted=False,
        ):
            _record_daily_proof_delivery(store, provider, day)
            _persist_delivery_state(state, control_lock)
            log.write("DAILY PROOF SENT provider=%s day=%s" % (provider, day))


def deliver_policy_notification(
    decision: NotifyDecision, provider: str, state: Dict[str, Any], now: float,
    log: Log, message: str, notifications_enabled: bool,
    wall_incident_owned: bool = False,
) -> None:
    # A watcher-confirmed provider wall is communicated exclusively through its
    # stable OPEN/RESOLVE incident after execution. Sending this generic policy
    # notification too would duplicate the hard-limit alert.
    if wall_incident_owned and decision.reason == "hard limit reached":
        log.write("wall policy notification suppressed; incident owns delivery")
        return
    if decision.key.endswith("ladder-entry"):
        counters = state.setdefault("operationalCounters", {"ladder_entries": 0})
        counters["ladder_entries"] = int(counters.get("ladder_entries", 0)) + 1
        record_operational_event(state, "ladder_entry", now, provider, decision.reason)
        log.write("ladder entry counter provider=%s" % provider, "WARN")
        return
    if notifications_enabled:
        notify(
            message, "%s:%s" % (provider, decision.key), state, now, log,
            rotation=bool(decision.bypass_dedupe),
        )


def reconcile_plan_incidents(
    state: Dict[str, Any], now: float, log: Log, notifications_enabled: bool,
    control_lock: Optional[ControlLock] = None,
) -> None:
    """Deliver collector plan observations only after policy/execution."""

    observations = state.pop("planObservations", {})
    if not isinstance(observations, dict):
        return
    for observation in observations.values():
        if not isinstance(observation, dict):
            continue
        provider = str(observation.get("provider") or "provider")
        subject = str(observation.get("subject") or "unknown")
        if observation.get("action") == "resolve":
            resolve_incident(
                state, provider, subject, "plan-tier", now, log,
                notifications_enabled, control_lock=control_lock,
            )
        elif observation.get("action") == "open":
            open_incident(
                state, provider, subject, "plan-tier", "plan",
                str(observation.get("detail") or "plan tier downgraded"),
                str(observation.get("command") or "inspect plan"),
                observation.get("resetAt"), now, log, notifications_enabled,
                control_lock=control_lock,
            )




def reconcile_identity_collision_incidents(
    state: Dict[str, Any], now: float, log: Log, notifications_enabled: bool,
    control_lock: Optional[ControlLock] = None,
) -> None:
    """Emit collision incidents after policy has had a chance to exclude them."""

    observations = state.get("identityCollisions") or {}
    if not isinstance(observations, dict):
        return
    active_ids = set()
    for observation in observations.values():
        if not isinstance(observation, dict):
            continue
        provider = str(observation.get("provider") or "provider")
        subject = str(observation.get("subject") or "unknown")
        iid = incident_id(provider, subject, "identity-collision")
        active_ids.add(iid)
        prior = (state.get("incidents") or {}).get(iid)
        newly_open = not isinstance(prior, dict) or prior.get("status") != "open"
        open_incident(
            state, provider, subject, "identity-collision",
            "collision", str(observation.get("detail") or "identity collision"),
            str(observation.get("command") or "inspect credentials"), None, now, log,
            notifications_enabled, control_lock=control_lock,
        )
        if newly_open and not observation.get("active"):
            counters = state.setdefault("operationalCounters", {})
            counters["non_active_identity_collisions"] = int(
                counters.get("non_active_identity_collisions", 0)
            ) + 1
    for iid, entry in list((state.get("incidents") or {}).items()):
        if (not isinstance(entry, dict)
                or entry.get("kind") != "identity-collision"
                or entry.get("status") != "open" or iid in active_ids):
            continue
        resolve_incident(
            state, str(entry.get("provider") or "provider"),
            str(entry.get("subject") or "unknown"), "identity-collision",
            now, log, notifications_enabled, control_lock=control_lock,
        )


def _whatsapp_alert(message: str, now: float, log: Log) -> bool:
    """Deliver through the branch's configured Linux alert command."""

    del now
    command = os.environ.get("SUBSWITCH_ALERT_COMMAND", "").strip()
    if not command:
        return True
    try:
        code, _, stderr = run_command(shlex.split(command) + [message], timeout=30)
    except ValueError as error:
        log.write("notification command invalid: %s" % error, "WARN")
        return False
    if code != 0:
        log.write("notification command failed: %s" % stderr.strip(), "WARN")
        return False
    return True


def notify(
    message: str,
    key: str,
    state: Dict[str, Any],
    now: float,
    log: Log,
    rotation: bool = False,
    whatsapp: bool = False,
    budgeted: bool = True,
) -> bool:
    """Log an alert and optionally hand it to one configured Linux command.

    ``SUBSWITCH_ALERT_COMMAND`` is deliberately opt-in; journald/file logging
    is the portable default. ``whatsapp`` remains a compatibility argument but
    has no provider-specific side effect.
    """
    previous = float(state["notifications"].get(key, 0))
    if not rotation and now - previous < 1800:
        return False
    if budgeted and _ALERT_BUDGET["remaining"] <= 0:
        # Budget spent this tick. Reported as NOT delivered so the caller's clock
        # does not advance and the alert simply goes out next tick.
        log.write("alert budget spent this tick; deferring %s" % key, "WARN")
        return False
    if budgeted:
        _ALERT_BUDGET["remaining"] -= 1
    del whatsapp
    delivered = _whatsapp_alert(message, now, log)
    if delivered:
        state["notifications"][key] = now
    # Reported so a caller's own re-alert clock is only advanced by a message
    # that actually reached someone. Stamping unconditionally re-created, one
    # layer up, the frozen-clock bug the dedupe above was written to fix.
    return delivered


def atomic_pointer(target: str) -> None:
    config = ensure_config().get("codex") or {}
    homes = resolve_codex_homes(config)
    selected = str(Path(target).expanduser().resolve())
    if selected not in homes or selected != target:
        raise RuntimeError("Codex switch target is not a canonical configured home")
    info = os.stat(selected, follow_symlinks=False)
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise RuntimeError("Codex switch target must be an owned 0700 directory")
    credential = os.stat(Path(selected) / "auth.json", follow_symlinks=False)
    if (
        not stat.S_ISREG(credential.st_mode)
        or credential.st_uid != os.getuid()
        or stat.S_IMODE(credential.st_mode) != 0o600
    ):
        raise RuntimeError("Codex auth.json must be an owned 0600 regular file")
    atomic_write(CONFIG_ROOT / "codex-current", selected + "\n")


def acquire_control_lock(timeout_seconds: Optional[float] = None):
    """Take the machine-local lock; a local owner must be borrowed explicitly."""
    for key, entry in list(_CONTROL_LOCK_REGISTRY.items()):
        owner = entry[0]
        if (
            owner._pid == os.getpid()
            and owner._thread_id == threading.get_ident()
            and not owner._handle.closed
        ):
            if timeout_seconds is not None:
                return None
            raise RuntimeError("control.lock already owned; pass its live capability")
        if owner._handle.closed:
            _CONTROL_LOCK_REGISTRY.pop(key, None)
    CONTROL_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    handle = CONTROL_LOCK_PATH.open("a+", encoding="utf-8")
    try:
        if timeout_seconds is None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        else:
            deadline = time.monotonic() + max(0.0, float(timeout_seconds))
            while True:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        handle.close()
                        return None
                    time.sleep(min(0.01, max(0.0, deadline - time.monotonic())))
        capability = ControlLock(handle, _CONTROL_LOCK_TOKEN)
        _CONTROL_LOCK_REGISTRY[id(capability)] = (
            capability, capability._fd, capability._device, capability._inode,
        )
        return capability
    except BaseException:
        handle.close()
        raise


def release_control_lock(handle: Any) -> None:
    if not isinstance(handle, ControlLock):
        raise TypeError("release_control_lock requires a ControlLock capability")
    handle.release()


def _reload_tick_state(state: Dict[str, Any]) -> bool:
    """Reload one tick and durably consume its startup bootstrap capability."""

    handle = acquire_control_lock()
    try:
        if not STATE_PATH.exists():
            return False
        persisted = merge_state(load_json(STATE_PATH, {}))
        cleared_implausible = _clear_implausible_claude_wall_latches(
            persisted, time.time(), Log(LOG_PATH)
        )
        runtime = persisted.setdefault("daemonRuntime", {})
        bootstrap_probes = bool(runtime.get("probeBootstrapPending", False))
        if bootstrap_probes or cleared_implausible:
            runtime["probeBootstrapPending"] = False
            _write_control_state(persisted)
        state.clear()
        state.update(persisted)
        return bootstrap_probes
    finally:
        release_control_lock(handle)


def strict_codex_pointer() -> Optional[str]:
    """Read one canonical absolute pointer without the interactive shim fallback."""
    try:
        info = os.stat(CONFIG_ROOT / "codex-current", follow_symlinks=False)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600
        ):
            return None
        lines = (CONFIG_ROOT / "codex-current").read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    if len(lines) != 1 or not os.path.isabs(lines[0]):
        return None
    try:
        resolved = str(Path(lines[0]).resolve())
    except (OSError, RuntimeError, ValueError):
        return None
    return resolved if resolved == lines[0] else None


def _persisted_provider_snapshot(
    state: Dict[str, Any], provider: str, active: str,
) -> ProviderSnapshot:
    raw = (state.get("snapshots") or {}).get(provider) or {}
    accounts: List[AccountSnapshot] = []
    for entry in raw.get("accounts") or []:
        if not isinstance(entry, dict) or not isinstance(entry.get("account_id"), str):
            continue
        windows: List[Window] = []
        for item in entry.get("windows") or []:
            if not isinstance(item, dict):
                continue
            try:
                windows.append(
                    Window(
                        str(item["name"]),
                        float(item["used_percent"]),
                        item["kind"]
                        if isinstance(item["kind"], WindowKind)
                        else WindowKind(str(item["kind"])),
                        float(item["resets_at"])
                        if isinstance(item.get("resets_at"), (int, float)) else None,
                    )
                )
            except (KeyError, TypeError, ValueError):
                continue
        observed_at = entry.get("observed_at")
        succeeded_at = entry.get("probe_succeeded_at")
        started_at = entry.get("probe_started_at")
        accounts.append(
            AccountSnapshot(
                account_id=entry["account_id"],
                windows=tuple(windows),
                observed_at=float(observed_at)
                if isinstance(observed_at, (int, float)) else None,
                error=str(entry["error"]) if entry.get("error") else None,
                probe_error=str(entry["probe_error"])
                if entry.get("probe_error") else None,
                probe_succeeded_at=float(succeeded_at)
                if isinstance(succeeded_at, (int, float)) else None,
                probe_started_at=float(started_at)
                if isinstance(started_at, (int, float)) else None,
                probe_generation=int(entry["probe_generation"])
                if isinstance(entry.get("probe_generation"), int)
                and not isinstance(entry.get("probe_generation"), bool) else 0,
                probe_allowed=entry.get("probe_allowed")
                if isinstance(entry.get("probe_allowed"), bool) else None,
                valid_observation=bool(entry.get("valid_observation", True)),
                limit_observed=bool(entry.get("limit_observed", False)),
                limit_resets_at=float(entry["limit_resets_at"])
                if isinstance(entry.get("limit_resets_at"), (int, float)) else None,
                limit_observed_at=float(entry["limit_observed_at"])
                if isinstance(entry.get("limit_observed_at"), (int, float)) else None,
                limit_kind=str(entry["limit_kind"])
                if entry.get("limit_kind") else None,
                credential_usable=bool(entry.get("credential_usable", False)),
                limit_last_resort_confirmed=bool(
                    entry.get("limit_last_resort_confirmed", False)
                ),
                reset_evidence_complete=bool(
                    entry.get("reset_evidence_complete", True)
                ),
            )
        )
    return ProviderSnapshot(provider, active, tuple(accounts))


def _persisted_codex_snapshot(state: Dict[str, Any], active: str) -> ProviderSnapshot:
    return _persisted_provider_snapshot(state, "codex", active)


def _codex_control_exclusions(
    config: Dict[str, Any], state: Dict[str, Any], homes: Sequence[str], now: float
) -> Dict[str, str]:
    """Reuse the daemon's duplicate-account safety evaluation."""
    if not homes:
        return {}
    scratch = merge_state(json.loads(json.dumps(state)))
    return guard_codex_identities(
        config, scratch, now, Log(LOG_PATH), notifications_enabled=False
    )


def _codex_home_ineligibility(
    home: Optional[str], config: Dict[str, Any], state: Dict[str, Any],
    exclusions: Dict[str, str], now: float,
    runtime_config: Optional[Dict[str, Any]] = None,
    account: Optional[AccountSnapshot] = None,
    strict_control: bool = False,
) -> Optional[str]:
    """One fail-closed Codex-home predicate for policy and control callers."""

    homes = resolve_codex_homes(config)
    if home is None or home not in homes:
        return "not-configured"
    if home in exclusions:
        return str(exclusions[home])
    mode_issue = _switch_target_mode_issue("codex", home)
    if mode_issue:
        return mode_issue
    if _codex_app_home(config) == home:
        return "desktop-app-home"
    _tokens, local_auth_failure = _credential_file_tokens(
        Path(home) / "auth.json", "codex"
    )
    if local_auth_failure:
        return local_auth_failure
    if strict_control and (
        codex_home_identity(home) is None or not _codex_token_usable(home)
    ):
        return "credentials-empty"
    if not strict_control:
        # Policy still probes auth-dead/exhausted slots so fresh provider
        # evidence can clear their durable latches; evaluate() applies those
        # same latches when deciding whether the home is admissible.
        return None
    providers = state.get("providers") if isinstance(state, dict) else None
    provider_state = policy_state(
        (providers.get("codex") or {}) if isinstance(providers, dict) else {}
    )
    if home in provider_state.auth_dead_accounts.get("codex", {}):
        return "auth-dead"
    config_value = policy_config(config, runtime_config, "codex")
    config_value = dataclasses.replace(config_value, require_five_hour=False)
    latch = provider_state.exhausted.get(home)
    if isinstance(latch, dict) and not codex_exhaustion_latch_clear_proven(
        latch, account, config_value, now
    ):
        return "exhausted"
    verdict = (state.get("planVerdicts") or {}).get("codex|%s" % home) or {}
    if verdict.get("verdict") == PLAN_DOWNGRADED:
        return str(verdict.get("verdict"))
    if account is None:
        return None
    local_exclusion = explicit_exclusion_reason(account)
    if local_exclusion:
        return local_exclusion
    evaluation = evaluate_account(account, config_value, now)
    if account.limit_observed or account.probe_allowed is False \
            or evaluation.fully_blocked:
        return "exhausted"
    return None


def _codex_app_home(config: Any) -> Optional[str]:
    """Resolve the optional Codex desktop-app-owned home."""

    raw = config.get("appHome") if isinstance(config, dict) else None
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return str(Path(raw.strip()).expanduser().resolve())
    except (OSError, RuntimeError, ValueError):
        return None


def _codex_token_usable(home: str) -> bool:
    """Accept a refreshable Codex login without weakening empty-auth truth."""

    tokens, local_auth_failure = _credential_file_tokens(
        Path(home) / "auth.json", "codex"
    )
    return bool(
        local_auth_failure is None
        and isinstance(tokens, dict)
        and codex_home_identity(home) is not None
        and (tokens.get("access_token") or tokens.get("refresh_token"))
    )


def _codex_control_target(
    current: Optional[str], config: Dict[str, Any], state: Dict[str, Any],
    homes: Sequence[str], exclusions: Dict[str, str], now: float,
    runtime_config: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    """Choose a control target through the same admissibility predicate."""

    snapshot = _persisted_codex_snapshot(state, current or "")
    by_id = {account.account_id: account for account in snapshot.accounts}
    config_value = policy_config(config, runtime_config, "codex")
    evaluations = {
        account.account_id: evaluate_account(account, config_value, now)
        for account in snapshot.accounts
    }
    admissible: List[Tuple[int, str]] = []
    for home in homes:
        if home == current:
            continue
        account = by_id.get(home)
        if _codex_home_ineligibility(
            home, config, state, exclusions, now, runtime_config, account,
            strict_control=True,
        ) is not None:
            continue
        evaluation = evaluations.get(home)
        fresh = bool(
            account is not None
            and evaluation is not None
            and evaluation.healthy
            and has_fresh_usage_evidence(account, config_value, now)
        )
        wall_free = bool(account is None or not account.limit_observed)
        if fresh or wall_free:
            admissible.append((0 if fresh else 1, home))
    return min(admissible, default=(2, ""))[1] or None


def _valid_codex_control_home(
    home: Optional[str],
    config: Dict[str, Any],
    state: Dict[str, Any],
    exclusions: Dict[str, str],
    runtime_config: Optional[Dict[str, Any]] = None,
) -> bool:
    snapshot = _persisted_codex_snapshot(state, home)
    account = next(
        (item for item in snapshot.accounts if item.account_id == home), None
    )
    return _codex_home_ineligibility(
        home, config, state, exclusions, time.time(), runtime_config, account,
        strict_control=True,
    ) is None


def _codex_control_home_is_positively_unusable(
    home: str, state: Dict[str, Any], snapshot: ProviderSnapshot,
    config: Dict[str, Any], now: float,
) -> bool:
    """Return only affirmative evidence that the current Codex home cannot run.

    The control command runs between daemon ticks, where an absent or stale
    usage observation is normal after a restart. UNKNOWN must preserve the
    current pointer; only durable/provider-positive evidence may refuse it.
    """

    provider_state = policy_state(state["providers"].get("codex", {}))
    auth_dead = provider_state.auth_dead_accounts.get("codex", {})
    if isinstance(auth_dead, dict) and auth_dead.get(home):
        return True
    plan = (state.get("planVerdicts") or {}).get("codex|%s" % home)
    if isinstance(plan, dict) and plan.get("verdict") == PLAN_DOWNGRADED:
        return True
    account = next(
        (item for item in snapshot.accounts if item.account_id == home), None
    )
    latch = provider_state.exhausted.get(home)
    if isinstance(latch, dict) and not codex_exhaustion_latch_clear_proven(
        latch,
        account,
        dataclasses.replace(
            policy_config(config.get("codex") or {}, config, "codex"),
            require_five_hour=False,
        ),
        now,
    ):
        return True
    if account is None:
        return False
    if account.limit_observed or (
        snapshot.hard_limit_observed and snapshot.active_account_id == home
    ):
        return True
    return any(
        window.used_percent >= 100.0 and not window.name.startswith("scoped:")
        for window in account.windows
    )


def _write_control_state(state: Dict[str, Any]) -> None:
    atomic_write(STATE_PATH, json.dumps(state, indent=2, sort_keys=True) + "\n")


def _control_result(status: str, reason: str, code: int) -> int:
    print(json.dumps({"status": status, "reason": reason}, separators=(",", ":")))
    return code


def strict_claude_pointer(config: Dict[str, Any]) -> Optional[str]:
    """Read one canonical configured Claude pointer without a fallback."""

    path = CONFIG_ROOT / "claude-current"
    try:
        info = os.stat(path, follow_symlinks=False)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600
        ):
            return None
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    if len(lines) != 1 or not os.path.isabs(lines[0]):
        return None
    try:
        resolved = str(Path(lines[0]).resolve())
    except (OSError, RuntimeError, ValueError):
        return None
    return resolved if resolved == lines[0] and resolved in resolve_claude_homes(config) else None


def _claude_home_token_usable(home: str) -> bool:
    if _switch_target_mode_issue("claude", home) is not None:
        return False
    _tokens, failure = _credential_file_tokens(
        Path(home) / ".credentials.json", "claude"
    )
    return failure is None


def _claude_plan_invalid(state: Dict[str, Any], slot: str) -> bool:
    prefix = "claude|%s" % slot
    return any(
        isinstance(value, dict) and value.get("verdict") == PLAN_DOWNGRADED
        for key, value in (state.get("planVerdicts") or {}).items()
        if key == prefix or key.startswith(prefix + "|")
    )


def control_claude_home() -> int:
    """Return an admissible configured Claude home under the control lock."""

    handle = acquire_control_lock()
    try:
        config = load_json(CONFIG_PATH, None)
        if not isinstance(config, dict) or not isinstance(config.get("claude"), dict):
            return 2
        claude_config = config["claude"]
        homes = resolve_claude_homes(claude_config)
        state = merge_state(load_json(STATE_PATH, {}))
        active_home = strict_claude_pointer(claude_config)
        active_slot = (
            str(homes.index(active_home) + 1) if active_home in homes else ""
        )
        snapshot = _persisted_provider_snapshot(state, "claude", active_slot)
        by_id = {account.account_id: account for account in snapshot.accounts}
        provider_state = policy_state(state["providers"].get("claude", {}))
        config_value = policy_config(claude_config, config, "claude")
        now = time.time()

        def invalid(slot: str, home: str) -> bool:
            account = by_id.get(slot)
            evaluation = evaluate_account(account, config_value, now) if account else None
            return bool(
                not _claude_home_token_usable(home)
                or slot in provider_state.auth_dead_accounts.get("claude", {})
                or slot in provider_state.exhausted
                or _claude_plan_invalid(state, slot)
                or (account is not None and (
                    explicit_exclusion_reason(account) is not None
                    or account.limit_observed
                    or account.probe_allowed is False
                    or bool(evaluation and evaluation.fully_blocked)
                ))
            )

        if active_home and active_slot and not invalid(active_slot, active_home):
            print(active_home)
            return 0

        candidates: List[Tuple[int, str]] = []
        for index, home in enumerate(homes, 1):
            slot = str(index)
            if home == active_home or invalid(slot, home):
                continue
            account = by_id.get(slot)
            evaluation = evaluate_account(account, config_value, now) if account else None
            fresh = bool(
                account and evaluation and evaluation.healthy
                and valid_account_observation(account, config_value, now)
            )
            if fresh or account is None or not account.limit_observed:
                candidates.append((0 if fresh else 1, home))
        target = min(candidates, default=(2, ""))[1] or None
        if target is None:
            open_incident(
                state, "claude", "fleet", "availability", "no-admissible-home",
                "active home is invalid and no admissible peer exists",
                "restore or re-login a Claude home", None, now, Log(LOG_PATH),
                bool(config.get("notify", False)), control_lock=handle,
            )
            _write_control_state(state)
            return _control_result("refused", "no-admissible-home", 1)
        resolve_incident(
            state, "claude", "fleet", "availability", now, Log(LOG_PATH),
            bool(config.get("notify", False)), control_lock=handle,
        )
        _write_control_state(state)
        print(target)
        return 0
    finally:
        release_control_lock(handle)


def control_wall_hit(
    provider: str, home: str, banner_text: str, source: str = "external",
) -> int:
    """Persist a non-pane Claude wall through the same durable wall contract.

    The command only persists: latch, exhaustion, tombstone, gauge, and
    counters. Incident evaluation and delivery stay with the next tick.
    """

    if provider != "claude" or not home:
        return 2
    handle = acquire_control_lock(timeout_seconds=CONTROL_LOCK_WAIT_SECONDS)
    if handle is None:
        print('{"status":"busy"}')
        return 75
    try:
        config = load_json(CONFIG_PATH, None)
        if not isinstance(config, dict) or not isinstance(config.get("claude"), dict):
            return 2
        claude_config = config["claude"]
        try:
            canonical_home = str(Path(home).expanduser().resolve())
        except (OSError, RuntimeError, ValueError):
            return 2
        homes = resolve_claude_homes(claude_config)
        if canonical_home not in homes:
            return 2
        signatures = _configured_signatures(
            config, "claudeWallSignatures", DEFAULT_CLAUDE_WALL_SIGNATURES
        )
        match = _claude_wall_banner_match(banner_text, signatures)
        if match is None:
            return 2
        wall_status, wall_kind = match
        fingerprint = hashlib.sha256(
            ("control-wall:" + canonical_banner_text(wall_status)).encode("utf-8")
        ).hexdigest()
        now = time.time()
        reset_at = _parse_claude_reset_text(wall_status, now)
        state = merge_state(load_json(STATE_PATH, {}))
        provider_state = state.setdefault("providers", {}).setdefault("claude", {})
        walled = provider_state.setdefault("walled", {})
        prior = walled.get(canonical_home)
        same_wall = bool(
            isinstance(prior, dict)
            and canonical_banner_text(prior.get("wallStatus"))
            == canonical_banner_text(wall_status)
        )
        if same_wall:
            prior_reset = number(prior.get("resetAt"))
            if prior_reset is not None and now >= prior_reset:
                # The keepalive invocation that reported this stale line is
                # already the post-reset refresh attempt; consume its semantic
                # identity without recursively launching another keepalive.
                _silently_clear_claude_wall(
                    state, canonical_home, prior, now, reset_expired=True,
                    request_refresh=False,
                )
                update_claude_wall_gauge(
                    state, policy_state(provider_state), now,
                )
                state["updatedAt"] = now
                _write_control_state(state)
            print(json.dumps({
                "home": canonical_home,
                "recorded": False,
                "resetAt": prior_reset,
                "source": source,
            }, separators=(",", ":"), sort_keys=True))
            return 0
        # Plausibility decides before the tombstone lookup. This path's
        # fingerprint is the banner itself, so a stale rejection recorded as a
        # consumed identity would bar that text from ever latching again --
        # and for a pane-less home the keepalive is the only observer. The
        # sighting is recorded in its own map, which the tombstone guard never
        # reads: it counts the rejection once and leaves the identity free to
        # latch the day the banner is current. The result stays nonzero every
        # time, so a keepalive repeating a stale line never reports green.
        if (
            reset_at is not None
            and not _claude_reset_is_plausible(wall_kind, now, reset_at)
        ):
            # A rolled clock beyond the product window is a stale transcript
            # line, not a new wall. It must never latch tomorrow.
            if _record_claude_wall_stale_sighting(
                state, canonical_home, wall_status, now,
            ):
                _increment_operational_counter(
                    state, "claude_wall_stale_banners"
                )
            state["updatedAt"] = now
            _write_control_state(state)
            print(json.dumps({
                "home": canonical_home,
                "recorded": False,
                "reason": "stale-banner",
                "resetAt": reset_at,
                "source": source,
            }, separators=(",", ":"), sort_keys=True))
            return 2
        if _claude_wall_hit_is_tombstoned(
            state, canonical_home, wall_status, fingerprint, now,
        ):
            print(json.dumps({
                "home": canonical_home,
                "recorded": False,
                "resetAt": number(prior.get("resetAt"))
                if isinstance(prior, dict) else reset_at,
                "source": source,
            }, separators=(",", ":"), sort_keys=True))
            return 0

        slot = str(homes.index(canonical_home) + 1)
        latch = {
            "accountId": slot,
            "observedAt": now,
            "resetAt": reset_at,
            "reason": "provider-wall",
            "fingerprint": fingerprint,
            "wallKind": wall_kind,
            "wallStatus": wall_status,
            "resetSource": "banner" if reset_at is not None else "unknown",
            "source": source,
        }
        walled[canonical_home] = latch
        exhausted = provider_state.setdefault("exhausted", {})
        exhausted_latch = {
            "observedAt": now,
            "reason": "provider-wall",
            "lastResortConfirmed": False,
        }
        if reset_at is not None:
            exhausted_latch["resetAt"] = reset_at
        exhausted[slot] = exhausted_latch
        _drop_claude_auth_dead_latch(provider_state, slot)
        state.setdefault("claudeInvisible", {}).pop(slot, None)
        _increment_claude_wall_hit_counters(state, wall_kind)
        _record_claude_wall_hit_tombstone(
            state, canonical_home, latch, now, "parsed-banner",
        )
        update_claude_wall_gauge(state, policy_state(provider_state), now)
        state["updatedAt"] = now
        _write_control_state(state)
        print(json.dumps({
            "home": canonical_home,
            "recorded": True,
            "resetAt": reset_at,
            "source": source,
        }, separators=(",", ":"), sort_keys=True))
        return 0
    finally:
        release_control_lock(handle)


def control_wall_clear(provider: str, home: str, reason: str) -> int:
    """Clear one configured Claude wall with durable operator attribution."""

    normalized_reason = " ".join(str(reason or "").split())
    if provider != "claude" or not home or not normalized_reason:
        return 2
    handle = acquire_control_lock(timeout_seconds=CONTROL_LOCK_WAIT_SECONDS)
    if handle is None:
        print('{"status":"busy"}')
        return 75
    try:
        config = load_json(CONFIG_PATH, None)
        if not isinstance(config, dict) or not isinstance(config.get("claude"), dict):
            return 2
        try:
            canonical_home = str(Path(home).expanduser().resolve())
        except (OSError, RuntimeError, ValueError):
            return 2
        if canonical_home not in resolve_claude_homes(config["claude"]):
            return 2
        now = time.time()
        state = merge_state(load_json(STATE_PATH, {}))
        provider_state = state.setdefault("providers", {}).setdefault("claude", {})
        latch = provider_state.setdefault("walled", {}).get(canonical_home)
        cleared = isinstance(latch, dict)
        if cleared:
            _silently_clear_claude_wall(
                state, canonical_home, latch, now, request_refresh=False,
                operator_reason=normalized_reason,
            )
            _increment_operational_counter(
                state, "claude_wall_operator_clears"
            )
            update_claude_wall_gauge(state, policy_state(provider_state), now)
            state["updatedAt"] = now
            _write_control_state(state)
        print(json.dumps({
            "cleared": cleared,
            "home": canonical_home,
            "reason": normalized_reason,
        }, separators=(",", ":"), sort_keys=True))
        return 0
    finally:
        release_control_lock(handle)


def control_stuck(json_output: bool = False) -> int:
    """Print the last tick's current stuck-pane view under the control lock."""

    handle = acquire_control_lock(timeout_seconds=CONTROL_LOCK_WAIT_SECONDS)
    if handle is None:
        print('{"status":"busy"}')
        return 75
    try:
        state = merge_state(load_json(STATE_PATH, {}))
        now = time.time()
        stuck = []
        providers: Dict[str, str] = {}
        for record in (state.get("stuckPanes") or {}).values():
            if not isinstance(record, dict) or not record.get("stuck"):
                continue
            since = record.get("stuckSince")
            pane = str(record.get("pane") or "")
            providers[pane] = str(record.get("provider") or "unknown")
            stuck.append({
                "session": str(record.get("session") or pane or "unknown"),
                "pane": pane,
                "cause": str(record.get("cause") or "unknown"),
                "since": since if isinstance(since, (int, float)) else 0,
                "ageMinutes": max(
                    0, int((now - float(since)) // 60)
                ) if isinstance(since, (int, float)) else 0,
                "tried": str(record.get("tried") or "resume pending"),
            })
        stuck.sort(key=lambda item: (
            str(item.get("session") or ""), str(item.get("pane") or ""),
        ))
        if json_output:
            print(json.dumps(
                {"count": len(stuck), "stuck": stuck},
                separators=(",", ":"),
            ))
        else:
            for item in stuck:
                print("%s\t%s\t%s\t%s" % (
                    providers.get(str(item.get("pane") or ""), "unknown"),
                    item.get("session") or item.get("pane") or "unknown",
                    item.get("cause") or "unknown",
                    item.get("since") or 0,
                ))
        return 0
    finally:
        release_control_lock(handle)


def _probe_cached_usage_json(entry: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    windows = _ledger_windows(entry)
    observed_at = number(entry.get("observed_at"))
    if not windows or observed_at is None:
        return None
    return {
        "observedAt": observed_at,
        "probeAllowed": (
            entry.get("probe_allowed")
            if isinstance(entry.get("probe_allowed"), bool) else None
        ),
        "windows": [
            {
                "kind": window.kind.value,
                "name": window.name,
                "resetsAt": window.resets_at,
                "usedPercent": window.used_percent,
            }
            for window in windows
        ],
    }


def _print_probe_admission(
    provider: str, slot: str, kind: str, decision: ProbeBudgetDecision,
    entry: Dict[str, Any], explain: bool = False,
) -> int:
    print(json.dumps({
        "admitted": decision.allowed,
        "cachedUsage": _probe_cached_usage_json(entry),
        "explain": explain,
        "kind": kind,
        "provider": provider,
        "reason": decision.reason,
        "slot": slot,
    }, separators=(",", ":"), sort_keys=True))
    return 0 if decision.allowed else 75


def control_probe_admit(
    provider: str, slot: str, kind: str, clock: Optional[Clock] = None,
    episode: Optional[str] = None, explain: bool = False,
    identity: Optional[str] = None,
) -> int:
    """Reserve one provider-call kind through the daemon's durable ledger."""

    # Bounded, never blocking: a child launched inside the locked tick would
    # otherwise wait forever on the lock its own parent holds. Busy is an
    # ordinary denial, so the caller degrades to its cached observation.
    handle = acquire_control_lock(timeout_seconds=CONTROL_LOCK_WAIT_SECONDS)
    if handle is None:
        return _print_probe_admission(
            provider, slot, kind, ProbeBudgetDecision(False, "busy"), {},
            explain,
        )
    try:
        config = load_json(CONFIG_PATH, {})
        config = config if isinstance(config, dict) else {}
        if provider == "codex" and not _codex_home_is_configured(
            config.get("codex"), slot,
        ):
            return _print_probe_admission(
                provider, slot, kind,
                ProbeBudgetDecision(False, "unknown-home"), {}, explain,
            )
        state = merge_state(load_json(STATE_PATH, {}))
        decision, entry = _provider_gate(
            state,
            _provider_key(provider, slot),
            kind,
            config,
            None,
            clock or SYSTEM_CLOCK,
            identity=identity,
            episode_id=episode or os.environ.get("SUBSWITCH_PROBE_EPISODE") or None,
            phase_ready=True,
            reserve=not explain,
            count_denial=not explain,
            control_lock=handle,
        )
    finally:
        release_control_lock(handle)
    return _print_probe_admission(provider, slot, kind, decision, entry, explain)


def control_probe_record(
    provider: str, slot: str, kind: str, status: str,
    resets_at: Optional[str] = None, clock: Optional[Clock] = None,
    episode: Optional[str] = None, identity: Optional[str] = None,
    usage_json: Optional[str] = None, identity_json: Optional[str] = None,
) -> int:
    """Record a reserved subprocess outcome through the daemon's ledger path."""

    config = load_json(CONFIG_PATH, {})
    config = config if isinstance(config, dict) else {}
    if provider == "codex" and not _codex_home_is_configured(
        config.get("codex"), slot,
    ):
        print(json.dumps({
            "kind": kind,
            "provider": provider,
            "reason": "unknown-home",
            "recorded": False,
            "slot": slot,
            "status": status,
        }, separators=(",", ":"), sort_keys=True))
        return 75
    scheduler_clock = clock or SYSTEM_CLOCK
    # Bounded, never blocking: see `control_probe_admit`. An outcome that
    # cannot reach the ledger right now is reported busy, not waited on.
    handle = acquire_control_lock(timeout_seconds=CONTROL_LOCK_WAIT_SECONDS)
    if handle is None:
        print('{"status":"busy"}')
        return 75
    try:
        state = merge_state(load_json(STATE_PATH, {}))
        entry = _physical_ledger_entry(
            _probe_ledger(state, provider), _provider_key(provider, slot)
        )
        expected_episode = episode or os.environ.get("SUBSWITCH_PROBE_EPISODE") or ""
        if (
            entry.get("reason") not in ("reserved", "forced")
            or entry.get("last_call_kind") != kind
            or str(entry.get("episode_id") or "") != expected_episode
        ):
            raise RuntimeError("probe outcome has no matching active reservation")
        reason = {"ok": "success", "429": "http-429", "error": "error"}[status]
        outcome_kind = "direct" if kind == "usage" else kind
        _record_provider_call_outcome(
            state, _provider_key(provider, slot), outcome_kind, config, reason,
            scheduler_clock, control_lock=handle, resets_at=resets_at,
        )
        if status == "ok" and kind == "usage" and usage_json is not None:
            try:
                normalized_usage = json.loads(usage_json)
            except (TypeError, ValueError) as error:
                raise RuntimeError("probe usage observation is invalid JSON") from error
            windows = _claude_normalized_usage_windows(normalized_usage)
            if windows:
                record_direct_probe(
                    state,
                    _provider_key(provider, slot),
                    scheduler_clock.now_wall(),
                    config,
                    "success",
                    windows,
                    identity=identity,
                    clock=scheduler_clock,
                    control_lock=handle,
                )
        if status == "ok" and provider == "claude" and kind == "identity" \
                and identity_json is not None:
            try:
                evidence = json.loads(identity_json)
            except (TypeError, ValueError) as error:
                raise RuntimeError("probe identity evidence is invalid JSON") from error
            _record_claude_lane_profile_evidence(
                state, config, slot, evidence, scheduler_clock.now_wall(),
            )
            _write_control_state(state)
    finally:
        release_control_lock(handle)
    print(json.dumps({
        "kind": kind,
        "provider": provider,
        "recorded": True,
        "slot": slot,
        "status": status,
    }, separators=(",", ":"), sort_keys=True))
    return 0


def control_resume(target: str) -> int:
    """Run one real daemon tick scoped to exactly one session or pane."""

    requested = str(target or "").strip()
    if not requested:
        print("subswitchctl resume: session or pane is required", file=sys.stderr)
        return 2
    state = merge_state(load_json(STATE_PATH, {}))
    log = Log(LOG_PATH)
    config = ensure_config(state=state, log=log)
    config["_resumeSubject"] = requested
    summary = tick(
        config, state, False, log,
        inventory_source=_system_claude_inventory_source,
        notifications_enabled=False,
    )
    match_count = int(summary.get("resumeSubjectMatchCount") or 0)
    if match_count != 1:
        reason = "not found" if match_count == 0 else "ambiguous"
        print(
            "subswitchctl resume: %s session-or-pane %s" % (reason, requested),
            file=sys.stderr,
        )
        return 1
    acted = list(summary.get("resumeMoved") or []) + list(
        summary.get("nudgeActed") or []
    )
    if not acted:
        watcher = config.get("watcher") \
            if isinstance(config.get("watcher"), dict) else {}
        print(
            "subswitchctl resume: no action for %s (mode=%s)"
            % (requested, str(watcher.get("resumeMode") or "shadow")),
            file=sys.stderr,
        )
        return 1
    print(json.dumps({
        "target": requested,
        "mode": _resume_mode(config),
        "moved": acted,
    }))
    return 0


def control_codex_homes(json_output: bool) -> int:
    handle = acquire_control_lock()
    try:
        config = load_json(CONFIG_PATH, None)
        if not isinstance(config, dict) or not isinstance(config.get("codex"), dict):
            return 2
        state = merge_state(load_json(STATE_PATH, {}))
        codex_config = config["codex"]
        homes = resolve_codex_homes(codex_config)
        active = strict_codex_pointer() or ""
        snapshot = _persisted_codex_snapshot(state, active)
        config_value = policy_config(codex_config, config, "codex")
        provider_state = policy_state(state["providers"].get("codex", {}))
        now = time.time()
        result = evaluate(snapshot, provider_state, config_value, now)
        evaluations = {
            account.account_id: account for account in result.accounts
        }
        rows = []
        for home in homes:
            evaluation = evaluations.get(home)
            rows.append(
                {
                    "home": home,
                    "active": home == active,
                    "freshHealthy": bool(
                        evaluation is not None
                        and codex_home_is_fresh_healthy(
                            snapshot,
                            evaluation,
                            result.next_state,
                            config_value,
                            now,
                        )
                    ),
                }
            )
        if json_output:
            print(json.dumps(rows, separators=(",", ":"), sort_keys=True))
        else:
            for row in rows:
                print(
                    "%s\t%s" % (
                        row["home"],
                        "fresh-healthy" if row["freshHealthy"] else "refused",
                    )
                )
        return 0
    finally:
        release_control_lock(handle)


def _codex_home_check_payload(
    requested_home: str,
    config: Dict[str, Any],
    state: Dict[str, Any],
    now: float,
) -> Dict[str, Any]:
    """Classify one inherited Codex home using the locked control view."""

    try:
        canonical = str(Path(requested_home).resolve())
    except (OSError, RuntimeError, ValueError):
        canonical = ""
    codex_config = config.get("codex") or {}
    homes = resolve_codex_homes(codex_config)
    if (
        not os.path.isabs(requested_home)
        or canonical != requested_home
        or canonical not in homes
    ):
        return {"admissible": False, "reason": "unknown-home", "resetAt": None}

    if _switch_target_mode_issue("codex", canonical):
        return {"admissible": False, "reason": "mode", "resetAt": None}

    exclusions = _codex_control_exclusions(codex_config, state, homes, now)
    snapshot = _persisted_codex_snapshot(state, canonical)
    account = next(
        (item for item in snapshot.accounts if item.account_id == canonical), None
    )
    provider_state = policy_state((state.get("providers") or {}).get("codex", {}))
    exhausted = provider_state.exhausted.get(canonical)
    if isinstance(exhausted, dict) and not codex_exhaustion_latch_clear_proven(
        exhausted,
        account,
        policy_config(codex_config, config, "codex"),
        now,
    ):
        assert isinstance(exhausted, dict)
        reset_at = exhausted.get("resetAt")
        if not isinstance(reset_at, (int, float)) or isinstance(reset_at, bool):
            reset_at = _account_reset(snapshot, canonical)
        return {
            "admissible": False,
            "reason": "exhausted",
            "resetAt": reset_at,
        }

    if account is not None:
        evaluation = evaluate_account(
            account, policy_config(codex_config, config, "codex"), now
        )
        if (
            account.limit_observed
            or account.probe_allowed is False
            or evaluation.fully_blocked
            or (
                snapshot.hard_limit_observed
                and snapshot.active_account_id == canonical
            )
        ):
            return {
                "admissible": False,
                "reason": "walled",
                "resetAt": _account_reset(snapshot, canonical),
            }

    ineligibility = _codex_home_ineligibility(
        canonical, codex_config, state, exclusions, now, config, account,
        strict_control=True,
    )
    if ineligibility is not None:
        return {"admissible": False, "reason": "excluded", "resetAt": None}
    return {"admissible": True, "reason": "ok", "resetAt": None}


def control_codex_home_check(requested_home: str) -> int:
    handle = acquire_control_lock(timeout_seconds=CONTROL_LOCK_WAIT_SECONDS)
    if handle is None:
        print('{"status":"busy"}')
        return 75
    try:
        config = load_json(CONFIG_PATH, None)
        if not isinstance(config, dict) or not isinstance(config.get("codex"), dict):
            return 2
        state = merge_state(load_json(STATE_PATH, {}))
        print(json.dumps(
            _codex_home_check_payload(requested_home, config, state, time.time()),
            separators=(",", ":"),
            sort_keys=True,
        ))
        return 0
    finally:
        release_control_lock(handle)


def control_codex_home(record_stale_redirect: bool = False) -> int:
    handle = acquire_control_lock(
        timeout_seconds=CONTROL_LOCK_WAIT_SECONDS
        if record_stale_redirect else None
    )
    if handle is None:
        print('{"status":"busy"}')
        return 75
    try:
        config = load_json(CONFIG_PATH, None)
        if not isinstance(config, dict) or not isinstance(config.get("codex"), dict):
            return 2
        state = merge_state(load_json(STATE_PATH, {}))
        codex_config = config["codex"]
        homes = resolve_codex_homes(codex_config)
        now = time.time()
        exclusions = _codex_control_exclusions(codex_config, state, homes, now)
        home = strict_codex_pointer()
        if home is None:
            return _control_result("refused", "invalid-active-home", 1)
        if not _valid_codex_control_home(
            home, codex_config, state, exclusions, runtime_config=config
        ):
            # Home/credential permission hygiene is recoverable by selecting a
            # peer through the shared admissibility predicate. Other invalid
            # active-pointer states retain the control command's stable refusal
            # contract and never rewrite the pointer implicitly.
            if _switch_target_mode_issue("codex", home) is None:
                return _control_result("refused", "invalid-active-home", 1)
            target = _codex_control_target(
                home, codex_config, state, homes, exclusions, now,
                runtime_config=config,
            )
            if target is None:
                open_incident(
                    state, "codex", "fleet", "availability",
                    "no-admissible-home",
                    "active home is invalid and no admissible peer exists",
                    "restore or re-login a Codex home", None, now,
                    Log(LOG_PATH), bool(config.get("notify", False)),
                    control_lock=handle,
                )
                _write_control_state(state)
                return _control_result("refused", "no-admissible-home", 1)
            atomic_pointer(target)
            resolve_incident(
                state, "codex", "fleet", "availability", now, Log(LOG_PATH),
                bool(config.get("notify", False)), control_lock=handle,
            )
            if record_stale_redirect:
                _increment_operational_counter(
                    state, "shim_stale_home_redirected"
                )
            _write_control_state(state)
            print(target)
            return 0
        snapshot = _persisted_codex_snapshot(state, home or "")
        if _codex_control_home_is_positively_unusable(
            home, state, snapshot, config, now
        ):
            return _control_result("refused", "no-fresh-healthy-home", 1)
        if record_stale_redirect:
            _increment_operational_counter(state, "shim_stale_home_redirected")
            _write_control_state(state)
        print(home)
        return 0
    finally:
        release_control_lock(handle)


def control_codex_rotate(exhausted_home: str) -> int:
    if not os.path.isabs(exhausted_home):
        return 2
    try:
        reported = str(Path(exhausted_home).resolve())
    except (OSError, RuntimeError, ValueError):
        return 2
    if reported != exhausted_home:
        return 2

    handle = acquire_control_lock()
    try:
        config = load_json(CONFIG_PATH, None)
        if not isinstance(config, dict) or not isinstance(config.get("codex"), dict):
            return 2
        codex_config = config["codex"]
        homes = resolve_codex_homes(codex_config)
        if reported not in homes:
            return 2

        now = time.time()
        state = merge_state(load_json(STATE_PATH, {}))
        current = strict_codex_pointer()
        snapshot = _persisted_codex_snapshot(state, current or "")
        exclusions = _codex_control_exclusions(codex_config, state, homes, now)
        filtered = tuple(
            account if (
                account.account_id in homes
                and account.account_id not in exclusions
                and codex_home_identity(account.account_id) is not None
            ) else dataclasses.replace(
                account, windows=tuple(), observed_at=None, error="control-excluded"
            )
            for account in snapshot.accounts
        )
        snapshot = dataclasses.replace(
            snapshot,
            active_account_id=reported,
            accounts=filtered,
            hard_limit_observed=True,
        )
        provider_state = policy_state(state["providers"].get("codex", {}))
        result = evaluate(
            snapshot, provider_state,
            policy_config(codex_config, config, "codex"), now,
        )
        apply_result_state(state, "codex", result.next_state)
        if current != reported:
            _write_control_state(state)
            if not _valid_codex_control_home(
                current, codex_config, state, exclusions
            ):
                return _control_result("refused", "invalid-active-home", 1)
            print(current)
            return 0

        selected = select_codex_target(
            snapshot,
            result.accounts,
            result.next_state,
            policy_config(codex_config, config, "codex"),
            now,
        )
        target = selected.account_id if selected is not None else None

        # The latch is durable before any pointer move. A failure after this
        # write leaves codex-home rejecting the old exhausted pointer.
        _write_control_state(state)
        if target is None:
            return _control_result(
                "fleet-exhausted", "no-fresh-healthy-home", 3
            )
        if not _valid_codex_control_home(target, codex_config, state, exclusions):
            return _control_result("refused", "invalid-target-home", 1)
        atomic_pointer(target)
        print(target)
        return 0
    finally:
        release_control_lock(handle)


def execute_switch(
    decision: Decision, enforce: bool, log: Log,
    state: Optional[Dict[str, Any]] = None, now: Optional[float] = None,
    config: Any = None, force: bool = False, control_lock: Optional["ControlLock"] = None,
    clock: Optional[Clock] = None,
) -> bool:
    provider = decision_attr(decision, "provider")
    target = str(decision_attr(decision, "to_account_id"))
    prefix = "" if enforce else "DRY-RUN "
    log.write("%sswitch provider=%s target=%s reason=%s" % (prefix, provider, target, decision.reason))
    if not enforce:
        return False
    if provider == "claude":
        def switch_outcome(value: Any) -> str:
            reason = _provider_result_reason(value)
            if reason != "success":
                return reason
            try:
                landed = str(json.loads(value[1]).get("activeAccountNumber"))
            except (AttributeError, IndexError, TypeError, ValueError):
                landed = ""
            return "success" if landed == target else "switch-not-landed"

        result = provider_call(
            state or default_state(), _provider_key("claude", target), "switch",
            time.time() if now is None else now, config or {}, log,
            # This runs inside the tick's own control lock. `--no-probe`
            # makes the child write the pointer and render CACHED JSON, so it
            # never invokes the control client's `probe-admit`/`probe-record`
            # and can never block on the lock its own parent holds.
            lambda: run_command([
                "cswap", "switch", target, "--json", "--no-probe",
            ]),
            force=force, control_lock=control_lock, clock=clock,
            outcome_classifier=switch_outcome,
        )
        if not result.attempted:
            log.write(
                "Claude switch deferred by provider gate: %s" % result.reason,
                "WARN",
            )
            return False
        code, stdout, stderr = result.value
        if code != 0:
            log.write("Claude switch deferred until next tick rc=%s error=%s" % (code, stderr.strip()), "WARN")
            return False
        try:
            landed = str(json.loads(stdout).get("activeAccountNumber"))
        except (AttributeError, TypeError, ValueError):
            landed = ""
        if landed != target:
            log.write(
                "Claude switch did not land target=%s reported=%s"
                % (target, landed or "unknown"),
                "WARN",
            )
            return False
        roster_code, roster_stdout, roster_stderr = _run_claude_roster()
        try:
            roster_landed = str(json.loads(roster_stdout).get("activeAccountNumber"))
        except (AttributeError, TypeError, ValueError):
            roster_landed = ""
        if roster_code != 0 or roster_landed != target:
            log.write(
                "Claude switch response was not confirmed by roster read-back "
                "target=%s reported=%s error=%s"
                % (target, roster_landed or "unknown", roster_stderr.strip()),
                "WARN",
            )
            return False
        stored = (state or {}).get("claudeTelemetry")
        payload = stored.get("payload") if isinstance(stored, dict) else None
        if isinstance(payload, dict):
            payload["activeAccountNumber"] = int(target) if target.isdigit() else target
        log.write("Claude switch completed payload=%s" % stdout.strip())
        return True
    if provider == "codex":
        atomic_pointer(target)
        try:
            expected_target = str(Path(target).resolve())
        except (OSError, RuntimeError, ValueError):
            expected_target = target
        if strict_codex_pointer() != expected_target:
            log.write(
                "Codex pointer write did not land target=%s" % target,
                "WARN",
            )
            return False
        log.write("Codex pointer switched target=%s" % target)
        return True
    log.write("unknown switch provider=%s" % provider, "ERROR")
    return False


def _claude_handoff_target_preflight(
    target_digest: str, target_identity: Dict[str, Any], target_home: str,
    direct_exchange: bool, state: Dict[str, Any], now: float,
    config: Dict[str, Any], force: bool, log: Log, clock: Clock,
    target_record: Optional[Dict[str, Any]] = None,
    control_lock: Optional["ControlLock"] = None,
) -> Optional[str]:
    """Return a refusal reason unless this exact target has fresh direct proof.

    A physical slot may have been re-used since its last observation.  The
    preflight therefore reads and records usage under the account digest, and
    requires both the token digest and identity tag to match before a handoff
    can commit.  This is intentionally after policy selection: it closes the
    race between collection and credential installation without adding normal
    provider calls for every candidate.
    """

    binding = (state.get("claudeLaneBindings") or {}).get(target_home) or {}
    account = (state.get("claudeLaneAccounts") or {}).get(target_digest) or {}
    credential_changed_at = number(
        binding.get("credentialChangedAt") if direct_exchange
        else account.get("credentialChangedAt")
    ) or 0.0
    expected_token_digest = str(
        binding.get("accessTokenDigest") if direct_exchange
        else account.get("accessTokenDigest") or ""
    )
    interval = _probing_config(config)["directMinIntervalSeconds"]

    def valid_identity(value: Any) -> Optional[Dict[str, str]]:
        if not isinstance(value, dict):
            return None
        organization = str(value.get("org") or value.get("organizationUuid") or "")
        email = str(value.get("email") or "")
        try:
            digest = account_digest(organization, email)
        except LaneError:
            return None
        if not hmac.compare_digest(digest, target_digest):
            return None
        return {"organizationUuid": organization, "email": email}

    # The on-disk record was written by a completed drain/migration and is
    # validated again by its reader.  Its identity is therefore authoritative
    # once its own-token usage request succeeds below.
    declared = None if direct_exchange else valid_identity(target_record)
    if declared is not None and str((target_record or {}).get("digest") or "") != target_digest:
        declared = None
    if declared is not None:
        expected_token_digest = _claude_access_token_digest(target_record or {})

    verified_identity: Optional[Dict[str, str]] = None
    for profile in (state.get("claudeLaneVerifiedProfiles") or {}).values():
        candidate = valid_identity(profile)
        if candidate is None:
            continue
        digest = str(profile.get("accessTokenDigest") or "")
        if expected_token_digest and hmac.compare_digest(digest, expected_token_digest):
            verified_identity = candidate
            break
    selected_identity = declared or verified_identity or valid_identity(target_identity)
    identity = _claude_usage_identity(
        (selected_identity or {}).get("organizationUuid"),
        (selected_identity or {}).get("email"),
    )
    expected_identity = _identity_digest(identity)

    def proven(entry: Any) -> bool:
        if not isinstance(entry, dict):
            return False
        observed_at = number(entry.get("observed_at"))
        return bool(
            entry.get("source") == "direct"
            and entry.get("direct_reason") == "success"
            and observed_at is not None
            and now - observed_at <= interval
            and observed_at >= credential_changed_at
            and expected_identity is not None
            and hmac.compare_digest(str(entry.get("cache_identity") or ""), expected_identity)
            and (not expected_token_digest or hmac.compare_digest(
                str(entry.get("accessTokenDigest") or ""), expected_token_digest
            ))
            and _ledger_windows(entry)
        )

    ledger = _probe_ledger(state, "claude")
    entry = ledger.get(target_digest)
    # A record declaration requires this handoff's own usage observation; a
    # cache can be proof for a verified live profile but not for a parked
    # record whose profile slot is intentionally absent from the live host.
    if declared is not None or not proven(entry):
        try:
            if direct_exchange:
                with oauth_locks((Path(target_home),)):
                    credential = read_lane_credential(Path(target_home))
                token = str((credential.get("claudeAiOauth") or {}).get("accessToken") or "")
                token_digest = _claude_access_token_digest(credential)
            else:
                token = _stored_claude_access_token(
                    config.get("claude") or {}, state, account, now, log,
                    control_lock=control_lock,
                ) or ""
                token_digest = str(account.get("accessTokenDigest") or "")
            if not token:
                return "no-usable-target-token"
            observed = _claude_direct_windows(
                token, state, target_digest, now, config, log, identity,
                True, "claude-handoff-preflight:%s:%s" % (target_digest, uuid.uuid4().hex),
                with_result=True, clock=clock,
                control_lock=control_lock,
            )
            if isinstance(observed, tuple) and len(observed) == 2 and isinstance(observed[1], ProviderCallResult):
                windows, result = observed
                if not result.attempted:
                    return "target-usage-%s" % result.reason
            else:
                windows = observed
            if not windows:
                record_direct_probe(
                    state, _provider_key("claude", target_digest), now, config,
                    "incomplete-response", identity=identity, clock=clock,
                    control_lock=control_lock,
                )
                return "target-usage-unavailable"
            record_direct_probe(
                state, _provider_key("claude", target_digest), now, config,
                "success", tuple(windows), identity=identity, clock=clock,
                control_lock=control_lock,
            )
            entry = _probe_ledger(state, "claude").get(target_digest) or {}
            entry["accessTokenDigest"] = token_digest
            _probe_ledger(state, "claude")[target_digest] = entry
        except (LaneError, OSError, urllib.error.HTTPError, http.client.HTTPException,
                TimeoutError, ValueError) as error:
            if declared is None:
                return "target-identity-unknown"
            return "target-usage-read-failed:%s" % type(error).__name__
    if not proven(_probe_ledger(state, "claude").get(target_digest)):
        return "target-usage-not-proven"

    windows = _ledger_windows(_probe_ledger(state, "claude")[target_digest])
    policy = policy_config(config.get("claude") or {}, config, "claude")
    for window in windows:
        limit = (
            policy.five_hour_threshold if window.kind == WindowKind.FIVE_HOUR
            else policy.fable_exchange_threshold
            if window.name.lower() == "scoped:fable" else policy.weekly_threshold
        )
        if limit is not None and window.used_percent >= limit:
            return "target-walled:%s=%.0f" % (window.name, window.used_percent)
    return None


def execute_claude_lane_switch(
    decision: Decision, snapshot: ProviderSnapshot, enforce: bool, log: Log,
    state: Dict[str, Any], now: float, config: Dict[str, Any], force: bool,
    scheduler_clock: Clock, control_lock: Optional["ControlLock"] = None,
) -> bool:
    """Install the selected stored identity into its physical lane.

    Policy still reasons in physical slots.  The binding digest is only a
    cache-invalidation tag and store key; it never becomes a probe-ledger key.
    """

    claude_config = config.get("claude") or {}
    lanes = _claude_lane_homes(claude_config)
    homes = resolve_claude_homes(claude_config)
    if not lanes:
        return execute_switch(
            decision, enforce, log, state, now, config, force,
            control_lock=control_lock, clock=scheduler_clock,
        )
    source_slot = str(snapshot.active_account_id or decision_attr(decision, "from_account_id", ""))
    try:
        source_home = homes[int(source_slot) - 1]
    except (IndexError, TypeError, ValueError):
        log.write("Claude lane switch refused: active physical slot is unknown", "WARN")
        return False
    if source_home not in lanes:
        log.write("Claude lane switch refused: active home is not a configured lane", "WARN")
        return False
    target_slot = str(decision_attr(decision, "to_account_id", ""))
    effective_mode = lane_mode(claude_config) if enforce else "shadow"
    target_home = ""
    try:
        target_home = homes[int(target_slot) - 1]
    except (IndexError, TypeError, ValueError):
        pass
    if effective_mode == "shadow":
        profile = (state.get("claudeLaneVerifiedProfiles") or {}).get(source_slot)
        source = profile if isinstance(profile, dict) else (
            (state.get("claudeLaneBindings") or {}).get(source_home) or {}
        )
        exchange = target_home in lanes
        counter = "lane_shadow_would_exchange" if exchange else "lane_shadow_would_swap"
        _increment_operational_counter(state, counter)
        log.write(
            "SHADOW lane: would %s %s %s -> %s reason=%s"
            % ("exchange" if exchange else "swap", source_home,
               source.get("email") or source.get("digest") or source_slot,
               target_slot, decision.reason)
        )
        return execute_switch(
            decision, enforce, log, state, now, config, force,
            control_lock, scheduler_clock,
        )
    target_identity = (state.get("claudeIdentities") or {}).get(target_slot)
    if not isinstance(target_identity, dict):
        log.write("Claude lane switch refused: target identity is unknown", "WARN")
        return False
    try:
        target_digest = account_digest(
            str(target_identity.get("org") or ""),
            str(target_identity.get("email") or ""),
        )
    except LaneError as error:
        log.write("Claude lane switch refused: %s" % error, "WARN")
        return False
    _ensure_claude_lane_state(state)
    source_binding = (state.get("claudeLaneBindings") or {}).get(source_home)
    if not isinstance(source_binding, dict) or not source_binding.get("digest"):
        log.write("Claude lane switch refused: active lane identity is unknown", "WARN")
        return False
    if hmac.compare_digest(str(source_binding.get("digest") or ""), target_digest):
        # Historical context removed
        # exchange a lane with the very identity it already holds.
        log.write(
            "Claude lane switch refused: source and target have the same identity",
            "WARN",
        )
        return False
    peer_binding = (state.get("claudeLaneBindings") or {}).get(target_home)
    direct_exchange = (
        target_home in lanes and isinstance(peer_binding, dict)
        and str(peer_binding.get("digest") or "") == target_digest
    )
    target_record: Dict[str, Any]
    if direct_exchange:
        target_record = dict(peer_binding)
    else:
        target_path = CONFIG_ROOT / "claude-store" / (target_digest + ".json")
        try:
            target_record = read_store_record(target_path, target_digest)
        except LaneError as error:
            log.write(
                "Claude lane switch refused: selected account is not a valid inactive store record: %s"
                % error,
                "WARN",
            )
            return False

    preflight_refusal = _claude_handoff_target_preflight(
        target_digest, target_identity, target_home, direct_exchange, state,
        now, config, force, log, scheduler_clock, target_record=target_record,
        control_lock=control_lock,
    )
    if preflight_refusal is not None:
        _increment_operational_counter(state, "claude_handoff_target_rejected")
        open_incident(
            state, "claude", "fleet", "fable-reserve", "availability",
            "lane handoff target rejected (%s); keeping the current lane"
            % preflight_refusal,
            "subswitchctl status --json; free a Claude account or wait for the "
            "soonest scoped:Fable reset",
            None, now, log, notifications_enabled=False,
            control_lock=control_lock,
        )
        log.write(
            "Claude lane handoff target rejected digest=%s reason=%s"
            % (target_digest[:12], preflight_refusal), "WARN",
        )
        return False

    affected_lane_slots = [(source_slot, source_home)]
    if direct_exchange:
        affected_lane_slots.append((target_slot, target_home))
    before_usage_bindings = {
        home: dict(binding)
        for _slot, home in affected_lane_slots
        for binding in [(state.get("claudeLaneBindings") or {}).get(home) or {}]
        if isinstance(binding, dict)
    }
    usage_rekeyed = False

    def persist_lane_state(_state: Dict[str, Any]) -> None:
        """Repair the physical usage/cache keys before the lane commit is acked."""

        nonlocal usage_rekeyed
        if not usage_rekeyed:
            _reattribute_claude_lane_usage(
                state, before_usage_bindings, affected_lane_slots, now, log,
            )
            usage_rekeyed = True
        _persist_claude_lane_state(state, control_lock)

    def verify_identity(
        access_token: str, slot: str, held_control: Optional["ControlLock"] = None,
    ) -> Optional[Dict[str, Any]]:
        token_digest = hashlib.sha256(access_token.encode("utf-8")).hexdigest()
        owner, outcome = _claude_token_email(
            access_token, now, state, slot, config, log,
            identity="token:%s" % token_digest, force=force,
            episode_id="claude-lane:%s:%s" % (slot, uuid.uuid4().hex),
            clock=scheduler_clock, with_result=True, control_lock=held_control,
        )
        if not outcome.attempted and outcome.reason != "profile-cache":
            return None
        profile = (state.get("claudeLaneVerifiedProfiles") or {}).get(str(slot))
        if (
            not owner or not isinstance(profile, dict)
            or not hmac.compare_digest(
                token_digest, str(profile.get("accessTokenDigest") or "")
            )
            or owner.lower() != str(profile.get("email") or "").lower()
        ):
            return None
        return {
            "email": str(profile["email"]),
            "organizationUuid": str(profile.get("organizationUuid") or ""),
        }

    manager = LaneManager(
        CONFIG_ROOT, state, verify_identity, log=log, now=lambda: now,
        persist_state=persist_lane_state,
    )
    try:
        landed = (
            manager.exchange(
                Path(source_home), Path(target_home), str(decision.reason),
                source_slot, target_slot, mode="enforce", control_handle=control_lock,
            ) if direct_exchange else manager.handoff(
                Path(source_home), source_binding, target_digest,
                str(decision.reason), source_slot, mode="enforce",
                control_handle=control_lock,
            )
        )
    except EmptyOAuthRecord:
        provider_state = state.setdefault("providers", {}).setdefault("claude", {})
        dead = provider_state.setdefault("auth_dead_accounts", {}).setdefault(
            "claude", {}
        )
        dead[source_slot] = True
        dead_at = provider_state.setdefault("auth_dead_at", {}).setdefault(
            "claude", {}
        )
        dead_at[source_slot] = now
        log.write("Claude lane harvest refused an empty live record", "WARN")
        return False
    except LandingMismatch as error:
        open_incident(
            state,
            "claude",
            target_digest,
            "lane-handoff-not-landing",
            "unlanded",
            "lane=%s target=%s error=%s" % (source_home, target_digest, error),
            "subswitchctl status",
            None,
            now,
            log,
            notifications_enabled=False,
            control_lock=control_lock,
        )
        log.write("Claude lane handoff failed: %s" % error, "WARN")
        return False
    except (StoreWriteConflict, LaneError) as error:
        log.write("Claude lane handoff failed: %s" % error, "WARN")
        return False
    if landed:
        # Real LaneManager calls ``persist_lane_state`` as part of its commit.
        # Retain this fallback for compatibility with focused test doubles and
        # older manager implementations that acknowledge externally.
        if not usage_rekeyed:
            _reattribute_claude_lane_usage(
                state, before_usage_bindings, affected_lane_slots, now, log,
            )
            usage_rekeyed = True
        binding = state.setdefault("claudeLaneBindings", {}).get(source_home) or {}
        registry = state.setdefault("claudeIdentities", {})
        registry[source_slot] = {
            "org": binding.get("organizationUuid") or target_record.get("organizationUuid") or "",
            "email": binding.get("email") or target_record.get("email") or "",
        }
        entry = _physical_ledger_entry(
            _probe_ledger(state, "claude"), _provider_key("claude", source_slot)
        )
        _invalidate_usage_cache(
            entry,
            _claude_usage_identity(
                binding.get("organizationUuid"), binding.get("email"),
            ),
        )
        if direct_exchange:
            peer = state["claudeLaneBindings"].get(target_home) or {}
            registry[target_slot] = {
                "org": peer.get("organizationUuid") or "",
                "email": peer.get("email") or "",
            }
            peer_entry = _physical_ledger_entry(
                _probe_ledger(state, "claude"),
                _provider_key("claude", target_slot),
            )
            # An exchange changes two physical slots; invalidate each changed
            # slot exactly once with the same stable org/email tag collection
            # uses on its next pass.
            _invalidate_usage_cache(
                peer_entry,
                _claude_usage_identity(
                    peer.get("organizationUuid"), peer.get("email"),
                ),
            )
        log.write(
            "Claude lane handoff landed home=%s digest=%s"
            % (source_home, target_digest[:12])
        )
    return landed


def recover_claude_lane_handoff(
    config: Dict[str, Any], state: Dict[str, Any], log: Log,
    scheduler_clock: Clock, force: bool = False,
    control_lock: Optional["ControlLock"] = None,
    inventory_source: Callable[[], Dict[str, Dict[str, Any]]] = _system_claude_inventory_source,
) -> bool:
    """Converge one unfinished lane journal before accepting daemon work."""

    claude_config = config.get("claude") or {}
    if not _claude_lane_homes(claude_config):
        return False
    journal_path = CONFIG_ROOT / "claude-lane-journal.json"
    journal = load_json(journal_path, None)
    if not isinstance(journal, dict):
        return False
    mode = lane_mode(claude_config)
    if mode == "shadow":
        # Startup shadow is observational only: do not even materialize lane
        # state that main() could persist later in the same process.
        log.write("SHADOW lane: pending journal preserved", "WARN")
        return False
    owned_control = control_lock is None
    control_handle = acquire_control_lock() if owned_control else control_lock
    if not getattr(control_handle, "state_was_merged", lambda _state: False)(state):
        _merge_late_control_state(state, control_handle)
    _ensure_claude_lane_state(state)
    target_digest = str(journal.get("toDigest") or "")
    now = scheduler_clock.now_wall()

    def verify_identity(
        access_token: str, slot: str, held_control: Optional["ControlLock"] = None,
    ) -> Optional[Dict[str, Any]]:
        token_digest = hashlib.sha256(access_token.encode("utf-8")).hexdigest()
        owner, outcome = _claude_token_email(
            access_token, now, state, slot, config, log,
            identity="token:%s" % token_digest, force=force,
            episode_id="claude-lane-recovery:%s" % uuid.uuid4().hex,
            clock=scheduler_clock, with_result=True, control_lock=held_control,
        )
        if not outcome.attempted and outcome.reason != "profile-cache":
            return None
        profile = (state.get("claudeLaneVerifiedProfiles") or {}).get(str(slot))
        if (
            not owner or not isinstance(profile, dict)
            or not hmac.compare_digest(
                token_digest, str(profile.get("accessTokenDigest") or "")
            )
            or owner.lower() != str(profile.get("email") or "").lower()
        ):
            return None
        return {
            "email": str(profile["email"]),
            "organizationUuid": str(profile.get("organizationUuid") or ""),
        }

    def migration_source_refusal(home: Path) -> Optional[str]:
        live = _live_claude_homes_from_inventory(inventory_source() or {})
        if "*" in live:
            return "live-home"
        canonical = str(home.resolve())
        if canonical in _claude_lane_homes(claude_config):
            return "lane-home"
        if strict_claude_pointer(claude_config) == canonical:
            return "pointer-target"
        if canonical in live:
            return "live-home"
        return None

    manager = LaneManager(
        CONFIG_ROOT, state, verify_identity, log=log, now=lambda: now,
        persist_state=lambda _state: _persist_claude_lane_state(
            state, control_handle
        ),
        migration_source_validator=migration_source_refusal,
    )
    try:
        recovered = manager.recover(
            control_handle=control_handle, mode=mode
        )
    except LaneError as error:
        log.write("Claude lane startup recovery failed safely: %s" % error, "ERROR")
        return False
    finally:
        if owned_control:
            release_control_lock(control_handle)
    if recovered:
        log.write("Claude lane startup recovery completed")
    return recovered


def execute_inactive_claude_store_keepalives(
    config: Dict[str, Any], state: Dict[str, Any], log: Log, now: float,
    only_digests: Optional[Sequence[str]] = None, force: bool = False,
    control_lock: Optional[ControlLock] = None,
) -> List[str]:
    """Run the existing keepalive against private, never-pointed store homes."""

    claude_config = config.get("claude") or {}
    lanes = _claude_lane_homes(claude_config)
    if not lanes:
        return []
    if lane_mode(claude_config) == "shadow":
        homes = resolve_claude_homes(claude_config)
        for slot, home in enumerate(homes, start=1):
            if home in lanes:
                continue
            _increment_operational_counter(state, "lane_shadow_would_keepalive")
            log.write(
                "SHADOW lane: would keepalive home=%s slot=%s" % (home, slot)
            )
        return []
    journal_path = CONFIG_ROOT / "claude-lane-journal.json"
    if journal_path.exists():
        log.write(
            "Claude stored-account keepalive refused: lane recovery pending",
            "WARN",
        )
        return []
    store_root = CONFIG_ROOT / "claude-store"
    if not store_root.is_dir():
        return []
    active = {
        str(binding.get("digest"))
        for binding in (state.get("claudeLaneBindings") or {}).values()
        if isinstance(binding, dict) and binding.get("digest")
    }
    interval = 21600.0  # same six-hour cadence as claude-keepalive.timer
    records = state.setdefault("claudeStoreKeepalives", {})
    requested = {str(digest) for digest in (only_digests or ())}
    due: List[str] = []
    for path in sorted(store_root.glob("*.json")):
        digest = path.stem
        if requested and digest not in requested:
            continue
        if digest in active:
            continue
        account = (state.get("claudeLaneAccounts") or {}).get(digest)
        if not isinstance(account, dict) or account.get("location") != "store":
            continue
        previous = records.get(digest)
        previous_at = number(previous.get("at")) if isinstance(previous, dict) else None
        if force or previous_at is None or now - previous_at >= interval:
            due.append(digest)
    completed: List[str] = []

    def runner(home: Path, environment: Dict[str, str]) -> int:
        child_environment = dict(os.environ)
        child_environment.update(environment)
        child_environment["SUBSWITCH_KEEPALIVE_LOG"] = str(
            CONFIG_ROOT / "logs" / "claude-store-keepalive.log"
        )
        code, _stdout, stderr = run_command(
            [str(REPO_DIR / "bin" / "claude-keepalive"), str(home)],
            env=child_environment, timeout=130.0,
        )
        if code != 0:
            log.write(
                "Claude stored-account keepalive failed digest=%s rc=%s error=%s"
                % (digest[:12], code, stderr.strip()),
                "WARN",
            )
        return code

    keepalive_control: List[Optional[ControlLock]] = [None]

    @contextlib.contextmanager
    def keepalive_guard() -> Iterable[None]:
        acquired = _acquire_persistence_lock(control_lock)
        handle = control_lock if control_lock is not None else acquired
        keepalive_control[0] = handle
        try:
            _merge_late_control_state(state, handle)
            yield
        finally:
            keepalive_control[0] = None
            if acquired is not None:
                release_control_lock(acquired)

    manager = LaneManager(
        CONFIG_ROOT, state, lambda *_args: None,
        log=log, now=lambda: now,
        persist_state=lambda _state: _persist_claude_lane_state(
            state, keepalive_control[0]
        ),
        mutation_guard=keepalive_guard,
    )
    for digest in due:
        state.setdefault("claudeStoreKeepalives", {})[digest] = {
            "at": now, "updatedAt": now, "status": "running",
        }
        try:
            refreshed = refresh_stored_account(manager, digest, runner)
        except (LaneError, StoreWriteConflict) as error:
            state.setdefault("claudeStoreKeepalives", {})[digest] = {
                "at": now,
                "updatedAt": math.nextafter(float(now), math.inf),
                "status": "conflict",
                "detail": str(error)[:160],
            }
            continue
        state.setdefault("claudeStoreKeepalives", {})[digest] = {
            "at": now,
            "updatedAt": math.nextafter(float(now), math.inf),
            "status": "refreshed" if refreshed else "failed",
        }
        if refreshed:
            completed.append(digest)
    if due:
        _persist_claude_lane_state(state, control_lock)
    return completed


def pane_message_offset(
    capture: str, history_size: int,
    signatures: Sequence[str] = DEFAULT_CODEX_LIMIT_SIGNATURES,
    pane: str = "",
) -> Optional[str]:
    del history_size
    matching = [
        line.strip() for line in capture.splitlines()[-40:]
        if any(
            re.fullmatch(r"ERROR:\s*%s[.!]?" % re.escape(signature), line.strip())
            for signature in signatures
        )
    ]
    if not matching:
        return None
    material = "%s:%s" % (pane, matching[-1])
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def healthy_codex_target(
    snapshot: ProviderSnapshot,
    result: PolicyResult,
    config: PolicyConfig,
    now: float,
    preferred: Optional[str],
) -> Optional[str]:
    """Delegate watcher resume selection to the policy pointer gate."""
    selected = select_codex_target(
        snapshot,
        result.accounts,
        result.next_state,
        config,
        now,
        preferred=preferred,
        include_active=True,
    )
    return selected.account_id if selected is not None else None


def execute_codex_switch(
    decision: Decision,
    snapshot: ProviderSnapshot,
    result: PolicyResult,
    config: PolicyConfig,
    now: float,
    enforce: bool,
    log: Log,
) -> bool:
    """Authorize every daemon pointer move through the policy selector."""

    proposed = str(decision_attr(decision, "to_account_id"))
    selected = select_codex_target(
        snapshot,
        result.accounts,
        result.next_state,
        config,
        now,
        preferred=proposed,
    )
    if selected is None or selected.account_id != proposed:
        log.write("Codex switch refused reason=no-fresh-healthy-home", "WARN")
        return False
    if not enforce:
        return False
    atomic_pointer(selected.account_id)
    log.write("Codex pointer switched target=%s" % selected.account_id)
    return True


CODEX_EXEC_RE = re.compile(
    r"(?:^|\s)(?:\S*/)?codex\s+exec(?:\s|$)"
)
# Unambiguous dead-auth signatures. These never self-heal (a revoked/invalidated
# refresh token stays dead until re-login), so we surface them immediately —
# unlike transient network/SSL/timeout errors, which the collector's backoff
# retries silently.
DEAD_AUTH_RE = re.compile(
    r"invalid[_ ]grant|\bauth-401\b|\bHTTP(?:\s+Error)?\s+401\b",
    re.IGNORECASE,
)

# Errors that COULD be a dead login but are individually ambiguous — any one of
# them may be a transient blip, so they only count once they persist.
AUTH_SHAPED_RE = re.compile(
    r"\b401\b|invalid[_ ]grant",
    re.IGNORECASE,
)
DEAD_AUTH_MIN_FAILURES = 4


def record_pending_switch(
    state: Dict[str, Any],
    provider: str,
    target: str,
    now: float,
    reason: str,
    log: Log,
    notifications_enabled: bool = True,
    control_lock: Optional["ControlLock"] = None,
) -> None:
    """Replace one provider retry without orphaning the old target incident."""

    pending = state.setdefault("pendingSwitch", {})
    previous = pending.get(provider)
    old_target = str(previous.get("target") or "") if isinstance(previous, dict) else ""
    if old_target and old_target != target:
        resolve_incident(
            state, provider, old_target, "switch-not-landing", now, log,
            notifications_enabled=False, control_lock=control_lock,
            detail="superseded by %s" % target,
        )
    pending[provider] = {
        "target": target,
        "at": now,
        "reason": reason,
        "misses": (
            int(previous.get("misses", 0))
            if isinstance(previous, dict) and old_target == target else 0
        ),
    }


def _persist_pending_switch(
    state: Dict[str, Any], provider: str, now: float,
    control_lock: Optional["ControlLock"] = None,
) -> None:
    """Durably record an attempted switch before any later scanner can raise."""

    handle = _acquire_persistence_lock(control_lock)
    try:
        persisted = merge_state(load_json(STATE_PATH, {}))
        memory_entry = (state.get("pendingSwitch") or {}).get(provider)
        pending = persisted.setdefault("pendingSwitch", {})
        if isinstance(memory_entry, dict):
            pending[provider] = dict(memory_entry)
        else:
            pending.pop(provider, None)
        persisted["updatedAt"] = max(
            float(persisted.get("updatedAt") or 0.0), float(now)
        )
        atomic_write(
            STATE_PATH, json.dumps(persisted, indent=2, sort_keys=True) + "\n"
        )
    finally:
        if handle is not None:
            release_control_lock(handle)


def drop_ineligible_pending_switches(
    config: Dict[str, Any],
    state: Dict[str, Any],
    snapshots: Dict[str, ProviderSnapshot],
    now: float,
    log: Log,
    control_lock: Optional["ControlLock"] = None,
) -> None:
    """Discard retry state when its destination no longer belongs to the fleet."""

    pending = state.setdefault("pendingSwitch", {})
    for provider in list(pending):
        entry = pending.get(provider)
        snapshot = snapshots.get(provider)
        if not isinstance(entry, dict) or snapshot is None:
            continue
        target = str(entry.get("target") or "")
        if not target:
            pending.pop(provider, None)
            continue
        if provider == "codex":
            eligible = set(resolve_codex_homes(config.get("codex") or {}))
            target_left = target not in eligible
        elif provider == "claude":
            roster = {account.account_id for account in snapshot.accounts}
            homes = resolve_claude_homes(config.get("claude") or {})
            configured = {str(index) for index in range(1, len(homes) + 1)}
            # An empty Claude snapshot can be a collector outage. Treat only a
            # non-empty current roster, or an explicit homes list, as removal
            # evidence; unknown telemetry must not erase a legitimate retry.
            target_left = bool(roster) and target not in roster
            if not roster and configured:
                target_left = target not in configured
        else:
            continue
        if not target_left:
            continue

        pending.pop(provider, None)
        provider_state = state.setdefault("providers", {}).setdefault(provider, {})
        attempts = provider_state.setdefault("unlanded_switch_attempts", {})
        if isinstance(attempts, dict):
            attempts.pop(provider, None)
        resolve_incident(
            state, provider, target, "switch-not-landing", now, log,
            notifications_enabled=False, control_lock=control_lock,
            detail="target left the roster",
        )
        log.write(
            "pending switch to %s dropped: target left the roster" % target,
            "INFO",
        )


def scan_unlanded_switches(
    config: Dict[str, Any],
    state: Dict[str, Any],
    snapshots: Dict[str, ProviderSnapshot],
    now: float,
    log: Log,
    notifications_enabled: bool = True,
    control_lock: Optional["ControlLock"] = None,
) -> None:
    """Alert when a decided switch never actually lands.

    `execute_switch` reports the EXECUTOR's exit code, not the outcome. `cswap
    switch` can exit 0 without moving — a busy slot, a keychain refusal, an error
    carried in the JSON payload nobody parses — and the only signal is a log line
    and a banner both reading "switched 1 -> 2". Measured over 12 simulated
    hours: 720 attempts, 720 success notices, zero warnings, and the active
    account never moved. Rotation dead, every indicator claiming the opposite.

    So the check is the obvious one nobody was doing: compare the account the
    fleet is ON against the one we asked for, on the following tick. Three
    consecutive misses is a real failure, not a race — the pointer and cswap both
    apply well inside one poll.
    """
    pending = state.setdefault("pendingSwitch", {})
    pending_keys = {
        (str(provider), str(entry.get("target") or ""))
        for provider, entry in pending.items()
        if isinstance(entry, dict) and entry.get("target")
    }
    for entry in list((state.get("incidents") or {}).values()):
        if not isinstance(entry, dict):
            continue
        if entry.get("status") != "open" or entry.get("kind") != "switch-not-landing":
            continue
        provider = str(entry.get("provider") or "")
        subject = str(entry.get("subject") or "")
        if (provider, subject) in pending_keys:
            continue
        resolve_incident(
            state, provider, subject, "switch-not-landing", now, log,
            notifications_enabled=False, control_lock=control_lock,
            detail="no pending switch",
        )
    if not config.get("unlandedSwitchNotify", True):
        return
    for provider in list(pending):
        entry = pending.get(provider)
        snapshot = snapshots.get(provider)
        if not isinstance(entry, dict) or snapshot is None:
            continue
        if now <= float(entry.get("at") or 0.0):
            continue                      # same tick as the request; nothing to judge
        target = str(entry.get("target") or "")
        active = str(snapshot.active_account_id or "")
        if not target:
            pending.pop(provider, None)
            continue
        if not active:
            continue        # collector failed: unknown is not "did not land"
        if active == target:
            pending.pop(provider, None)   # landed
            resolve_incident(
                state, provider, target, "switch-not-landing", now, log,
                notifications_enabled, control_lock=control_lock,
            )
            continue
        # B-3: expire a request nobody can judge any more — a provider disabled
        # mid-flight left an entry that later judged an ancient target against
        # today's active account and fired a false alert.
        if now - float(entry.get("at") or now) > _cfg_num(
            config, "pendingSwitchMaxSeconds", 900
        ):
            pending.pop(provider, None)
            resolve_incident(
                state, provider, target, "switch-not-landing", now, log,
                notifications_enabled, control_lock=control_lock,
            )
            continue

        misses = int(entry.get("misses", 0)) + 1
        entry["misses"] = misses
        log.write(
            "%s switch did not land: asked for %s, still on %s (%d in a row)"
            % (provider, target, snapshot.active_account_id, misses),
            "WARN",
        )
        if misses < 3:
            continue
        command = (
            "cswap switch --json %s" % target
            if provider == "claude"
            else "subswitchctl codex-rotate --exhausted %s" % active
        )
        adopt_legacy_open_incident(
            state, provider, target, "switch-not-landing", "unlanded",
            entry.get("notifiedAt"),
        )
        incident_key = incident_id(provider, target, "switch-not-landing")
        prior_incident = (state.get("incidents") or {}).get(incident_key) or {}
        was_open = prior_incident.get("status") == "open"
        switch_reason = str(entry.get("reason") or "unspecified")
        iid = open_incident(
            state, provider, target, "switch-not-landing", "unlanded",
            "asked %d times; still on %s; reason=%s"
            % (misses, active, switch_reason), command,
            _account_reset(snapshot, target), now, log, notifications_enabled,
            control_lock=control_lock,
        )
        if not was_open:
            _increment_operational_counter(
                state, "unlanded_switch_incidents"
            )
        incident = (state.get("incidents") or {}).get(iid) or {}
        entry["attemptedAt"] = incident.get("attemptedAt", now)
        if incident.get("openSent"):
            entry["notifiedAt"] = now


def scan_unusable_claude_fleet(
    config: Dict[str, Any],
    state: Dict[str, Any],
    snapshot: ProviderSnapshot,
    now: float,
    log: Log,
    notifications_enabled: bool = True, control_lock: Optional[ControlLock] = None,
    runtime_config: Optional[Dict[str, Any]] = None,
) -> None:
    """Alert when NO Claude account can serve — including when there are none.

    `scan_invisible_claude_accounts` iterates the SNAPSHOT, so it can only speak
    for accounts that are in it. Every total failure empties the snapshot —
    `cswap` missing from PATH or crashing, a locked credential store, an upgrade banner
    printed before the JSON, a payload whose shape changed — and an empty list
    means the alert loop never runs at all. Measured over 24 simulated hours of a
    non-zero `cswap` exit: 1440 log lines, zero notifications.

    Nothing else covers it. `guard_claude_identities` deliberately refuses to
    erase the registry from an empty response, so the heartbeat's roster check
    compares against STALE emails and matches. And the policy's `no usable switch
    target` is a NoneDecision carrying no notification, on a log line the
    heartbeat's `provider=(claude|codex)` grep reads as a healthy daemon.

    Unlike the Codex counterpart, an EMPTY snapshot is the loudest case here
    rather than an exemption: `cswap list --json` answering correctly with zero
    accounts is the 2026-08-05 incident — a paid account removed and unnoticed
    for eight days — generalised to all of them.
    """
    if not config.get("unusableFleetNotify", True):
        return
    threshold = _cfg_num(config, "invisibleThresholdSeconds", 300)
    stale_max = observation_freshness_seconds(runtime_config or {}, "claude")
    tracked = state.setdefault("claudeFleetUnusable", {})
    walled_slots = _claude_walled_slots(config, state, now)
    unwalled_accounts = [
        account for account in snapshot.accounts
        if account.account_id not in walled_slots
        and _stored_claude_roster_account(config, state, account.account_id)
        is None
    ]

    if snapshot.accounts and not unwalled_accounts:
        tracked.clear()
        resolve_incident(
            state, "claude", "fleet", "fleet-unusable", now, log,
            notifications_enabled, control_lock=control_lock,
            detail="only stored lane accounts remain",
        )
        return

    usable = [
        account for account in unwalled_accounts
        if account.error is None
        and account.windows
        and account.reset_evidence_complete
        and account.observed_at is not None
        and now - account.observed_at <= stale_max
    ]
    if usable:
        tracked.clear()
        resolve_incident(
            state, "claude", "fleet", "fleet-unusable", now, log,
            notifications_enabled, control_lock=control_lock,
        )
        return

    if unwalled_accounts and all(
        _http_429_error(account.error) or _http_429_error(account.probe_error)
        for account in unwalled_accounts
    ):
        return

    since = float(tracked.get("since") or now)
    tracked["since"] = since
    if now - since < threshold:
        return
    if not snapshot.accounts:
        detail = "cswap returned no accounts at all — check `cswap list`"
    else:
        detail = "; ".join(sorted({
            (a.error or "no usage reading") for a in unwalled_accounts
        }))
    adopt_legacy_open_incident(
        state, "claude", "fleet", "fleet-unusable", _incident_class(detail),
        tracked.get("notifiedAt"),
    )
    iid = open_incident(
        state, "claude", "fleet", "fleet-unusable", _incident_class(detail),
        "rotation stopped for %dmin: %s" % (int((now - since) / 60), detail[:120]),
        "cswap list --json", None, now, log, notifications_enabled, control_lock=control_lock,
    )
    incident = (state.get("incidents") or {}).get(iid) or {}
    tracked["attemptedAt"] = incident.get("attemptedAt", now)
    if incident.get("openSent"):
        tracked["notifiedAt"] = now


def _codex_home_admissibility_reasons(
    config: Dict[str, Any], state: Dict[str, Any], snapshot: ProviderSnapshot,
    now: float, runtime_config: Optional[Dict[str, Any]] = None,
) -> Dict[str, str]:
    """Return one stable, actionable admission reason per configured home."""

    configured = resolve_codex_homes(config)
    by_home = {account.account_id: account for account in snapshot.accounts}
    provider_state = policy_state((state.get("providers") or {}).get("codex", {}))
    auth_dead = provider_state.auth_dead_accounts.get("codex", {})
    auth_dead = auth_dead if isinstance(auth_dead, dict) else {}
    plan_verdicts = state.get("planVerdicts") or {}
    plan_verdicts = plan_verdicts if isinstance(plan_verdicts, dict) else {}
    config_value = policy_config(config, runtime_config, "codex")
    if not any(
        window.kind == WindowKind.FIVE_HOUR
        for account in snapshot.accounts for window in account.windows
    ):
        config_value = dataclasses.replace(config_value, require_five_hour=False)
    reasons: Dict[str, str] = {}

    for home in configured:
        account = by_home.get(home)
        plan = plan_verdicts.get("codex|%s" % home)
        latch = provider_state.exhausted.get(home)
        if auth_dead.get(home):
            reason = "auth-dead"
        elif isinstance(plan, dict) and plan.get("verdict") == PLAN_DOWNGRADED:
            reason = "plan-unusable"
        elif isinstance(latch, dict) and not codex_exhaustion_latch_clear_proven(
            latch, account, config_value, now,
        ):
            reason = (
                "exhausted" if codex_exhaustion_latch_active(
                    latch, account, config_value, now
                ) else "latched-unproven"
            )
        elif account is None:
            reason = "missing-observation"
        elif account.limit_observed or (
            snapshot.hard_limit_observed and home == snapshot.active_account_id
        ):
            reason = "walled"
        elif account.probe_allowed is False:
            reason = "provider-disallowed"
        elif account.error is not None:
            reason = "error:%s" % re.sub(
                r"[^a-z0-9-]+", "-", account.error.lower()
            ).strip("-")[:48]
        elif not account.windows:
            reason = "no-usage"
        elif any(
            window.used_percent >= 100.0
            and not window.name.startswith("scoped:")
            for window in account.windows
        ):
            reason = "100%"
        elif not has_fresh_usage_evidence(account, config_value, now):
            reason = "stale"
        else:
            evaluation = evaluate_account(account, config_value, now)
            reason = "admissible" if codex_home_is_fresh_healthy(
                snapshot, evaluation, provider_state, config_value, now
            ) else "unhealthy"
        reasons[home] = reason
    return reasons


def _format_codex_home_reasons(reasons: Dict[str, str]) -> str:
    return "homes=[%s]" % ",".join(
        "%s=%s" % (home, reason) for home, reason in reasons.items()
    )


def _codex_fleet_unusable_evidence(
    config: Dict[str, Any], state: Dict[str, Any], snapshot: ProviderSnapshot,
    now: Optional[float] = None,
    runtime_config: Optional[Dict[str, Any]] = None,
) -> Dict[str, str]:
    """Return affirmative, per-home evidence that a Codex fleet cannot serve.

    A missing collector entry is UNKNOWN, not capacity evidence.  In particular,
    state can survive a daemon restart while its usage cache has not yet been
    rebuilt; opening a fleet incident from that gap would falsely report every
    paid home as unusable.  The fleet alarm therefore requires one affirmative
    reason for *each configured home*.
    """
    reasons = _codex_home_admissibility_reasons(
        config, state, snapshot,
        time.time() if now is None else float(now), runtime_config,
    )
    affirmative = {
        "auth-dead", "plan-unusable", "exhausted", "latched-unproven", "walled",
        "provider-disallowed", "100%",
    }
    return {
        home: reason for home, reason in reasons.items()
        if reason in affirmative
    }


def scan_unusable_codex_fleet(
    config: Dict[str, Any],
    state: Dict[str, Any],
    snapshot: ProviderSnapshot,
    now: float,
    log: Log,
    notifications_enabled: bool = True, control_lock: Optional[ControlLock] = None,
    runtime_config: Optional[Dict[str, Any]] = None,
) -> None:
    """Alert when NO Codex account can serve — whatever the reason.

    Claude has had this alarm since the beginning (`scan_invisible_claude_accounts`).
    Codex only ever had `scan_dead_codex_auth`, which matches on auth PHRASING, so
    every other way a collector can fail left the whole fleet dark in total
    silence: an HTTP 500 or a Cloudflare 429 from the usage endpoint, a socket
    timeout, Wi-Fi down, or the API changing shape so no window is returned. The
    policy then emits `no usable switch target` — a NoneDecision, which carries no
    notification and which the heartbeat's `provider=(claude|codex)` grep reads as
    a healthy, deciding daemon.

    Alarming on the FLEET rather than per account is deliberate: with two or three
    homes, "one is dark" is already covered by the dead-auth scan and by the
    heartbeat's login check, while "nothing can serve" is the state that actually
    stops work and the one nothing else reports.
    """
    threshold = _cfg_num(config, "invisibleThresholdSeconds", 300)
    tracked = state.setdefault("codexUnusable", {})
    counters = state.setdefault("operationalCounters", {})

    configured = resolve_codex_homes(config)
    reasons = _codex_home_admissibility_reasons(
        config, state, snapshot, now, runtime_config,
    )
    admissible_count = sum(reason == "admissible" for reason in reasons.values())
    counters["codex_homes_admissible_now"] = admissible_count
    if admissible_count or not configured:
        tracked.clear()          # recovered, or nothing configured to judge
        resolve_incident(
            state, "codex", "fleet", "fleet-unusable", now, log,
            notifications_enabled, control_lock=control_lock,
        )
        return

    counters["codex_fleet_unusable_ticks"] = int(
        counters.get("codex_fleet_unusable_ticks", 0)
    ) + 1
    if not config.get("unusableFleetNotify", True):
        return
    evidence = _codex_fleet_unusable_evidence(
        config, state, snapshot, now, runtime_config,
    )

    # Unknown/missing homes, including an empty cache after restart, are not
    # evidence that they cannot serve.  Keep a pre-existing incident unchanged
    # until either a usable reading resolves it or every home is affirmatively
    # shown unusable.
    if len(evidence) != len(configured):
        return

    since = float(tracked.get("since") or now)
    tracked["since"] = since
    if now - since < threshold:
        return
    message = (
        "NO USABLE CODEX ACCOUNT for %d min — rotation has stopped. %s"
        % (int((now - since) / 60), _format_codex_home_reasons(reasons))
    )
    log.write("UNUSABLE CODEX FLEET: %s" % message, "WARN")
    iid = open_incident(
        state, "codex", "fleet", "fleet-unusable", _incident_class(message), message,
        "subswitchctl codex-rotate", None, now, log, notifications_enabled,
        control_lock=control_lock,
    )
    incident = (state.get("incidents") or {}).get(iid) or {}
    tracked["attemptedAt"] = incident.get("attemptedAt", now)
    if incident.get("openSent"):
        tracked["notifiedAt"] = now


CODEX_KEEPALIVE_RUNNER_TIMEOUT = 120.0
CODEX_REFRESH_PENDING_MAX_SECONDS = CODEX_KEEPALIVE_RUNNER_TIMEOUT + 60.0


def _codex_keepalive_runner() -> Path:
    """Use the installed keepalive only when the checkout copy is absent."""

    runner = REPO_DIR / "bin" / "codex-keepalive.sh"
    if not runner.exists():
        runner = Path.home() / ".local" / "bin" / "codex-keepalive.sh"
    return runner


def _codex_401(error: Any) -> bool:
    return bool(re.search(r"(?:auth:)?http_status=401|\\bHTTP(?:\\s+Error)?\\s+401\\b|auth-401", str(error or ""), re.I))


def _codex_refresh_identity(home: str) -> str:
    """Return a token-free identity for one observed 401 episode."""

    _payload, digest = _codex_auth_snapshot(home)
    return str(digest or "")


def _codex_home_has_refresh_token(home: str) -> bool:
    tokens, failure = _credential_file_tokens(Path(home) / "auth.json", "codex")
    return bool(failure is None and isinstance(tokens, dict) and tokens.get("refresh_token"))


def _codex_refresh_is_pending(record: Any, now: float) -> bool:
    if not isinstance(record, dict) or record.get("status") not in ("reserved", "requested"):
        return False
    requested_at = number(record.get("requestedAt"))
    return requested_at is not None and abs(float(now) - requested_at) <= CODEX_REFRESH_PENDING_MAX_SECONDS


def refresh_codex_401_accounts(
    snapshot: ProviderSnapshot, state: Dict[str, Any], now: float, log: Optional[Log] = None,
) -> ProviderSnapshot:
    """Refresh a refreshable Codex home once before its first 401 becomes auth-dead.

    The per-home reservation is deliberately durable and token-free.  A bounded
    runner either completes this tick or leaves a record that is reclaimed after
    the same timeout-plus-one-poll window used by Claude's expiry refreshes.
    """

    refreshes = state.setdefault("codexKeepaliveRefreshes", {})
    if not isinstance(refreshes, dict):
        refreshes = {}
        state["codexKeepaliveRefreshes"] = refreshes
    succeeded = set()
    failed = set()
    for account in snapshot.accounts:
        home = str(account.account_id)
        if not _codex_401(account.error) or not _codex_home_has_refresh_token(home):
            continue
        episode = _codex_refresh_identity(home)
        if not episode:
            continue
        current = refreshes.get(home)
        if (
            isinstance(current, dict)
            and current.get("episode") == episode
            and _codex_refresh_is_pending(current, now)
        ):
            continue
        if isinstance(current, dict) and current.get("episode") == episode \
                and current.get("status") == "succeeded":
            succeeded.add(home)
            continue
        if isinstance(current, dict) and _codex_refresh_is_pending(current, now):
            continue
        if isinstance(current, dict) and current.get("status") == "requested":
            current["status"] = "orphaned"
            current["orphanedAt"] = float(now)
            _increment_operational_counter(state, "codex_401_refresh_orphaned")
        record = {
            "episode": episode, "requestedAt": float(now),
            "reason": "http-401", "status": "reserved",
        }
        refreshes[home] = record
        # Reservation before launch means a daemon crash can never turn one
        # expired access token into a refresh stampede on restart.
        record["status"] = "requested"
        code, _stdout, stderr = run_command(
            [str(_codex_keepalive_runner()), home],
            timeout=CODEX_KEEPALIVE_RUNNER_TIMEOUT,
        )
        record["status"] = "succeeded" if code == 0 else "failed"
        record["exitCode"] = int(code)
        record["completedAt"] = float(time.time())
        if code == 0:
            succeeded.add(home)
            _CODEX_AUTH_EPISODE.pop(home, None)
            _increment_operational_counter(state, "codex_401_refreshes")
            if log is not None:
                log.write("Codex HTTP 401 refresh succeeded home=%s" % home)
        else:
            failed.add(home)
            if log is not None:
                log.write(
                    "Codex HTTP 401 refresh failed home=%s rc=%s error=%s"
                    % (home, code, stderr.strip()), "WARN",
                )
    if not succeeded and not failed:
        return snapshot
    return dataclasses.replace(
        snapshot,
        accounts=tuple(
            dataclasses.replace(account, error=None, probe_error="codex-refresh-succeeded")
            if account.account_id in succeeded else dataclasses.replace(
                account, error="auth-401", probe_error="auth-401",
            ) if account.account_id in failed else account
            for account in snapshot.accounts
        ),
    )


def scan_dead_codex_auth(
    config: Dict[str, Any],
    state: Dict[str, Any],
    snapshot: ProviderSnapshot,
    now: float,
    log: Log,
    notifications_enabled: bool = True, control_lock: Optional[ControlLock] = None,
) -> None:
    """OPEN once when a Codex login dies and RESOLVE once when it recovers."""
    if not config.get("deadAuthNotify", True):
        return
    tracked = state["deadAuth"]
    relogin = str(REPO_DIR / "bin" / "codex-relogin.sh")
    live_homes = set(resolve_codex_homes(config))
    backoffs = state.get("codexBackoff") or {}
    policy_auth_dead = policy_state(
        state.get("providers", {}).get("codex", {})
    ).auth_dead_accounts.get("codex", {})
    for account in snapshot.accounts:
        home = account.account_id
        error_text = account.error or ""
        if _http_429_error(account.error) or _http_429_error(account.probe_error):
            # Provider pressure proves neither death nor recovery. Preserve an
            # existing incident unchanged until an account-authenticated read.
            continue
        dead = bool(account.error) and bool(DEAD_AUTH_RE.search(error_text))
        # Exact 401/invalid_grant errors are confirmed immediately. The bounded
        # persistence fallback remains only for equivalent 401-shaped provider
        # wording; generic 403/forbidden responses never enter this path.
        if not dead and AUTH_SHAPED_RE.search(error_text):
            record = backoffs.get(home) or {}
            try:
                failures = int(record.get("failures", 0))
            except (TypeError, ValueError):
                failures = 0
            dead = failures >= DEAD_AUTH_MIN_FAILURES
        if dead:
            # RE-ALERT, do not latch. Alerting once and going quiet is what let
            # .codex-3 sit dead for two days: the message fired correctly on
            # 2026-08-15 08:01 and was never repeated, so it scrolled away in a
            # feed of other alerts. Nothing here can self-heal — an interactive
            # login is required — so the reminder must persist until it does.
            message = (
                "codex %s login is DEAD (%s). Fix: %s %s"
                % (os.path.basename(home), (account.error or "")[:60], relogin, home)
            )
            log.write("DEAD CODEX AUTH: %s" % message, "WARN")
            iid = open_incident(
                state, "codex", home, "auth-dead", "auth-dead", message,
                "%s %s" % (relogin, home), None, now, log, notifications_enabled,
                control_lock=control_lock,
            )
            incident = (state.get("incidents") or {}).get(iid) or {}
            tracked[home] = {
                "at": incident.get("notifiedAt"),
                "tried": incident.get("attemptedAt", now),
            }
        elif (
            account.error is None and account.windows
            and home not in policy_auth_dead
        ):
            # Home is healthy again — allow a future death to re-notify.
            tracked.pop(home, None)
            resolve_incident(
                state, "codex", home, "auth-dead", now, log, notifications_enabled,
                control_lock=control_lock,
            )
    # Forget homes that no longer exist in config.
    for home in list(tracked):
        if home not in live_homes:
            tracked.pop(home, None)


ROLLOUT_ID_RE = re.compile(
    r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{12})\.jsonl$"
)


def _inventory_row(
    inventory: Dict[str, Dict[str, Any]], pid: str,
) -> Dict[str, Any]:
    """Return one normalized injected process row without host inspection."""

    row = inventory.get(pid) or inventory.get(str(pid)) or {}
    return row if isinstance(row, dict) else {}


def _pane_process_tree(
    pane_pid: str, inventory: Optional[Dict[str, Dict[str, Any]]] = None,
) -> List[str]:
    """Read a bounded pane process tree from inventory or Linux's procfs."""

    if inventory is not None:
        pids, frontier = [pane_pid], [pane_pid]
        for _ in range(3):
            parents = set(frontier)
            children = [
                str(raw_pid)
                for raw_pid, row in inventory.items()
                if isinstance(row, dict)
                and str(row.get("parent") or "") in parents
                and str(raw_pid).isdigit()
            ]
            if not children:
                break
            pids.extend(children)
            frontier = children
        return pids

    pids, frontier = [pane_pid], [pane_pid]
    for _ in range(3):
        children: List[str] = []
        for pid in frontier:
            try:
                text = (Path("/proc") / pid / "task" / pid / "children").read_text()
            except OSError:
                continue
            children.extend(child for child in text.split() if child.isdigit())
        if not children:
            break
        pids.extend(children)
        frontier = children
    return pids


def _proc_start_epoch(pid: str, now: float) -> Optional[float]:
    """Best-effort process start time from /proc, never a platform ps format."""
    try:
        fields = (Path("/proc") / pid / "stat").read_text().split()
        start_ticks = float(fields[21])
        boot_line = next(line for line in Path("/proc/stat").read_text().splitlines()
                         if line.startswith("btime "))
        boot = float(boot_line.split()[1])
        return boot + start_ticks / os.sysconf("SC_CLK_TCK")
    except (OSError, IndexError, StopIteration, ValueError):
        return None


def first_jsonl_event_timestamp(path: Path) -> Optional[float]:
    """Read immutable creation evidence from the first rollout event."""
    try:
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                event = json.loads(line)
                if not isinstance(event, dict):
                    return None
                for key in ("timestamp", "created_at", "createdAt"):
                    value = event.get(key)
                    if isinstance(value, (int, float)):
                        return float(value)
                    if isinstance(value, str):
                        return iso_epoch(value)
                return None
    except (OSError, ValueError):
        return None
    return None


def pane_codex_session(
    pane_pid: str, now: float,
    inventory: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Optional[str]:
    """Find a unique rollout using open files, then first-event timestamps."""
    pids = _pane_process_tree(pane_pid, inventory)
    if inventory is None:
        for pid in pids:
            try:
                descriptors = (Path("/proc") / pid / "fd").iterdir()
                for descriptor in descriptors:
                    try:
                        target = os.readlink(descriptor)
                    except OSError:
                        continue
                    found = ROLLOUT_ID_RE.search(target)
                    if found:
                        return found.group(1)
            except OSError:
                continue
        starts = [epoch for epoch in (_proc_start_epoch(pid, now) for pid in pids) if epoch]
    else:
        starts = [
            now - float(row["age_seconds"])
            for pid in pids
            for row in (_inventory_row(inventory, pid),)
            if isinstance(row.get("age_seconds"), (int, float))
        ]
    if not starts:
        return None
    candidates: List[Tuple[str, float]] = []
    root = Path.home() / ".codex" / "sessions"
    for offset in (0, 86400):
        moment = datetime.fromtimestamp(now - offset)
        directory = root / moment.strftime("%Y") / moment.strftime("%m") / moment.strftime("%d")
        for rollout in directory.glob("rollout-*.jsonl") if directory.is_dir() else ():
            found = ROLLOUT_ID_RE.search(rollout.name)
            timestamp = first_jsonl_event_timestamp(rollout)
            if found and timestamp is not None:
                candidates.append((found.group(1), timestamp))
    return match_rollout_by_birth(candidates, max(starts))


def _inventory_process_start_time(
    pid: str, inventory: Optional[Dict[str, Dict[str, Any]]],
) -> Any:
    if inventory is None or not pid:
        return None
    row = inventory.get(pid) or inventory.get(str(pid))
    return row.get("start_time") if isinstance(row, dict) else None


def scan_codex_panes(
    state: Dict[str, Any], now: float, log: Log,
    inventory_source: Optional[Callable[[], Dict[str, Dict[str, Any]]]] = None,
    config: Optional[Dict[str, Any]] = None,
    pane_inventory: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, str]]:
    code, stdout, stderr = run_command(
        tmux_argv_scan_codex_panes(), timeout=10,
    )
    if code != 0:
        normal_no_server = (
            "no server running",
            "failed to connect",
            "error connecting to",
        )
        if any(marker in stderr.lower() for marker in normal_no_server):
            state["panes"].clear()
        else:
            log.write("tmux pane scan skipped: %s" % stderr.strip(), "WARN")
        return []
    inventory = inventory_source() if inventory_source is not None else {}
    signatures = _configured_signatures(
        config, "limitSignatures", DEFAULT_CODEX_LIMIT_SIGNATURES
    )
    resume_mode = _resume_mode(config or {})
    resume_subject = _resume_subject(config)
    hits: List[Dict[str, str]] = []
    seen = set()
    for line in stdout.splitlines():
        parts = line.split("\t", 4)
        # codex 0.144.4+ processes report the raw binary name, truncated by
        # tmux (e.g. "codex-aarch64-a" for codex-aarch64-apple-darwin), so an
        # exact match on "codex" misses real sessions.
        if len(parts) not in (4, 5) or not parts[1].startswith("codex"):
            continue
        pane = parts[0]
        session = parts[4] if len(parts) == 5 and parts[4] else pane
        if resume_subject and not _resume_subject_matches(
            {"pane": pane, "session": session}, resume_subject,
        ):
            continue
        pane_pid = parts[2]
        try:
            history_size = int(parts[3])
        except ValueError:
            history_size = 0
        seen.add(pane)
        capture_code, capture, capture_error = run_command(
            tmux_argv_capture_codex_pane(pane), timeout=10,
        )
        if capture_code != 0:
            log.write("tmux capture failed pane=%s error=%s" % (pane, capture_error.strip()), "WARN")
            continue
        session_id = (
            pane_codex_session(pane_pid, now, inventory)
            if inventory is not None else pane_codex_session(pane_pid, now)
        )
        home = (
            _pane_codex_home(pane_pid, inventory) or ""
            if inventory is not None else _pane_codex_home(pane_pid) or ""
        )
        agent_pid = _pane_agent_pid(pane_pid, "codex", inventory) or ""
        base_hit: Dict[str, Any] = {
            "pane": pane,
            "session": session,
            "sessionId": session_id or "",
            "home": home,
            "agentPid": agent_pid,
            "agentStartedAt": _inventory_process_start_time(agent_pid, inventory),
            "screenCapture": capture,
        }
        if pane_inventory is not None:
            pane_inventory.append(dict(base_hit))
        fingerprint = pane_message_offset(capture, history_size, signatures, pane)
        pane_state = state["panes"].setdefault(pane, {})
        if fingerprint is None:
            pane_state.pop("messageFingerprint", None)
            pane_state.pop("messageFingerprintMode", None)
            continue
        # Mark the message seen at scan time: one usage-limit message yields
        # exactly one hard-limit signal + resume attempt, no matter how long
        # it lingers in the pane scrollback (prevents pointer ping-pong).
        if not _record_mode_fingerprint(pane_state, fingerprint, resume_mode):
            continue
        if session_id is None:
            log.write(
                "usage-limit pane %s: could not pin its codex session id; refusing auto-resume"
                % pane,
                "ERROR",
            )
        hits.append({**base_hit, "fingerprint": fingerprint})
    if not resume_subject:
        for pane in list(state["panes"]):
            if pane not in seen:
                del state["panes"][pane]
    return hits


def _proc_codex_home(pid: str) -> Optional[str]:
    """Read one Codex process's home from Linux procfs after verifying its name."""
    try:
        comm = (Path("/proc") / pid / "comm").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if "codex" not in comm.rsplit("/", 1)[-1].lower():
        return None
    try:
        entries = (Path("/proc") / pid / "environ").read_bytes().split(b"\0")
    except OSError:
        return None
    for entry in entries:
        if entry.startswith(b"CODEX_HOME="):
            return str(Path(entry.split(b"=", 1)[1].decode("utf-8", "surrogateescape")).expanduser().resolve())
    return str((Path.home() / ".codex").resolve())


def _pane_codex_home(
    pane_pid: str, inventory: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Optional[str]:
    """The CODEX_HOME the codex process inside a pane runs under (its account).

    A walled session's usage-limit message is that account's — not the current
    pointer's. Attributing the hit to its own home lets the tick avoid
    force-switching an unrelated, healthy active account.

    The actual codex CHILD is identified from ``/proc/<pid>/comm`` and only
    then is its NUL-delimited environment inspected. This avoids platform-
    specific ``ps`` parsing and avoids matching a shell ancestor merely because
    it inherited ``CODEX_HOME``.
    """
    for pid in _pane_process_tree(pane_pid, inventory):
        if inventory is None:
            home = _proc_codex_home(pid)
        else:
            row = _inventory_row(inventory, pid)
            argv = row.get("argv") or []
            if isinstance(argv, str):
                argv = [argv]
            if not isinstance(argv, (list, tuple)):
                argv = []
            executable = str(row.get("executable") or (argv[0] if argv else ""))
            if "codex" not in Path(executable).name.lower():
                home = None
            else:
                environment = row.get("environment") or []
                if isinstance(environment, str):
                    environment = [environment]
                configured = next(
                    (
                        str(item).split("=", 1)[1]
                        for item in environment
                        if str(item).startswith("CODEX_HOME=")
                    ),
                    "",
                )
                home = str(Path(configured or "~/.codex").expanduser().resolve())
        if home is not None:
            return home
    return None


def scan_walled_codex_processes(
    config: Dict[str, Any],
    state: Dict[str, Any],
    snapshot: ProviderSnapshot,
    result: PolicyResult,
    now: float,
    log: Log,
    notifications_enabled: bool = True, control_lock: Optional[ControlLock] = None,
    inventory_source: Optional[Callable[[], Dict[str, Dict[str, Any]]]] = None,
) -> None:
    """Warn once for each long-running TUI whose account is hard-walled."""

    tracked = state["walledPids"]
    processes: Dict[str, Dict[str, Any]] = {}
    existing_pids = set()
    if inventory_source is not None:
        # Tests inject the complete process inventory.  Do not supplement it
        # with a /proc or ps read: an injected inventory is the scan's sole
        # source of PID discovery.
        inventory = inventory_source() or {}
        existing_pids = {
            str(raw_pid) for raw_pid, raw_row in inventory.items()
            if str(raw_pid).isdigit() and isinstance(raw_row, dict)
        }
        for raw_pid, raw_row in inventory.items():
            pid = str(raw_pid)
            if not pid.isdigit():
                continue
            row = raw_row if isinstance(raw_row, dict) else {}
            argv = row.get("argv") or []
            if isinstance(argv, str):
                argv = [argv]
            elif not isinstance(argv, (list, tuple)):
                argv = []
            executable = str(row.get("executable") or (argv[0] if argv else ""))
            command = row.get("command")
            if not isinstance(command, str):
                command = " ".join(shlex.quote(str(part)) for part in argv)
            if not (
                row.get("codex")
                or "codex" in Path(executable).name.lower()
                or "codex" in Path(command.split(None, 1)[0]).name.lower()
            ):
                continue
            environment = row.get("environment") or []
            if isinstance(environment, str):
                environment = [environment]
            home = row.get("codex_home") or row.get("home")
            if not home:
                home = next(
                    (
                        str(item).split("=", 1)[1]
                        for item in environment
                        if str(item).startswith("CODEX_HOME=")
                    ),
                    str(Path.home() / ".codex"),
                )
            try:
                home = str(Path(str(home)).expanduser().resolve())
            except (OSError, RuntimeError, ValueError):
                home = str(home)
            processes[pid] = {
                "command": command,
                "home": home,
                "age_seconds": number(row.get("age_seconds")),
            }
    elif sys.platform.startswith("linux"):
        try:
            proc_entries = list(Path("/proc").iterdir())
        except OSError as error:
            log.write("Codex process scan skipped: %s" % error, "WARN")
            return
        existing_pids = {entry.name for entry in proc_entries if entry.name.isdigit()}
        for entry in proc_entries:
            if not entry.name.isdigit():
                continue
            home = _proc_codex_home(entry.name)
            if home is None:
                continue
            try:
                command = (Path("/proc") / entry.name / "cmdline").read_bytes().replace(
                    b"\0", b" "
                ).decode("utf-8", "replace")
            except OSError as command_error:
                log.write(
                    "Codex process inspect failed pid=%s error=%s"
                    % (entry.name, command_error),
                    "WARN",
                )
                continue
            start_epoch = _proc_start_epoch(entry.name, now)
            processes[entry.name] = {
                "command": command,
                "home": home,
                "age_seconds": None if start_epoch is None else now - start_epoch,
            }
    elif sys.platform == "darwin":
        code, stdout, stderr = run_command(["pgrep", "-x", "codex"], timeout=5)
        if code not in (0, 1):
            log.write("Codex process scan skipped: %s" % stderr.strip(), "WARN")
            return
        for pid in (item for item in stdout.split() if item.isdigit()):
            code, output, _ = run_command(
                ["ps", "eww", "-o", "etimes=,command=", "-p", pid], timeout=5
            )
            if code != 0 or not output.strip():
                continue
            fields = output.strip().split(None, 1)
            if len(fields) != 2:
                continue
            age_seconds = number(fields[0])
            command = fields[1]
            home_match = re.search(r"(?:^|\s)CODEX_HOME=([^\s]+)", command)
            home = home_match.group(1) if home_match else str(Path.home() / ".codex")
            try:
                home = str(Path(home).expanduser().resolve())
            except (OSError, RuntimeError, ValueError):
                pass
            processes[pid] = {
                "command": command,
                "home": home,
                "age_seconds": age_seconds,
            }
        existing_pids = set(processes)

    live_pids = set(processes)
    # A walled incident belongs to ONE Codex process. The pid disappearing and
    # the pid being reused by something that is not Codex are both "that
    # process is gone"; only a still-live Codex pid keeps the incident open.
    for pid in list(tracked):
        if pid not in live_pids:
            del tracked[pid]
            resolve_incident(
                state, "codex", pid, "walled-process", now, log,
                notifications_enabled=False, control_lock=control_lock,
                detail=(
                    "process identity changed"
                    if pid in existing_pids else "process exited"
                ),
            )
    for incident in list((state.get("incidents") or {}).values()):
        if not isinstance(incident, dict):
            continue
        pid = str(incident.get("subject") or "")
        if (
            incident.get("provider") == "codex"
            and incident.get("kind") == "walled-process"
            and incident.get("status") == "open"
            and pid.isdigit()
            and pid not in live_pids
        ):
            resolve_incident(
                state, "codex", pid, "walled-process", now, log,
                notifications_enabled=False, control_lock=control_lock,
                detail=(
                    "process identity changed"
                    if pid in existing_pids else "process exited"
                ),
            )

    evaluations = {account.account_id: account for account in result.accounts}
    for pid in sorted(live_pids, key=int):
        process = processes[pid]
        command = str(process["command"])
        if CODEX_EXEC_RE.search(command):
            continue
        home = str(process["home"])
        tracked_entry = tracked.get(pid)
        # The wall is a property of the HOME, judged by the one shared
        # admission predicate. A home that became admissible again ends the
        # incident even while its pid keeps running.
        admitted = select_codex_target(
            snapshot,
            result.accounts,
            result.next_state,
            policy_config(config, None, "codex"),
            now,
            preferred=home,
            include_active=True,
        )
        home_admissible = bool(
            admitted is not None and admitted.account_id == home
        )
        if isinstance(tracked_entry, dict) and tracked_entry.get("home") == home:
            if home_admissible:
                del tracked[pid]
                resolve_incident(
                    state, "codex", pid, "walled-process", now, log,
                    notifications_enabled=False, control_lock=control_lock,
                    detail="home admissible again",
                )
            continue
        if tracked_entry is not None and not isinstance(tracked_entry, dict):
            try:
                opened_at = float(tracked_entry)
            except (TypeError, ValueError):
                opened_at = now
            tracked[pid] = {"home": home, "openedAt": opened_at}
            continue
        if isinstance(tracked_entry, dict):
            del tracked[pid]
            resolve_incident(
                state, "codex", pid, "walled-process", now, log,
                notifications_enabled=False, control_lock=control_lock,
                detail="process identity changed",
            )
        if home_admissible:
            resolve_incident(
                state, "codex", pid, "walled-process", now, log,
                notifications_enabled=False, control_lock=control_lock,
                detail="home admissible again",
            )
            continue
        if not config.get("walledProcessNotify", True):
            continue
        evaluation = evaluations.get(home)
        observed_hard_limit = snapshot.hard_limit_observed and home == snapshot.active_account_id
        if evaluation is None or not (evaluation.hard_limit or observed_hard_limit):
            continue
        age_seconds = number(process.get("age_seconds"))
        if age_seconds is None or age_seconds <= 300.0:
            continue
        message = (
            "codex session pid %s (home %s) is on a walled account — "
            "restart it on a fresh account"
        ) % (pid, home)
        tracked[pid] = {"home": home, "openedAt": now}
        log.write("WALLED CODEX PROCESS: %s" % message, "WARN")
        open_incident(
            state, "codex", pid, "walled-process", "walled", message,
            "restart codex session pid %s" % pid, None, now, log,
            notifications_enabled, control_lock=control_lock,
        )


def _codex_pane_resume_ready(
    hit: Dict[str, Any],
    pane_state: Dict[str, Any],
    state: Dict[str, Any],
    now: float,
    log: Log,
    inventory: Optional[Dict[str, Dict[str, Any]]] = None,
) -> bool:
    """Fail closed unless a Codex pane is visibly idle with no child."""

    capture_lines = str(hit.get("screenCapture") or "").splitlines()
    lines = capture_lines[-15:]
    nonempty = [line for line in lines if line.strip()]
    visible_idle = bool(
        nonempty and PANE_IDLE_PROMPT_RE.fullmatch(nonempty[-1])
    )
    visible_busy = bool(PANE_BUSY_RE.search("\n".join(lines)))
    agent_pid = str(
        hit.get("claudePid") or hit.get("agentPid")
        or (hit.get("pids") or [""])[0] or ""
    )
    child_pids = _direct_child_pids(agent_pid, inventory) if agent_pid else []
    ready = visible_idle and not visible_busy and not child_pids
    if ready:
        pane_state.pop("deferredBusyAt", None)
        pane_state.pop("deferredBusyWarned", None)
        pane_state.pop("pendingBusy", None)
        return True

    _increment_operational_counter(state, "panes_deferred_busy")
    first = float(pane_state.setdefault("deferredBusyAt", now))
    pane_state["pendingBusy"] = True
    log.write(
        "%s pane %s pending (busy): idle=%s backgroundPending=%s childPids=%s"
        % (
            "Codex", hit.get("pane") or "?", visible_idle, False,
            ",".join(child_pids) or "none",
        ),
        "INFO",
    )
    if (
        hit.get("authDead")
        and now - first > 1800.0
        and not pane_state.get("deferredBusyWarned")
    ):
        pane_state["deferredBusyWarned"] = True
        log.write(
            "%s pane %s busy for more than 30m on a dead home; left running"
            % ("Codex", hit.get("pane") or "?"),
            "WARN",
        )
    return False


def _resume_mode(config: Dict[str, Any]) -> str:
    watcher = config.get("watcher") if isinstance(config.get("watcher"), dict) else {}
    value = str(config.get("_resumeMode") or watcher.get("resumeMode") or "shadow").lower()
    return value if value in ("shadow", "enforce") else "shadow"


def _resume_subject(config: Optional[Dict[str, Any]]) -> str:
    return str((config or {}).get("_resumeSubject") or "").strip()


def _resume_subject_matches(hit: Dict[str, Any], subject: str) -> bool:
    requested = str(subject or "").strip()
    return bool(
        not requested
        or str(hit.get("pane") or "") == requested
        or str(hit.get("session") or "") == requested
    )


def _prepare_resume_mode_tick(
    state: Dict[str, Any], mode: str, log: Log,
) -> None:
    """Record hot-reloaded mode changes before pane scans requalify evidence."""

    runtime = state.setdefault("daemonRuntime", {})
    previous = str(runtime.get("resumeMode") or "").lower()
    runtime["resumeMode"] = mode
    if previous not in ("shadow", "enforce") or previous == mode:
        return
    fingerprints = sum(
        1 for pane_state in (state.get("panes") or {}).values()
        if isinstance(pane_state, dict)
        and pane_state.get("messageFingerprint")
        and pane_state.get("messageFingerprintMode") == previous
    )
    log.write(
        "resumeMode %s->%s: %d %s fingerprints requalified"
        % (previous, mode, fingerprints, previous)
    )


def _record_mode_fingerprint(
    pane_state: Dict[str, Any], fingerprint: str, mode: str,
) -> bool:
    """Consume a banner once per resume mode, including after hot reload."""

    previous_fingerprint = pane_state.get("messageFingerprint")
    previous_mode = pane_state.get("messageFingerprintMode")
    pane_state["messageFingerprint"] = fingerprint
    if previous_fingerprint != fingerprint:
        pane_state["messageFingerprintMode"] = mode
        return True
    if previous_mode not in ("shadow", "enforce"):
        pane_state["messageFingerprintMode"] = mode
        return False
    if previous_mode == mode:
        return False
    pane_state["messageFingerprintMode"] = mode
    return True


def _resume_guard_chain(parts: Sequence[str]) -> str:
    return ",".join(parts)


def _shadow_resume(
    state: Dict[str, Any], log: Log, action: str, hit: Dict[str, Any],
    uuid_value: str, old_home: str, target: str, guards: Sequence[str],
    blocked: bool = False,
) -> None:
    _increment_operational_counter(
        state,
        "resume_shadow_blocked_by_guard" if blocked else "resume_shadow_would_act",
    )
    log.write(
        "SHADOW resume: would %s pane=%s session=%s uuid=%s home=%s→%s guards=%s"
        % (
            action,
            hit.get("pane") or "?",
            hit.get("session") or hit.get("surface") or "?",
            uuid_value or "?",
            old_home or "?",
            target or "?",
            _resume_guard_chain(guards),
        )
    )


def _fresh_codex_pane_resume_ready(
    hit: Dict[str, Any], pane_state: Dict[str, Any],
    state: Dict[str, Any], now: float, log: Log,
    inventory_source: Callable[[], Dict[str, Dict[str, Any]]],
) -> bool:
    pane = str(hit.get("pane") or "")
    code, capture, error = run_command(
        tmux_argv_capture_pane(pane, -15), timeout=10
    )
    if code != 0:
        log.write(
            "%s pane %s pending: fresh capture failed: %s"
            % ("Codex", pane or "?", error.strip()),
            "WARN",
        )
        return False
    fresh_hit = dict(hit)
    fresh_hit["screenCapture"] = capture
    inventory = inventory_source()
    return _codex_pane_resume_ready(
        fresh_hit, pane_state, state, now, log, inventory
    )


def _resume_attempt_allowed(
    pane_state: Dict[str, Any], session_id: str, fingerprint: str, now: float,
) -> Tuple[bool, str]:
    attempts = pane_state.setdefault("resumeAttempts", {})
    if not isinstance(attempts, dict):
        attempts = {}
        pane_state["resumeAttempts"] = attempts
    entry = attempts.setdefault(session_id, {})
    if not isinstance(entry, dict):
        entry = {}
        attempts[session_id] = entry
    timestamps = [
        float(value) for value in (entry.get("timestamps") or [])
        if isinstance(value, (int, float)) and now - float(value) < 86400.0
    ]
    entry["timestamps"] = timestamps
    if pane_state.get("resumeAttemptFingerprint") == fingerprint:
        return False, "fingerprint-already-attempted"
    if timestamps and now - timestamps[-1] < 900.0:
        return False, "attempt-within-15m"
    if len(timestamps) >= 3:
        return False, "three-attempts-within-24h"
    return True, "attempt-budget-ok"


def _record_resume_attempt(
    pane_state: Dict[str, Any], session_id: str, fingerprint: str, now: float,
) -> None:
    entry = pane_state.setdefault("resumeAttempts", {}).setdefault(session_id, {})
    timestamps = list(entry.get("timestamps") or [])
    timestamps.append(float(now))
    entry.update({"timestamps": timestamps[-3:], "lastAttemptAt": float(now)})
    pane_state["resumeAttemptFingerprint"] = fingerprint


def _recent_owned_elsewhere_reservation(
    state: Dict[str, Any], session_id: str, fingerprint: str, now: float,
    minutes: float,
) -> Optional[Dict[str, Any]]:
    """Return a recent matching replacement claim made by another executor."""

    cutoff = float(now) - max(0.0, float(minutes)) * 60.0
    for reservation in (state.get("claudeReplacementReservations") or {}).values():
        if not isinstance(reservation, dict):
            continue
        started = number(
            reservation.get("replacementStartedAt")
            or reservation.get("reservedAt")
        )
        if (
            reservation.get("status") in ("reserved", "created")
            and str(reservation.get("sessionId") or "") == session_id
            and str(reservation.get("fingerprint") or "") == fingerprint
            and started is not None
            and float(started) >= cutoff
        ):
            return reservation
    return None


def _owned_elsewhere_reservation(
    state: Dict[str, Any], session_id: str, fingerprint: str,
) -> Optional[Dict[str, Any]]:
    """Return the daemon claim for this exact transcript/banner identity."""

    return next((
        reservation
        for reservation in (state.get("claudeReplacementReservations") or {}).values()
        if isinstance(reservation, dict)
        and reservation.get("status") in ("reserved", "created")
        and str(reservation.get("sessionId") or "") == session_id
        and str(reservation.get("fingerprint") or "") == fingerprint
    ), None)


def _recent_external_uuid_holder(
    holder_pids: Iterable[str], inventory: Dict[str, Dict[str, Any]],
    now: float, minutes: float,
) -> bool:
    """Recognize a recent same-UUID process created outside our reservation."""

    window = max(0.0, float(minutes)) * 60.0
    for pid in holder_pids:
        started = _inventory_process_start_time(str(pid), inventory)
        if started is None:
            continue
        age = float(now) - float(started)
        if 0.0 <= age <= window:
            return True
    return False


def _persist_resume_attempt(
    state: Dict[str, Any], store_name: str, pane: str, session_id: str,
    fingerprint: str, now: float,
    control_lock: Optional["ControlLock"] = None,
) -> None:
    """Durably reserve an attempt before the first pane mutation."""

    pane_store = state.setdefault(store_name, {})
    pane_state = pane_store.setdefault(pane, {})
    _record_resume_attempt(pane_state, session_id, fingerprint, now)
    handle = _acquire_persistence_lock(control_lock)
    try:
        persisted = merge_state(load_json(STATE_PATH, {}))
        persisted.setdefault(store_name, {})[pane] = dict(pane_state)
        persisted["updatedAt"] = max(
            float(persisted.get("updatedAt") or 0.0), float(now)
        )
        atomic_write(
            STATE_PATH, json.dumps(persisted, indent=2, sort_keys=True) + "\n"
        )
    finally:
        if handle is not None:
            release_control_lock(handle)


def _nudge_mode(config: Dict[str, Any], enforce: bool) -> str:
    watcher = config.get("watcher") if isinstance(config.get("watcher"), dict) else {}
    configured = str(watcher.get("nudgeMode") or "shadow").lower()
    return "enforce" if configured == "enforce" and enforce else "shadow"


def _nudge_identity(hit: Dict[str, Any], pane_state: Dict[str, Any]) -> str:
    return str(
        pane_state.get("registryUuid")
        or hit.get("sessionId")
        or hit.get("session")
        or ""
    )


def _nudge_reservation_key(identity: str, fingerprint: str) -> str:
    # The positional wall fingerprint remains the final-capture authority, but
    # scrollback growth must not create a second durable nudge for a session.
    del fingerprint
    material = json.dumps(
        [str(identity)], ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _migrate_legacy_nudge_reservations(
    state: Dict[str, Any], now: float,
) -> None:
    """Lift fold-55 pane-local claims into the durable identity ledger."""

    ledger = state.setdefault("claudeNudgeReservations", {})
    panes = state.get("claudePanes") or {}
    if not isinstance(ledger, dict) or not isinstance(panes, dict):
        return
    for pane, pane_state in panes.items():
        if not isinstance(pane_state, dict):
            continue
        identity = str(pane_state.get("nudgeIdentity") or "")
        fingerprint = str(pane_state.get("nudgeFingerprint") or "")
        if not identity or not fingerprint:
            continue
        key = _nudge_reservation_key(identity, fingerprint)
        ledger.setdefault(key, {
            "home": str(
                pane_state.get("boundHome")
                or pane_state.get("wallHome")
                or pane_state.get("wallRecoveryHome")
                or ""
            ),
            "identity": identity,
            "fingerprint": fingerprint,
            "pane": str(pane),
            "mode": str(pane_state.get("nudgeMode") or "shadow"),
            "reservedAt": float(
                number(pane_state.get("nudgeAttemptAt")) or now
            ),
            "status": str(pane_state.get("nudgeStatus") or "consumed"),
            "attempts": 1,
        })


def _nudge_reservation_exists(
    state: Dict[str, Any], identity: str, fingerprint: str,
    now: Optional[float] = None,
) -> bool:
    ledger = state.get("claudeNudgeReservations") or {}
    if not isinstance(ledger, dict):
        return False
    del fingerprint
    matching = [
        entry for entry in ledger.values()
        if isinstance(entry, dict)
        and str(entry.get("identity") or "") == identity
    ]
    if not matching:
        return False
    for entry in matching:
        if str(entry.get("status") or "") != "aborted-transient":
            return True
        attempts = int(number(entry.get("attempts")) or 1)
        outcome_at = number(entry.get("outcomeAt"))
        if attempts >= 2 or now is None or outcome_at is None or now <= outcome_at:
            return True
    return False


def _make_room_for_nudge_reservation(
    state: Dict[str, Any], home: str,
) -> bool:
    """Evict the oldest completed claim, never an in-flight reservation."""

    ledger = state.get("claudeNudgeReservations") or {}
    if not isinstance(ledger, dict):
        return False
    entries = [
        (str(key), entry)
        for key, entry in ledger.items()
        if isinstance(entry, dict) and str(entry.get("home") or "") == home
    ]
    if len(entries) < CLAUDE_NUDGE_RESERVATIONS_PER_HOME:
        return True
    completed = [
        (key, float(number(entry.get("reservedAt")) or 0.0))
        for key, entry in entries if entry.get("status") != "reserved"
    ]
    if not completed:
        return False
    completed.sort(key=lambda item: (item[1], item[0]))
    ledger.pop(completed[0][0], None)
    return True


def _persist_nudge_attempt(
    state: Dict[str, Any], pane: str, home: str, identity: str,
    fingerprint: str, session_id: str, mode: str, now: float,
    attempt_id: str, control_lock: Optional["ControlLock"],
) -> None:
    """Reserve an identity/banner nudge durably before tmux inspection."""

    pane_state = state.setdefault("claudePanes", {}).setdefault(pane, {})
    pane_state.update({
        "nudgeIdentity": identity,
        "nudgeFingerprint": fingerprint,
        "nudgeMode": mode,
        "nudgeAttemptAt": float(now),
        "nudgeAttemptId": attempt_id,
    })
    key = _nudge_reservation_key(identity, fingerprint)
    ledger = state.setdefault("claudeNudgeReservations", {})
    retry_attempts = [
        int(number(entry.get("attempts")) or 1)
        for entry in ledger.values()
        if isinstance(entry, dict)
        and str(entry.get("identity") or "") == identity
        and str(entry.get("status") or "") == "aborted-transient"
    ]
    attempts = max(retry_attempts, default=0) + 1
    for existing_key, entry in list(ledger.items()):
        if (
            isinstance(entry, dict)
            and str(entry.get("identity") or "") == identity
            and str(entry.get("status") or "") == "aborted-transient"
        ):
            ledger.pop(existing_key, None)
    ledger[key] = {
        "attemptId": attempt_id,
        "home": home,
        "identity": identity,
        "fingerprint": fingerprint,
        "sessionId": session_id,
        "pane": pane,
        "mode": mode,
        "reservedAt": float(now),
        "status": "shadow" if mode == "shadow" else "reserved",
        "attempts": attempts,
    }
    _prune_claude_nudge_reservations(state, now)
    handle = _acquire_persistence_lock(control_lock)
    try:
        persisted = merge_state(load_json(STATE_PATH, {}))
        persisted.setdefault("claudePanes", {})[pane] = dict(pane_state)
        persisted["claudeNudgeReservations"] = copy.deepcopy(
            state["claudeNudgeReservations"]
        )
        persisted["operationalCounters"] = copy.deepcopy(
            state.get("operationalCounters") or {}
        )
        persisted["updatedAt"] = max(
            float(persisted.get("updatedAt") or 0.0), float(now)
        )
        atomic_write(
            STATE_PATH, json.dumps(persisted, indent=2, sort_keys=True) + "\n"
        )
    finally:
        if handle is not None:
            release_control_lock(handle)


def _persist_nudge_outcome(
    state: Dict[str, Any], intent: Dict[str, Any], status: str, now: float,
    counter: Optional[str] = None,
) -> None:
    """Reacquire only to persist a post-lock nudge outcome and counter."""

    handle = acquire_control_lock()
    try:
        persisted = merge_state(load_json(STATE_PATH, {}))
        _merge_control_operational_counters(state, persisted)
        _merge_control_nudge_reservations(state, persisted)
        key = str(intent["reservationKey"])
        entry = state.setdefault("claudeNudgeReservations", {}).get(key)
        owns_entry = bool(
            isinstance(entry, dict)
            and str(entry.get("attemptId") or "")
            == str(intent.get("attemptId") or "")
            and entry.get("identity") == intent.get("identity")
            and entry.get("fingerprint") == intent.get("fingerprint")
            and entry.get("pane") == intent.get("pane")
        )
        if owns_entry:
            if status == "released":
                state["claudeNudgeReservations"].pop(key, None)
            else:
                entry["status"] = status
                entry["outcomeAt"] = float(now)
        pane = str(intent["pane"])
        pane_state = state.setdefault("claudePanes", {}).setdefault(pane, {})
        if owns_entry:
            pane_state["nudgeStatus"] = status
            if status == "released":
                for name in (
                    "nudgeIdentity", "nudgeFingerprint", "nudgeMode",
                    "nudgeAttemptAt", "nudgeAttemptId",
                ):
                    pane_state.pop(name, None)
            if status == "sent":
                pane_state["lastNudgeAt"] = float(now)
        if counter:
            _increment_operational_counter(state, counter)
        persisted["claudeNudgeReservations"] = copy.deepcopy(
            state["claudeNudgeReservations"]
        )
        persisted.setdefault("claudePanes", {})[pane] = dict(pane_state)
        persisted["operationalCounters"] = copy.deepcopy(
            state.get("operationalCounters") or {}
        )
        persisted["updatedAt"] = max(
            float(persisted.get("updatedAt") or 0.0), float(now)
        )
        atomic_write(
            STATE_PATH, json.dumps(persisted, indent=2, sort_keys=True) + "\n"
        )
    finally:
        release_control_lock(handle)


def _reserve_expired_claude_nudges(
    candidates: Sequence[Dict[str, Any]], config: Dict[str, Any],
    state: Dict[str, Any], now: float, enforce: bool, log: Log,
    control_lock: "ControlLock",
    resume_panes: Sequence[str] = (),
    inventory_source: Optional[Callable[[], Dict[str, Dict[str, Any]]]] = None,
) -> List[Dict[str, Any]]:
    """Queue candidates under lock; fresh authorization claims them after it."""

    if not _has_control_lock(control_lock):
        raise RuntimeError("nudge reservation requires control.lock")

    mode = _nudge_mode(config, enforce)
    watcher = config.get("watcher") if isinstance(config.get("watcher"), dict) else {}
    text = _configured_claude_nudge_text(watcher, state=state, log=log)
    watcher["nudgeText"] = text
    panes = state.setdefault("claudePanes", {})
    resume_owned = {str(pane) for pane in resume_panes}
    persisted = merge_state(load_json(STATE_PATH, {}))
    _migrate_legacy_nudge_reservations(state, now)
    _migrate_legacy_nudge_reservations(persisted, now)
    _merge_control_operational_counters(state, persisted)
    _merge_control_walled(state, persisted)
    _merge_control_nudge_reservations(state, persisted)
    _prune_claude_nudge_reservations(state, now)
    intents: List[Dict[str, Any]] = []
    queued_identities = set()
    requested = _resume_subject(config)
    for raw_candidate in candidates:
        candidate = dict(raw_candidate)
        if requested and not _resume_subject_matches(candidate, requested):
            continue
        if (
            not candidate.get("postResetNudge")
            and str(candidate.get("wallKind") or "")
            != CLAUDE_USAGE_LIMIT_DIALOG_KIND
            and not _claude_candidate_handoff_landed(candidate, state)
        ):
            continue
        pane = str(candidate.get("pane") or "")
        fingerprint = str(candidate.get("fingerprint") or "")
        home = str(candidate.get("home") or "")
        reset_at = number(candidate.get("resetsAt"))
        dialog = str(candidate.get("wallKind") or "") == \
            CLAUDE_USAGE_LIMIT_DIALOG_KIND
        handoff_landed = _claude_candidate_handoff_landed(candidate, state)
        if (
            not pane or not fingerprint or (
                not dialog and not handoff_landed
                and (reset_at is None or now < reset_at)
            )
            or (not dialog and pane in resume_owned)
            or (
                not dialog and not handoff_landed
                and _claude_home_wall_latch(state, home, now) is not None
            )
        ):
            continue
        # A pane launched without `--resume` still owns its current JSONL.
        # Scanning avoids that costly FD walk, but mutation authorization needs
        # the UUID.  Resolve it here from the live pane tree; no UUID means no
        # reservation, so the next tick may retry rather than consuming it.
        if not str(candidate.get("sessionId") or ""):
            source = candidate.get("resumeInventory")
            if not isinstance(source, dict):
                source = inventory_source
            uuid_source, session_id = claude_live_uuid(
                candidate, log, rescan_children=True, inventory_source=source,
            )
            if not session_id:
                _increment_operational_counter(state, "nudge_identity_incomplete")
                log.write(
                    "Claude post-reset nudge deferred pane=%s: live session UUID unavailable"
                    % pane,
                    "WARN",
                )
                continue
            candidate["sessionId"] = session_id
            candidate["sessionIdSource"] = uuid_source
        pane_state = panes.setdefault(pane, {})
        identity = _nudge_identity(candidate, pane_state)
        if dialog:
            # A dialog has its own visible-sighting identity.  This permits a
            # later, genuinely new dialog in one long-lived Claude session,
            # while a repeated scan of this dialog cannot answer it twice.
            identity = "dialog:%s:%s" % (pane, fingerprint)
        if not identity or _nudge_reservation_exists(
            state, identity, fingerprint, now,
        ):
            continue
        if identity in queued_identities:
            continue
        queued_identities.add(identity)

        dialog_text = claude_dialog_option_for_candidate(candidate, state) if dialog else text
        if dialog and not dialog_text:
            log.write(
                "Claude usage-limit dialog deferred pane=%s: safe option text unavailable"
                % pane,
                "WARN",
            )
            continue
        intent = {
            "candidate": dict(candidate),
            "pane": pane,
            "home": home,
            "identity": identity,
            "fingerprint": fingerprint,
            "sessionId": str(candidate.get("sessionId") or ""),
            "mode": mode,
            "text": dialog_text,
            "dialog": dialog,
            "handoffLanded": handoff_landed,
            "followupText": text,
            "dialogFollowupNudge": bool(
                dialog and dialog_text == str(
                    (candidate.get("dialogOptions") or {}).get("stop") or ""
                )
            ),
            "reservationKey": _nudge_reservation_key(identity, fingerprint),
            "attemptId": uuid.uuid4().hex,
        }
        intents.append(intent)
    return intents


def _final_authorize_and_send_claude_nudge(
    intent: Dict[str, Any], state: Dict[str, Any], now: float, log: Log,
    initial_fields: Sequence[str], fresh_digest: str,
    inventory_source: Optional[Callable[[], Dict[str, Dict[str, Any]]]],
) -> Tuple[str, str]:
    """Authorize nudge text and Enter independently through the one owner."""

    del initial_fields, fresh_digest
    candidate = intent["candidate"]
    pane = str(intent["pane"])
    home = str(intent["home"])
    dialog = bool(intent.get("dialog"))
    reservation_key = str(intent["reservationKey"])
    persisted_raw = _load_json_object_strict(STATE_PATH)
    if persisted_raw is None:
        return "aborted-state-unreadable", "durable state unreadable"
    persisted = merge_state(persisted_raw)
    _merge_control_walled(state, persisted)
    _merge_control_nudge_reservations(state, persisted)
    own = (state.get("claudeNudgeReservations") or {}).get(reservation_key)
    if not (
        isinstance(own, dict)
        and own.get("status") == "reserved"
        and own.get("attemptId") == intent.get("attemptId")
        and own.get("identity") == intent.get("identity")
        and own.get("fingerprint") == intent.get("fingerprint")
        and own.get("pane") == pane
        and (
            dialog or intent.get("handoffLanded")
            or _claude_home_wall_latch(state, home, now) is None
        )
    ):
        return "aborted-stale", "durable nudge claim changed"
    if not _valid_claude_nudge_text(intent.get("text")):
        _increment_operational_counter(state, "nudge_text_rejected")
        return "aborted-stale", "nudge text invariant violated"
    expected = {
        "paneId": pane,
        "panePid": str(candidate.get("pid") or ""),
        "agentPid": str(
            candidate.get("claudePid") or candidate.get("agentPid") or ""
        ),
        "agentStartedAt": candidate.get("agentStartedAt"),
        "home": home,
        "sessionId": str(intent.get("sessionId") or ""),
    }
    source = inventory_source or (lambda: {})
    text_result, text_auth = _run_authorized_claude_action(
        tmux_argv_nudge_text(pane, str(intent["text"])),
        pane, str(candidate.get("wallStatus") or "") or None,
        CLAUDE_USAGE_LIMIT_DIALOG_KIND if dialog else "nudge",
        expected=(dict(expected, modalState="usage-limit-dialog") if dialog else expected),
        inventory_source=source,
    )
    if text_result is None:
        return "aborted-stale", text_auth.reason
    if text_result[0] != 0:
        return "send-failed", "nudge text send failed: %s" % text_result[2].strip()
    submit_result, submit_auth = _run_authorized_claude_action(
        tmux_argv_nudge_enter(pane),
        pane, str(candidate.get("wallStatus") or "") or None,
        CLAUDE_USAGE_LIMIT_DIALOG_KIND if dialog else "nudge-submit",
        expected=(dict(expected, modalState="usage-limit-dialog") if dialog
                  else dict(expected, ownedDraft=str(intent["text"]))),
        inventory_source=source,
    )
    if submit_result is None:
        return "aborted-stale", submit_auth.reason
    if submit_result[0] != 0:
        return "send-failed", "nudge submit failed: %s" % submit_result[2].strip()
    if dialog and intent.get("dialogFollowupNudge"):
        # Stop waiting on the old account, then move the same session forward
        # only after a fresh bare-prompt authorization proves it now uses the
        # landed credential.
        nudge_text = str(intent.get("followupText") or DEFAULT_CLAUDE_NUDGE_TEXT)
        followup_expected = dict(expected, sessionId=str(intent.get("sessionId") or ""))
        followup_result, followup_auth = _run_authorized_claude_action(
            tmux_argv_nudge_text(pane, nudge_text), pane, None, "nudge",
            expected=followup_expected, inventory_source=source,
        )
        if followup_result is None:
            return "aborted-transient", followup_auth.reason
        if followup_result[0] != 0:
            return "send-failed", "follow-up nudge text send failed: %s" % followup_result[2].strip()
        followup_result, followup_auth = _run_authorized_claude_action(
            tmux_argv_nudge_enter(pane), pane, None, "nudge-submit",
            expected=dict(followup_expected, ownedDraft=nudge_text),
            inventory_source=source,
        )
        if followup_result is None:
            return "aborted-transient", followup_auth.reason
        if followup_result[0] != 0:
            return "send-failed", "follow-up nudge submit failed: %s" % followup_result[2].strip()
    return "sent", ""


def execute_reserved_claude_nudges(
    intents: Sequence[Dict[str, Any]], state: Dict[str, Any], now: float,
    log: Log,
    inventory_source: Optional[Callable[[], Dict[str, Dict[str, Any]]]] = None,
) -> List[str]:
    """Validate and send reserved nudges with no control lock held."""

    acted: List[str] = []
    for intent in intents:
        candidate = intent["candidate"]
        pane = str(intent["pane"])
        home = str(intent["home"])
        fingerprint = str(intent["fingerprint"])
        dialog = bool(intent.get("dialog"))

        def abort(
            detail: str, transient: bool = False,
            counter: str = "nudge_aborted_stale",
        ) -> None:
            if counter != "nudge_aborted_stale":
                _increment_operational_counter(state, "nudge_aborted_stale")
            _persist_nudge_outcome(
                state, intent, "released", now, counter,
            )
            log.write(
                "Claude post-reset nudge released pane=%s transient=%s: %s"
                % (pane, "yes" if transient else "no", detail),
                "WARN",
            )

        expected = {
            "paneId": pane,
            "panePid": str(candidate.get("pid") or ""),
            "agentPid": str(
                candidate.get("claudePid") or candidate.get("agentPid") or ""
            ),
            "agentStartedAt": candidate.get("agentStartedAt"),
            "home": home,
            "sessionId": str(candidate.get("sessionId") or ""),
        }
        claim_authorization = _authorize_claude_action(
            pane, str(candidate.get("wallStatus") or "") or None,
            CLAUDE_USAGE_LIMIT_DIALOG_KIND if dialog else "nudge-claim",
            expected=(dict(expected, modalState="usage-limit-dialog") if dialog else expected),
            inventory_source=inventory_source or (lambda: {}),
        )
        if not claim_authorization.authorized:
            skipped_counter = (
                "nudge_skipped_draft"
                if claim_authorization.modal_state == "draft" else
                "nudge_skipped_busy"
            )
            _increment_operational_counter(state, skipped_counter)
            identity_incomplete = (
                claim_authorization.reason == "required process identity is incomplete"
            )
            abort(
                claim_authorization.reason,
                transient=identity_incomplete,
                counter=(
                    "nudge_identity_incomplete"
                    if identity_incomplete else "nudge_aborted_stale"
                ),
            )
            continue
        claim_capture_at = claim_authorization.captured_at
        fresh_capture = claim_authorization.capture
        fresh_digest = hashlib.sha256(fresh_capture.encode("utf-8")).hexdigest()
        fresh_fingerprint = claude_limit_fingerprint(
            fresh_capture, claim_authorization.history_size, now,
        )
        inventory = claim_authorization.inventory or {}
        fresh_info = _pane_claude_info(claim_authorization.pane_pid, inventory)
        fresh_pid = str((fresh_info or {}).get("claudePid") or "")
        fresh_started = _inventory_process_start_time(fresh_pid, inventory)
        if (
            fresh_digest != str(candidate.get("captureDigest") or "")
            or fresh_fingerprint != fingerprint
        ):
            log.write(
                "Claude post-reset nudge refused pane=%s: fresh wall changed"
                % pane,
                "WARN",
            )
            abort("fresh wall changed")
            continue
        if (
            fresh_info is None
            or fresh_pid != str(candidate.get("claudePid") or candidate.get("agentPid") or "")
            or str(fresh_info.get("home") or "") != home
            or fresh_started != candidate.get("agentStartedAt")
        ):
            log.write(
                "Claude post-reset nudge refused pane=%s: process/holder evidence changed"
                % pane,
                "WARN",
            )
            abort("process or holder evidence changed", transient=True)
            continue
        if (
            not dialog and not intent.get("handoffLanded")
            and _claude_home_wall_latch(state, home, now) is not None
        ):
            abort("account wall became live")
            continue
        if time.monotonic() - claim_capture_at > ACTION_FINAL_WINDOW_SECONDS:
            abort("claim authorization window expired")
            continue
        claim_handle = acquire_control_lock()
        try:
            persisted = merge_state(load_json(STATE_PATH, {}))
            _merge_control_operational_counters(state, persisted)
            _merge_control_walled(state, persisted)
            _merge_control_nudge_reservations(state, persisted)
            if (
                _nudge_reservation_exists(state, str(intent["identity"]), fingerprint, now)
            or (
                not dialog and not intent.get("handoffLanded")
                and _claude_home_wall_latch(state, home, now) is not None
            )
                or not _make_room_for_nudge_reservation(state, home)
            ):
                booked = False
            else:
                _persist_nudge_attempt(
                    state, pane, home, str(intent["identity"]), fingerprint,
                    str(intent.get("sessionId") or ""),
                    str(intent.get("mode") or "shadow"), now,
                    str(intent["attemptId"]), claim_handle,
                )
                booked = True
        finally:
            release_control_lock(claim_handle)
        if not booked:
            abort("claim changed before persistence")
            continue
        if time.monotonic() - claim_capture_at > ACTION_FINAL_WINDOW_SECONDS:
            abort("claim persistence exceeded authorization window")
            continue
        if str(intent.get("mode") or "") == "shadow":
            _increment_operational_counter(state, "nudge_shadow_would_act")
            _persist_nudge_outcome(state, intent, "shadow", now)
            acted.append(pane)
            log.write(
                "SHADOW post-reset nudge pane=%s session=%s guards=%s"
                % (
                    pane, candidate.get("session") or pane,
                    "current-wall,expired-reset,bare-prompt,account-clear",
                )
            )
            continue
        guards = (
            "pane-id,process-id,process-start,home,current-wall,"
            "expired-reset,bare-prompt,account-clear"
        )
        outcome, detail = _final_authorize_and_send_claude_nudge(
            intent, state, now, log, (), fresh_digest, inventory_source,
        )
        if outcome == "aborted-state-unreadable":
            abort(detail, counter="nudge_aborted_state_unreadable")
            continue
        if outcome in ("aborted-stale", "aborted-transient"):
            abort(detail, transient=outcome == "aborted-transient")
            continue
        if outcome == "send-failed":
            _persist_nudge_outcome(state, intent, "send-failed", now)
            continue
        _persist_nudge_outcome(
            state, intent, "sent", now,
            "wall_dialog_answered" if dialog else "nudges_sent",
        )
        acted.append(pane)
        log.write(
            "Claude post-reset nudge sent pane=%s session=%s guards=%s"
            % (pane, candidate.get("session") or pane, guards)
        )
    return acted


def nudge_expired_claude_panes(
    candidates: Sequence[Dict[str, Any]], config: Dict[str, Any],
    state: Dict[str, Any], now: float, enforce: bool, log: Log,
    control_lock: Optional["ControlLock"] = None,
    inventory_source: Optional[Callable[[], Dict[str, Dict[str, Any]]]] = None,
    resume_panes: Sequence[str] = (),
) -> List[str]:
    """Reserve under lock, then validate and send only after releasing it."""

    own_lock = _acquire_persistence_lock(control_lock)
    held_lock = control_lock if own_lock is None else own_lock
    try:
        intents = _reserve_expired_claude_nudges(
            candidates, config, state, now, enforce, log, held_lock,
            resume_panes, inventory_source,
        )
    finally:
        if own_lock is not None:
            release_control_lock(own_lock)
    # A caller-owned lock cannot be released here. Such callers receive only
    # shadow dispositions; the daemon tick uses its explicit post-lock queue.
    if own_lock is None:
        return [
            str(intent["pane"]) for intent in intents
            if intent.get("mode") == "shadow"
        ]
    return execute_reserved_claude_nudges(
        intents, state, now, log, inventory_source=inventory_source,
    )


def _resume_manual_remedy(provider: str, hit: Dict[str, Any], session_id: str) -> str:
    if provider == "claude":
        if sys.platform.startswith("linux") and hit.get("session"):
            return "forge-resume %s" % hit["session"]
        return "~/.local/bin/claude --resume %s" % session_id
    return "~/.local/bin/codex resume %s" % session_id


def _auth_dead_disposition(
    provider: str, hit: Dict[str, Any], pane_state: Dict[str, Any],
) -> str:
    pane = str(hit.get("pane") or hit.get("surface") or "unknown")
    session_id = str(hit.get("sessionId") or "")
    remedy = str(pane_state.get("shadowManualRemedy") or "") or \
        _resume_manual_remedy(provider, hit, session_id)
    pending = " pending (busy)" if pane_state.get("pendingBusy") else " pending"
    return "%s session=%s remedy=%s%s" % (
        pane, hit.get("session") or pane, remedy,
        pending,
    )


def _resume_failed(
    provider: str, hit: Dict[str, Any], session_id: str, reason: str,
    state: Dict[str, Any], now: float, log: Log,
    notifications_enabled: bool, control_lock: Optional["ControlLock"] = None,
) -> None:
    _increment_operational_counter(state, "resume_failed")
    pane = str(hit.get("pane") or hit.get("surface") or "unknown")
    session = str(hit.get("session") or "")
    remedy = (
        "subswitchctl resume %s" % session
        if provider == "claude" and session else
        (_resume_manual_remedy(provider, hit, session_id) if provider != "claude" else "")
    )
    detail = "pane=%s session=%s uuid=%s reason=%s" % (
        pane, session or "unknown", session_id or "unknown", reason,
    )
    if remedy:
        detail += "; manual remedy: %s" % remedy
    open_incident(
        state, provider, pane, "resume-failed", "resume-failed",
        detail,
        remedy, None, now, log, notifications_enabled,
        control_lock=control_lock,
    )


def _codex_rollout_peer(
    hit: Dict[str, Any], session_id: str,
    inventory: Dict[str, Dict[str, Any]],
) -> Tuple[Optional[str], bool]:
    agent_pid = str(hit.get("agentPid") or "")
    own = set(_pane_process_tree(agent_pid, inventory)) if agent_pid else set()
    expected_name = session_id + ".jsonl"
    own_row = inventory.get(agent_pid) if agent_pid else None
    holders_known = bool(
        isinstance(own_row, dict)
        and ("open_paths" in own_row or "openPaths" in own_row)
    )
    for raw_pid, row in inventory.items():
        pid = str(raw_pid)
        if pid in own or not isinstance(row, dict):
            continue
        argv = [str(item) for item in row.get("argv") or []]
        executable = str(row.get("executable") or (argv[0] if argv else ""))
        if not _codex_identity(argv, executable):
            continue
        has_open_file_data = "open_paths" in row or "openPaths" in row
        holders_known = holders_known and has_open_file_data
        paths = row.get("open_paths") if "open_paths" in row else row.get("openPaths")
        holds = any(Path(path).name.endswith(expected_name) for path in paths or [])
        resumes = session_id in argv and any(Path(item).name.startswith("codex") for item in argv)
        if not (holds or resumes):
            continue
        return "pane=%s session=%s pid=%s" % (
            row.get("pane") or "unknown", row.get("session") or "unknown", pid
        ), True
    return None, holders_known


def resume_panes(
    hits: Sequence[Dict[str, str]],
    target: Optional[str],
    config: Dict[str, Any],
    state: Dict[str, Any],
    now: float,
    enforce: bool,
    pointer_was_switched: bool,
    log: Log,
    control_lock: Optional["ControlLock"] = None,
    inventory_source: Optional[Callable[[], Dict[str, Dict[str, Any]]]] = None,
) -> List[str]:
    moved: List[str] = []
    requested = _resume_subject(config)
    if requested:
        hits = [
            hit for hit in hits if _resume_subject_matches(hit, requested)
        ]
    watcher = config.get("watcher", {})
    mode = _resume_mode(config)
    if not watcher.get("autoResume", True):
        return moved
    if target is None:
        if hits:
            log.write("Codex usage-limit pane hit but no healthy auto-resume target")
        if mode == "shadow":
            for hit in hits:
                _shadow_resume(
                    state, log, "block", hit,
                    str(hit.get("sessionId") or ""),
                    str(hit.get("home") or ""), "?",
                    ["target-present=no"], blocked=True,
                )
        return moved
    debounce = float(watcher.get("debounceSeconds", 600))
    for hit in hits:
        pane = hit["pane"]
        transport = "tmux"
        subject = pane
        fingerprint = hit["fingerprint"]
        pane_state = state["panes"].setdefault(pane, {})
        session_id = str(hit.get("sessionId") or "")
        shadow_remedy = ""
        if mode == "shadow" and session_id:
            shadow_remedy = _resume_manual_remedy("codex", hit, session_id)
            pane_state["shadowManualRemedy"] = shadow_remedy
        too_recent = now - float(pane_state.get("lastResumeAt", 0)) < debounce
        if too_recent:
            if mode == "shadow":
                _shadow_resume(
                    state, log, "block", hit, session_id,
                    str(hit.get("home") or ""), target, ["debounce"], blocked=True,
                )
            continue
        guards = ["target-present", "pointer-landed"]
        if not pointer_was_switched:
            log.write(
                "Codex pane %s resume deferred: target pointer did not land" % pane,
                "WARN",
            )
            if mode == "shadow":
                _shadow_resume(
                    state, log, "block", hit, str(hit.get("sessionId") or ""),
                    str(hit.get("home") or ""), target, guards + ["pointer-not-landed"],
                    blocked=True,
                )
            continue
        inventory = inventory_source() if inventory_source is not None else {}
        if not _codex_pane_resume_ready(
            hit, pane_state, state, now, log, inventory
        ):
            if mode == "shadow":
                _shadow_resume(
                    state, log, "block", hit, str(hit.get("sessionId") or ""),
                    str(hit.get("home") or ""), target,
                    guards + ["current-idle=no-or-children"], blocked=True,
                )
            continue
        guards.extend(["current-idle", "no-children"])
        if not session_id:
            # Never resume blind: `resume --last` picks the machine's most
            # recent session GLOBALLY and can hijack a live goal-runner
            # (observed in the 2026-07-16 drill). Leave the pane untouched.
            log.write(
                "AUTO-RESUME refused %s=%s: no pinned session id"
                % ("pane", subject),
                "ERROR",
            )
            open_incident(
                state, "codex", _wall_subject("codex", hit), "wall", "wall",
                "Codex %s %s hit its usage limit; could not pin its session — resume it manually."
                % ("pane", subject),
                "resume %s manually" % subject, None, now, log,
                bool(config.get("_notifyEnabled", True)),
                control_lock=control_lock,
            )
            if mode == "shadow":
                _shadow_resume(
                    state, log, "block", hit, "", str(hit.get("home") or ""),
                    target, guards + ["uuid-missing"], blocked=True,
                )
            continue
        peer, holders_known = _codex_rollout_peer(hit, session_id, inventory)
        if peer:
            _resume_failed(
                "codex", hit, session_id, "rollout live elsewhere: %s" % peer,
                state, now, log, bool(config.get("_notifyEnabled", True)), control_lock,
            )
            if mode == "shadow":
                _shadow_resume(
                    state, log, "block", hit, session_id,
                    str(hit.get("home") or ""), target,
                    guards + ["rollout-live-elsewhere:%s" % peer], blocked=True,
                )
            continue
        if not holders_known:
            _increment_operational_counter(
                state, "resume_blocked_unknown_holders"
            )
            log.write(
                "Codex pane %s resume blocked: cannot determine rollout holders"
                % pane,
                "WARN",
            )
            if mode == "shadow":
                _shadow_resume(
                    state, log, "block", hit, session_id,
                    str(hit.get("home") or ""), target,
                    guards + ["holders=unknown"], blocked=True,
                )
            continue
        guards.append("rollout-not-live-elsewhere")
        allowed, attempt_guard = _resume_attempt_allowed(
            pane_state, session_id, fingerprint, now
        )
        if not allowed:
            _resume_failed(
                "codex", hit, session_id, attempt_guard, state, now, log,
                bool(config.get("_notifyEnabled", True)), control_lock,
            )
            if mode == "shadow":
                _shadow_resume(
                    state, log, "block", hit, session_id,
                    str(hit.get("home") or ""), target,
                    guards + [attempt_guard], blocked=True,
                )
            continue
        guards.append(attempt_guard)
        action = "respawn-pane -k"
        live_inventory_source = inventory_source or (lambda: {})
        if not _fresh_codex_pane_resume_ready(
            hit, pane_state, state, now, log, live_inventory_source
        ):
            if mode == "shadow":
                _shadow_resume(
                    state, log, "block", hit, session_id,
                    str(hit.get("home") or ""), target,
                    guards + ["fresh-current-idle=no-or-children"], blocked=True,
                )
            continue
        guards.extend(["fresh-current-idle", "fresh-no-children"])
        current_inventory = live_inventory_source()
        peer, holders_known = _codex_rollout_peer(
            hit, session_id, current_inventory
        )
        if peer:
            _resume_failed(
                "codex", hit, session_id, "rollout live elsewhere: %s" % peer,
                state, now, log, bool(config.get("_notifyEnabled", True)), control_lock,
            )
            if mode == "shadow":
                _shadow_resume(
                    state, log, "block", hit, session_id,
                    str(hit.get("home") or ""), target,
                    guards + ["fresh-rollout-live-elsewhere:%s" % peer],
                    blocked=True,
                )
            continue
        if not holders_known:
            _increment_operational_counter(
                state, "resume_blocked_unknown_holders"
            )
            log.write(
                "Codex pane %s resume blocked: cannot determine rollout holders"
                % pane,
                "WARN",
            )
            if mode == "shadow":
                _shadow_resume(
                    state, log, "block", hit, session_id,
                    str(hit.get("home") or ""), target,
                    guards + ["fresh-holders=unknown"], blocked=True,
                )
            continue
        guards.append("fresh-rollout-not-live-elsewhere")
        prefix = "" if enforce else "DRY-RUN "
        log.write(
            "%sAUTO-RESUME transport=%s target=%s destination=%s pointerSwitched=%s "
            "command=codex resume <pinned-session>"
            % (prefix, transport, target, subject, pointer_was_switched)
        )
        if mode == "shadow":
            if shadow_remedy:
                moved.append(
                    "%s shadow session=%s remedy=%s"
                    % (pane, hit.get("session") or pane, shadow_remedy)
                )
            _shadow_resume(
                state, log, action, hit, session_id,
                str(hit.get("home") or ""), target, guards,
            )
            continue
        if not enforce:
            continue
        _persist_resume_attempt(
            state, "panes", pane, session_id, fingerprint, now, control_lock
        )
        # Goal-runner panes run codex as their ONLY process: when codex exits,
        # the pane (and session) dies before keys can be typed into it.
        # remain-on-exit keeps the dead pane, respawn-pane relaunches it with
        # the resume command through the shim (fresh process → new pointer).
        shim = str(Path.home() / ".local" / "bin" / "codex")
        probe_command = "SUBSWITCH_PROBE=1 %s resume %s" % (shim, session_id)
        steps = list(zip(
            tmux_argv_resume_codex_steps(pane, probe_command),
            (0.5, 1.0, 2.0, 1.0, 0.0),
        ))
        completed = True
        for arguments, pause in steps:
            code, _, stderr = run_command(arguments, timeout=10)
            if code != 0:
                log.write(
                    "AUTO-RESUME failed transport=%s destination=%s error=%s"
                    % (transport, subject, stderr.strip()),
                    "ERROR",
                )
                open_incident(
                    state, "codex", _wall_subject("codex", hit), "wall", "wall",
                    "Codex auto-resume failed for %s %s; session needs manual resume."
                    % ("pane", subject),
                    "resume %s manually" % subject, None, now, log,
                    bool(config.get("_notifyEnabled", True)),
                    control_lock=control_lock,
                )
                completed = False
                break
            if pause:
                time.sleep(pause)
        if completed:
            pane_state["lastResumeAt"] = now
            pane_state["target"] = target
            moved.append("%s->%s@%s" % (pane, pane, target))
            _increment_operational_counter(state, "panes_resumed")
            resolve_incident(
                state, "codex", str(hit.get("pane") or hit.get("surface") or "unknown"),
                "resume-failed", now, log, bool(config.get("_notifyEnabled", True)),
                control_lock=control_lock, detail="resume succeeded",
            )
        else:
            _resume_failed(
                "codex", hit, session_id, "respawn command failed",
                state, now, log, bool(config.get("_notifyEnabled", True)), control_lock,
            )
    return moved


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
        for pattern in CLAUDE_TUI_SYSTEM_NOTICE_RES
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
        and CLAUDE_TUI_FOOTER_RE.fullmatch(lines[cursor])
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


def _claude_wall_pair_before_helper(
    lines: Sequence[str], helper_position: int,
    signatures: Sequence[str],
) -> Optional[ClaudeWallMatch]:
    """Match a banner of one to three physical lines before its helper."""

    for banner_position in range(
        helper_position - 1, max(-1, helper_position - 4), -1
    ):
        match = _claude_wall_pair_at(
            lines, banner_position, helper_position, signatures,
        )
        if match is not None:
            return match
    return None


def _claude_nearest_wall_pair(
    lines: Sequence[str], signatures: Sequence[str],
) -> Optional[ClaudeWallMatch]:
    """Find the newest grammar-valid wall, including transcript history."""

    for position in range(len(lines) - 1, -1, -1):
        if CLAUDE_WALL_HELPER_RE.fullmatch(_claude_wall_line(lines[position])):
            match = _claude_wall_pair_before_helper(
                lines, position, signatures,
            )
            if match is not None:
                return match
            continue
        # A helper-less banner is a wall only when it carries its own remedy,
        # so the `hit your ... · resets` family still needs its helper here.
        match = _claude_self_contained_wall_at(lines, position, signatures)
        if match is not None:
            return match
    return None


def _claude_completed_background_wall(
    lines: Sequence[str], signatures: Sequence[str],
) -> Optional[ClaudeWallMatch]:
    """Match Claude's closed completed-command wall rendering without a helper."""

    for leader_position in range(len(lines) - 2, -1, -1):
        if not re.fullmatch(
            r'^\s*● Background command "[^"]+" completed \(exit code \d+\)\s*$',
            lines[leader_position],
            re.IGNORECASE,
        ):
            continue
        banner_position = leader_position + 1
        if not re.match(r"^\s*⎿[ \u00a0]+", lines[banner_position]):
            continue
        for end_position in range(
            banner_position + 1, min(len(lines), banner_position + 3) + 1,
        ):
            banner_text = _claude_wall_banner_span(
                lines, banner_position, end_position,
            )
            if banner_text is None:
                continue
            banner_match = _claude_wall_banner_match(
                banner_text, signatures,
            )
            if banner_match is not None:
                banner, kind = banner_match
                return ClaudeWallMatch(
                    banner,
                    "/usage-credits to finish what you're working on.",
                    kind,
                    banner_position,
                )
    return None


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
    if spinner_index is not None or CLAUDE_TUI_TOOL_OUTPUT_RE.match(line):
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
    if semantic.startswith("/"):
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


def _claude_tui_status_walk(
    lines: Sequence[str],
    signatures: Sequence[str] = DEFAULT_CLAUDE_WALL_SIGNATURES,
) -> ClaudeTuiStatusWalk:
    """Walk backwards past non-turn chrome to the current status content."""

    cursor = len(lines) - 1
    prompt_index = None
    prompt = ""
    spinner_index = None
    background_pending = False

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

    content_index = None
    completed_frame_seen = False
    submitted_prompt_indices: List[int] = []
    while cursor >= 0:
        line = lines[cursor]
        row_class = _claude_tui_row_class(line)
        if not line.strip():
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
            if (
                PANE_IDLE_PROMPT_RE.fullmatch(line) is None
                and completed_frame_seen
            ):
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
        if (
            row_class == "update"
            or row_class == "separator"
            or row_class == "new-task"
        ):
            cursor -= 1
            continue
        content_index = cursor
        break

    current_wall = (
        _claude_wall_pair_before_helper(lines, content_index, signatures)
        if content_index is not None and spinner_index is None else None
    )
    if (
        current_wall is None
        and content_index is not None
        and spinner_index is None
    ):
        # The clock-less family renders its banner as the last content line
        # with no helper beneath it, so the current status IS the banner.
        current_wall = _claude_self_contained_wall_at(
            lines, content_index, signatures,
        )
    nearest_wall = _claude_nearest_wall_pair(lines, signatures)
    completed_background_wall = _claude_completed_background_wall(lines, signatures)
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
        and PANE_IDLE_PROMPT_RE.fullmatch(prompt)
        and completed_background_history_reason is None
        and not later_submitted_prompt
    ):
        # Background/status chrome can continue after this product-owned wall.
        # The wall remains current only while it is the last substantive output.
        # This is the closed 2.1.260 rendering captured on pane %716, not a
        # generic one-line wall allowance.
        current_wall = completed_background_wall
    wall_match = current_wall or nearest_wall or completed_background_wall
    recognition_reason = (
        "current" if current_wall is not None else
        completed_background_history_reason
        or ("history:user-turn-output" if later_submitted_prompt else None)
        or _claude_wall_history_reason(
            lines, wall_match, content_index, spinner_index, footer_span,
        )
    )
    return ClaudeTuiStatusWalk(
        content_index, prompt_index, prompt, spinner_index, background_pending,
        wall_match, current_wall is not None, recognition_reason,
    )


def _claude_tui_tail(lines: Sequence[str]) -> Optional[ClaudeTuiTail]:
    """Locate Claude's current prompt with the shared backwards walker."""

    walked = _claude_tui_status_walk(lines)
    if walked.prompt_index is None or walked.spinner_index is not None:
        return None
    content_end = (
        walked.content_index + 1
        if walked.content_index is not None else 0
    )
    return ClaudeTuiTail(
        walked.prompt_index, walked.prompt, content_end,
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


def _claude_wall_banner_span(
    lines: Sequence[str], banner_position: int, end_position: int,
) -> Optional[str]:
    """Join one bounded, possibly wrapped physical banner into a logical line.

    This is the ONE owner of the wrap rule, so a helper-backed pair and a
    helper-less self-contained banner can never disagree about what the pane
    rendered.
    """

    if not (0 <= banner_position < end_position <= len(lines)):
        return None
    physical_banner = list(lines[banner_position:end_position])
    if not 1 <= len(physical_banner) <= 3:
        return None
    if len(physical_banner) > 1:
        prefix = CLAUDE_WALL_PREFIX_RE.match(physical_banner[0])
        if prefix is None:
            return None
        marker_column = len(physical_banner[0]) - len(physical_banner[0].lstrip())
        for continuation in physical_banner[1:]:
            indentation = len(continuation) - len(continuation.lstrip())
            if not continuation.strip() or indentation <= marker_column:
                return None
    return " ".join(
        [_claude_wall_line(physical_banner[0])]
        + [line.strip() for line in physical_banner[1:]]
    )


def _claude_wall_pair_at(
    lines: Sequence[str], banner_position: int, helper_position: int,
    signatures: Sequence[str],
) -> Optional[ClaudeWallMatch]:
    """Validate one bounded, possibly wrapped banner plus its helper."""

    if not 0 <= helper_position < len(lines):
        return None
    banner = _claude_wall_banner_span(lines, banner_position, helper_position)
    if banner is None:
        return None
    helper = _claude_wall_line(lines[helper_position])
    if not CLAUDE_WALL_HELPER_RE.fullmatch(helper):
        return None
    banner_match = _claude_wall_banner_match(banner, signatures)
    if banner_match is None:
        return None
    banner, kind = banner_match
    return ClaudeWallMatch(banner, helper, kind, banner_position)


def _claude_self_contained_wall_at(
    lines: Sequence[str], banner_end: int, signatures: Sequence[str],
) -> Optional[ClaudeWallMatch]:
    """Match a helper-less wall whose banner ends at ``banner_end``.

    Only the clock-less family qualifies: its banner carries the remedy the
    helper line otherwise supplies. A matched banner WITHOUT that clause
    refuses outright rather than falling through to a shorter wrap, so a
    `hit your ... · resets` line quoted in the transcript can never become a
    wall on its own.
    """

    for banner_position in range(banner_end, max(-1, banner_end - 3), -1):
        banner = _claude_wall_banner_span(lines, banner_position, banner_end + 1)
        if banner is None:
            continue
        banner_match = _claude_wall_banner_match(banner, signatures)
        if banner_match is None:
            continue
        banner, kind = banner_match
        if not CLAUDE_WALL_SELF_HELPER_RE.search(banner):
            return None
        return ClaudeWallMatch(banner, "", kind, banner_position)
    return None


def _claude_wall_signature_re(signature: str) -> re.Pattern[str]:
    """Compile an operator-configured literal template without regex authority."""

    def _word(word: str) -> str:
        pattern = re.escape(word)
        pattern = pattern.replace("'", "(?:'|’)")
        pattern = pattern.replace(
            re.escape("<time>"),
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


def claude_usage_limit_dialog_options(capture: str) -> Dict[str, str]:
    """Return the rendered numbers for Claude's safe dialog choices.

    Claude has changed both the number of choices and their order.  Numbers
    therefore remain presentation details: only the reviewed choice text is
    authority, and the two costly escape hatches are recorded but never used.
    """

    options: Dict[str, str] = {}
    for raw_line in capture.splitlines()[-CLAUDE_WALL_CAPTURE_LINES:]:
        line = _claude_wall_line(raw_line).casefold()
        match = re.match(r"^(?:❯\s*)?(\d+)\.\s+(.+?)\s*$", line)
        if match is None:
            continue
        number_text, choice = match.groups()
        if "stop and wait" in choice and "reset" in choice:
            options["stop"] = number_text
        elif "wait here" in choice and "continue automatically" in choice:
            options["wait"] = number_text
        elif "lower priority" in choice:
            options["lower-priority"] = number_text
        elif "usage credits" in choice:
            options["usage-credits"] = number_text
    return options


def claude_dialog_option_for_candidate(
    candidate: Dict[str, Any], state: Dict[str, Any],
) -> str:
    """Choose the safe semantic dialog option for this pane's credential."""

    options = candidate.get("dialogOptions")
    if not isinstance(options, dict):
        options = claude_usage_limit_dialog_options(
            str(candidate.get("screenCapture") or "")
        )
    action = "stop" if _claude_candidate_handoff_landed(candidate, state) else "wait"
    value = options.get(action) if isinstance(options, dict) else None
    return str(value) if isinstance(value, str) and value.isdigit() else ""


def _claude_candidate_handoff_landed(
    candidate: Dict[str, Any], state: Dict[str, Any],
) -> bool:
    """Whether a wall belonged to the credential replaced in this home."""

    home = str(candidate.get("home") or "")
    binding = (state.get("claudeLaneBindings") or {}).get(home)
    pane_state = (state.get("claudePanes") or {}).get(
        str(candidate.get("pane") or "")
    ) or {}
    wall_digest = str(
        candidate.get("accountDigest") or pane_state.get("accountDigest") or ""
    )
    landed_digest = str(binding.get("digest") or "") if isinstance(binding, dict) else ""
    return bool(wall_digest and landed_digest and wall_digest != landed_digest)


def claude_usage_limit_dialog_option(capture: str, action: str) -> str:
    """Public test seam for the text-driven dialog grammar."""

    value = claude_usage_limit_dialog_options(capture).get(str(action))
    return str(value) if isinstance(value, str) and value.isdigit() else ""


def _claude_usage_limit_dialog_match(
    capture: str,
    signatures: Sequence[str] = DEFAULT_CLAUDE_WALL_SIGNATURES,
) -> Optional[ClaudeWallMatch]:
    """Recognize Claude's five-hour-limit choice dialog as its wall surface."""

    lines = capture.splitlines()[-CLAUDE_WALL_CAPTURE_LINES:]
    normalized = "\n".join(_claude_wall_line(line).casefold() for line in lines)
    if not (
        "what do you want to do?" in normalized
        and claude_usage_limit_dialog_options(capture).get("wait")
    ):
        return None
    for index, raw_line in enumerate(lines):
        banner_match = _claude_wall_banner_match(raw_line, signatures)
        if banner_match is None:
            continue
        banner, banner_kind = banner_match
        if banner_kind == "session":
            return ClaudeWallMatch(
                banner, "", CLAUDE_USAGE_LIMIT_DIALOG_KIND, index,
            )
    return None


def _claude_usage_limit_waiting(capture: str) -> bool:
    """Whether Claude accepted dialog option 2 and is waiting harmlessly."""

    return bool(re.search(
        r"(?im)^\s*(?:⚠\s*)?usage limit reached\s*·\s*continuing "
        r"(?:automatically\s+)?(?:shortly|at\s+.+?)"
        r"(?:\s*·\s*(?:esc|esc or type) to cancel)?\s*$",
        capture,
    ))


def _claude_wall_match(
    capture: str,
    signatures: Sequence[str] = DEFAULT_CLAUDE_WALL_SIGNATURES,
) -> Optional[ClaudeWallMatch]:
    """Match the exact two-line product wall only at final status position."""

    canonical_capture = canonical_banner_text(capture)
    if all(canonical_banner_text(signature) in canonical_capture
           for signature in DEFAULT_CLAUDE_WALL_NEGATIVE_SIGNATURES):
        return None
    dialog = _claude_usage_limit_dialog_match(capture, signatures)
    if dialog is not None:
        return dialog
    raw_lines = capture.splitlines()[-CLAUDE_WALL_CAPTURE_LINES:]
    walked = _claude_tui_status_walk(raw_lines, signatures)
    return walked.wall_match if walked.wall_is_current else None


def _claude_visible_wall_match(
    capture: str,
    signatures: Sequence[str] = DEFAULT_CLAUDE_WALL_SIGNATURES,
) -> Optional[Tuple[str, str]]:
    """Find a visible banner even when its surrounding grammar is unknown."""

    canonical_capture = canonical_banner_text(capture)
    if all(canonical_banner_text(signature) in canonical_capture
           for signature in DEFAULT_CLAUDE_WALL_NEGATIVE_SIGNATURES):
        return None
    lines = capture.splitlines()[-CLAUDE_WALL_CAPTURE_LINES:]
    for start in range(len(lines) - 1, -1, -1):
        for width in range(1, 4):
            physical = lines[start:start + width]
            if len(physical) != width:
                continue
            candidate = " ".join(
                [_claude_wall_line(physical[0])]
                + [line.strip() for line in physical[1:]]
            )
            match = _claude_wall_banner_match(candidate, signatures)
            if match is not None:
                return match
    return None


WALL_MISS_CAPTURES_PER_BANNER = 2
WALL_MISS_CAPTURES_TOTAL = 50
WALL_MISS_WARN_SECONDS = 3600.0
WALL_MISS_LEDGER_ENTRIES = 200


def _wall_miss_ledger_key(pane: str, banner: str) -> str:
    """One evidence bucket per pane and semantic banner."""

    return hashlib.sha256(
        json.dumps(
            [str(pane), canonical_banner_text(banner)],
            ensure_ascii=False, separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()


def _prune_wall_miss_ledger(ledger: Dict[str, Any]) -> None:
    """Bound the ledger itself, oldest sighting first."""

    if len(ledger) <= WALL_MISS_LEDGER_ENTRIES:
        return
    ordered = sorted(
        ledger.items(),
        key=lambda item: (
            number((item[1] or {}).get("lastAt")) or 0.0
            if isinstance(item[1], dict) else 0.0,
            item[0],
        ),
    )
    for key, _entry in ordered[:len(ledger) - WALL_MISS_LEDGER_ENTRIES]:
        ledger.pop(key, None)


def _write_wall_miss_capture(
    state: Dict[str, Any], pane: str, capture: str, now: float, log: Log,
    banner: str = "",
) -> None:
    """Preserve one missed grammar sample per pane and banner, capped.

    ONE pane repeating ONE unknown banner every tick filled the 50-slot
    directory by itself (pane %716, 335 WARN lines), so the newest miss from
    every OTHER pane was evicted before an operator could read it. The bucket
    is therefore (pane, semantic banner) and keeps at most the FIRST and the
    LATEST sample of each; the global cap still bounds the directory, and the
    WARN repeats at most hourly per pane after the first.
    """

    _increment_operational_counter(state, "wall_panes_unrecognized")
    ledger = state.setdefault("wallMissCaptures", {})
    if not isinstance(ledger, dict):
        ledger = {}
        state["wallMissCaptures"] = ledger
    key = _wall_miss_ledger_key(pane, banner)
    entry = ledger.get(key)
    if not isinstance(entry, dict):
        entry = {"pane": str(pane), "count": 0, "paths": []}
        ledger[key] = entry
    entry["count"] = int(number(entry.get("count")) or 0) + 1
    entry["lastAt"] = float(now)
    pane_warned_at = max(
        (
            float(warned)
            for candidate in ledger.values()
            if isinstance(candidate, dict)
            and str(candidate.get("pane") or "") == str(pane)
            and (warned := number(candidate.get("warnedAt"))) is not None
        ),
        default=None,
    )
    should_warn = (
        pane_warned_at is None
        or now - pane_warned_at >= WALL_MISS_WARN_SECONDS
    )
    safe_pane = re.sub(r"[^A-Za-z0-9_.-]+", "-", pane).strip("-") or "pane"
    stamp = datetime.fromtimestamp(now, timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    directory = CONFIG_ROOT / "wall-misses"
    path = directory / (
        "%s-%s.txt" % (stamp, safe_pane)
        if int(entry["count"]) == 1
        else "%s-%s-%06d.txt" % (stamp, safe_pane, int(entry["count"]))
    )
    paths = [str(item) for item in entry.get("paths") or [] if str(item)]
    try:
        atomic_write(path, capture)
        if len(paths) >= WALL_MISS_CAPTURES_PER_BANNER:
            # Keep the FIRST sample -- it is the one that dates the miss --
            # and replace only the latest.
            for stale in paths[1:]:
                Path(stale).unlink(missing_ok=True)
            paths = paths[:1]
        paths.append(str(path))
        entry["paths"] = paths
        captures = sorted(
            directory.glob("*.txt"),
            key=lambda item: (item.stat().st_mtime_ns, item.name),
        )
        for stale in captures[:-WALL_MISS_CAPTURES_TOTAL]:
            stale.unlink()
    except OSError as error:
        log.write(
            "Claude wall grammar miss pane=%s capture-write-failed=%s"
            % (pane, error),
            "WARN",
        )
        return
    finally:
        _prune_wall_miss_ledger(ledger)
    if not should_warn:
        return
    entry["warnedAt"] = float(now)
    log.write(
        "Claude wall grammar miss pane=%s capture=%s sightings=%d"
        % (pane, path, int(entry["count"])),
        "WARN",
    )


def claude_limit_fingerprint(
    capture: str,
    history_size: int,
    now: float,
    signatures: Sequence[str] = DEFAULT_CLAUDE_WALL_SIGNATURES,
) -> Optional[str]:
    """Return a stable identity for an exact final Claude quota status pair."""

    del now
    match = _claude_wall_match(capture, signatures)
    if match is None:
        return None
    captured_lines = capture.splitlines()[-CLAUDE_WALL_CAPTURE_LINES:]
    absolute_line = max(0, history_size - len(captured_lines)) + match.banner_index
    material = "%d:%s\n%s" % (
        absolute_line,
        canonical_banner_text(match.banner),
        canonical_banner_text(match.helper),
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _claude_auth_dead_match(
    capture: str, signatures: Sequence[str],
) -> Optional[Tuple[str, str]]:
    """Return only an exact product bullet followed by Claude's idle prompt."""

    status = _final_status_line_above_idle_prompt(capture, 12)
    if status is None:
        return None
    for signature in signatures:
        expected = "● %s" % signature
        if status == expected:
            return expected, signature
    return None


def claude_auth_dead_fingerprint(
    capture: str, history_size: int, signatures: Sequence[str], pane: str = "",
) -> Optional[str]:
    """Fingerprint one exact Claude product auth status line per pane."""

    del history_size
    match = _claude_auth_dead_match(capture, signatures)
    if match is None:
        return None
    return hashlib.sha256(
        ("%s:%s" % (pane, match[0])).encode("utf-8")
    ).hexdigest()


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
            r"dec(?:ember)?)\s+\d{1,2})\s+)?(?:at\s+)?"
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


def _claude_post_reset_at(
    match: Optional[ClaudeWallMatch], now: float,
) -> Optional[float]:
    """Resolve a session clock to the adjacent active or elapsed occurrence."""

    if match is None:
        return None
    return _parse_claude_reset_text(
        match.banner,
        now,
        # A bare clock is an adjacent UI deadline, not a recurring daily
        # schedule. The product-kind cap selects the session (5h) or weekly
        # usage/Fable (7d, today's occurrence) interpretation.
        _claude_unknown_wall_cap(match.kind),
    )


def _claude_adjacent_reset_at(
    capture: str,
    now: float,
    signatures: Sequence[str] = DEFAULT_CLAUDE_WALL_SIGNATURES,
) -> Optional[float]:
    """Parse the reset declared by the exact matched Claude wall banner."""

    match = _claude_wall_match(capture, signatures)
    return _parse_claude_reset_text(match.banner, now) if match else None


def claude_limit_reset_at(
    capture: str,
    now: float,
    log: Optional[Log] = None,
    signatures: Sequence[str] = DEFAULT_CLAUDE_WALL_SIGNATURES,
) -> Optional[float]:
    """Parse the matched Claude reset without fabricating a deadline."""

    match = _claude_wall_match(capture, signatures)
    if match is None:
        return None
    parsed = _parse_claude_reset_text(match.banner, now)
    if parsed is not None:
        return parsed
    if log is not None:
        log.write("Claude wall reset=unparsed; no reset deadline recorded", "WARN")
    return None


def _config_dir_from_open_credentials(
    paths: Sequence[str],
) -> Tuple[Optional[str], bool]:
    """Return one held credential home and whether the evidence was ambiguous."""

    homes = set()
    for raw_path in paths:
        path = Path(raw_path)
        if path.name != ".credentials.json":
            continue
        try:
            homes.add(str(path.resolve().parent))
        except (OSError, RuntimeError, ValueError):
            continue
    return (next(iter(homes)), False) if len(homes) == 1 else (None, len(homes) > 1)


def _linux_claude_process_argv(pid: str) -> Optional[Tuple[List[str], str]]:
    """Linux-only process metadata adapter (kept separate from the mac path)."""

    try:
        argv = [part.decode("utf-8", "surrogateescape") for part in
                (CLAUDE_PROC_ROOT / pid / "cmdline").read_bytes().split(b"\0") if part]
    except OSError:
        return None
    if not argv or Path(argv[0]).name.lower() != "claude":
        return None
    try:
        environ = (CLAUDE_PROC_ROOT / pid / "environ").read_bytes().split(b"\0")
    except OSError:
        environ = []
    config_dir = next((entry.split(b"=", 1)[1].decode("utf-8", "surrogateescape")
                       for entry in environ if entry.startswith(b"CLAUDE_CONFIG_DIR=")), None)
    if not config_dir:
        config_dir, ambiguous = _config_dir_from_open_credentials(
            _linux_claude_open_paths(pid)
        )
        if ambiguous:
            return None
    return argv, str(Path(config_dir or "~/.claude").expanduser().resolve())


def _macos_claude_process_argv(pid: str) -> Optional[Tuple[List[str], str]]:
    """macOS-only process metadata adapter; macOS has no /proc."""

    comm_code, comm, _ = run_command(["ps", "-o", "comm=", "-p", pid], timeout=5)
    if comm_code != 0 or Path(comm.strip()).name.lower() != "claude":
        return None
    code, output, _ = run_command(["ps", "eww", "-o", "command=", "-p", pid], timeout=5)
    parts: List[str] = []
    if code == 0 and output.strip():
        try:
            parts = shlex.split(output.strip())
        except ValueError:
            parts = []
    command_index = next((index for index, part in enumerate(parts)
                          if Path(part).name.lower() == "claude"), None)
    config_dir = next((part.split("=", 1)[1] for part in parts
                       if part.startswith("CLAUDE_CONFIG_DIR=")), None)
    if not config_dir:
        config_dir, ambiguous = _config_dir_from_open_credentials(
            _macos_claude_open_paths(pid)
        )
        if ambiguous:
            return None
    config_dir = config_dir or "~/.claude"
    argv = parts[command_index:] if command_index is not None else ["claude"]
    return argv, str(Path(config_dir).expanduser().resolve())


def _claude_process_argv(
    pid: str, inventory: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Optional[Tuple[List[str], str]]:
    if inventory is not None:
        row = _inventory_row(inventory, pid)
        argv = row.get("argv") or []
        if isinstance(argv, str):
            argv = [argv]
        if not isinstance(argv, (list, tuple)):
            return None
        argv = [str(part) for part in argv]
        if not argv or Path(argv[0]).name.lower() != "claude":
            return None
        environment = row.get("environment") or []
        if isinstance(environment, str):
            environment = [environment]
        config_dir = next(
            (
                str(entry).split("=", 1)[1]
                for entry in environment
                if str(entry).startswith("CLAUDE_CONFIG_DIR=")
            ),
            "",
        )
        if not config_dir:
            config_dir, ambiguous = _config_dir_from_open_credentials(
                _claude_open_paths(pid, inventory)
            )
            if ambiguous:
                return None
        return argv, str(Path(config_dir or "~/.claude").expanduser().resolve())
    if sys.platform.startswith("linux"):
        return _linux_claude_process_argv(pid)
    if sys.platform == "darwin":
        return _macos_claude_process_argv(pid)
    return None


def _claude_resume_uuid(argv: Sequence[str]) -> Optional[str]:
    for index, argument in enumerate(argv):
        candidate = argv[index + 1] if argument == "--resume" and index + 1 < len(argv) \
            else argument.split("=", 1)[1] if argument.startswith("--resume=") else ""
        if CLAUDE_UUID_RE.fullmatch(candidate):
            return candidate.lower()
    return None


def _pane_claude_info(
    pane_pid: str, inventory: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Optional[Dict[str, Any]]:
    # tmux has already asserted that the pane's foreground command is Claude.
    # Resolve only the pane PID itself or one unique direct Claude child: a
    # background/grandchild process must never lend its credentials to the pane.
    own = _claude_process_argv(pane_pid, inventory)
    candidates: List[Tuple[str, List[str], str]] = []
    if own is not None:
        candidates.append((pane_pid, own[0], own[1]))
    else:
        child_candidates = _direct_child_pids(pane_pid, inventory)
        for pid in child_candidates:
            info = _claude_process_argv(pid, inventory)
            if info is not None:
                candidates.append((pid, info[0], info[1]))
    if len(candidates) != 1:
        return None
    pid, argv, home = candidates[0]
    session_id = _claude_resume_uuid(argv)
    direct_children = _direct_child_pids(pid, inventory)
    return {"home": home, "sessionId": session_id or "",
            "sessionIdSource": "argv" if session_id else "", "pids": [pid] + direct_children,
            "claudePid": pid, "directChildPids": direct_children}


def _direct_child_pids(
    pid: str, inventory: Optional[Dict[str, Dict[str, Any]]] = None,
) -> List[str]:
    if inventory is not None:
        return [
            str(raw_pid)
            for raw_pid, row in inventory.items()
            if isinstance(row, dict)
            and str(raw_pid).isdigit()
            and str((row or {}).get("parent") or "") == pid
        ]
    code, output, _ = run_command(["pgrep", "-P", pid], timeout=5)
    return [item for item in output.split() if item.isdigit()] if code == 0 else []


def _linux_resume_open_paths(
    pid: str, proc_root: Optional[Path] = None,
) -> Optional[List[str]]:
    root = proc_root or CLAUDE_PROC_ROOT
    try:
        return [os.readlink(str(entry)) for entry in (root / pid / "fd").iterdir()]
    except OSError:
        return None


def _linux_claude_open_paths(pid: str) -> List[str]:
    return _linux_resume_open_paths(pid) or []


def _macos_claude_open_paths(pid: str) -> List[str]:
    lsof = shutil.which("lsof") or "/usr/sbin/lsof"
    code, output, _ = run_command([lsof, "-p", pid, "-Fn"], timeout=10)
    return [line[1:] for line in output.splitlines() if code == 0 and line.startswith("n")]


def _claude_open_paths(
    pid: str, inventory: Optional[Dict[str, Dict[str, Any]]] = None,
) -> List[str]:
    if inventory is not None:
        row = _inventory_row(inventory, pid)
        paths = (
            row.get("open_paths")
            or row.get("openPaths")
            or row.get("fd_paths")
            or row.get("fds")
            or []
        )
        if isinstance(paths, str):
            paths = [paths]
        return [str(path) for path in paths if isinstance(path, (str, Path))]
    if sys.platform.startswith("linux"):
        return _linux_claude_open_paths(pid)
    if sys.platform == "darwin":
        return _macos_claude_open_paths(pid)
    return []


def _uuid_from_open_claude_jsonl(
    paths: Sequence[str], config_dir: str
) -> Tuple[str, Optional[str], Optional[str]]:
    """Return one unique held transcript, refusing instead of guessing."""

    try:
        projects = (Path(config_dir).expanduser().resolve() / "projects").resolve()
    except (OSError, RuntimeError, ValueError):
        return "", None, None
    candidates: Dict[str, str] = {}
    for raw_path in paths:
        path = Path(raw_path)
        found = CLAUDE_UUID_RE.search(path.name[:-6]) if path.name.endswith(".jsonl") else None
        if found is None:
            continue
        try:
            resolved = path.resolve()
            resolved.relative_to(projects)
            candidates[str(resolved)] = found.group(0).lower()
        except (OSError, RuntimeError, ValueError):
            continue
    if len(candidates) > 1:
        return "ambiguous-uuid", None, None
    if not candidates:
        return "", None, None
    path, session_id = next(iter(candidates.items()))
    return "jsonl", session_id, path


def claude_live_uuid(
    hit: Dict[str, Any], log: Log, allow_cached: bool = False,
    rescan_children: bool = False,
    inventory_source: Optional[Callable[[], Dict[str, Dict[str, Any]]]] = None,
) -> Tuple[str, Optional[str]]:
    """Resolve a pane UUID from the live process before consulting Forge state."""

    del log
    if allow_cached:
        existing = str(hit.get("sessionId") or "")
        source = str(hit.get("sessionIdSource") or "")
        if source in ("argv", "jsonl-linux", "jsonl-macos") and CLAUDE_UUID_RE.fullmatch(existing):
            return source, existing.lower()
        # The watcher records no UUID when it cannot prove one.  It must not
        # start an extra process scan merely to enrich an observation; the
        # resume path below does the mandatory live revalidation.
        return "", None
    cached_id = str(hit.get("sessionId") or "").lower()
    if not CLAUDE_UUID_RE.fullmatch(cached_id):
        cached_id = ""
    # A supplied fixture is the complete live process table.  Take one fresh
    # snapshot for this authorization decision and never fall through to the
    # host's pid, argv, environment, cwd, or fd tables.
    inventory = (
        (inventory_source() if callable(inventory_source) else inventory_source) or {}
        if inventory_source is not None else None
    )
    pids = [str(pid) for pid in hit.get("pids", []) if str(pid).isdigit()]
    claude_pid = str(hit.get("claudePid") or (pids[0] if pids else ""))
    home = str(hit.get("home") or "")
    # The hit is an observation, never authority for a destructive resume.
    # Rescan the parent and its *current* direct children together: a cached
    # JSONL can have moved, and an early parent return used to hide a child's
    # conflicting descriptor.
    live_pids = [claude_pid] if claude_pid.isdigit() else []
    # The observation's child list can be stale by the time a replacement is
    # authorized. Rescan the parent's current direct children on this
    # destructive path, then validate every live argv/descriptor together.
    if claude_pid.isdigit() and rescan_children:
        live_pids.extend(
            _direct_child_pids(claude_pid, inventory)
            if inventory is not None else _direct_child_pids(claude_pid)
        )
    else:
        live_pids.extend(
            str(pid) for pid in hit.get("directChildPids", [])
            if str(pid).isdigit()
        )
    live_pids = list(dict.fromkeys(pid for pid in live_pids if pid.isdigit()))
    argv_ids: set = set()
    for pid in live_pids:
        info = (
            _claude_process_argv(pid, inventory)
            if inventory is not None else _claude_process_argv(pid)
        )
        if info is None:
            continue
        argv, process_home = info
        home = process_home or home
        session_id = _claude_resume_uuid(argv)
        if session_id:
            argv_ids.add(session_id)
    if not home:
        return "", None
    paths = [
        path for pid in live_pids
        for path in (
            _claude_open_paths(pid, inventory)
            if inventory is not None else _claude_open_paths(pid)
        )
    ]
    status, session_id, jsonl_path = _uuid_from_open_claude_jsonl(paths, home)
    if status == "ambiguous-uuid":
        return status, None
    candidates = set(argv_ids)
    if session_id:
        candidates.add(session_id)
    if len(candidates) > 1:
        return "ambiguous-uuid", None
    if not candidates:
        return "", None
    resolved = next(iter(candidates))
    if cached_id and cached_id != resolved:
        return "changed-uuid", None
    if session_id:
        hit["jsonlPath"] = jsonl_path or ""
        return ("jsonl-linux" if sys.platform.startswith("linux") else "jsonl-macos"), resolved
    if argv_ids:
        return "argv", resolved
    return "", None


def claude_registry_uuid(hit: Dict[str, Any], watcher: Dict[str, Any]) -> Optional[str]:
    """Fall back only to one unambiguous Forge session/window/cwd UUID pin."""

    configured = watcher.get("registryPath")
    path = Path(str(configured)).expanduser() if configured else Path.home() / ".config/forge/registry.tsv"
    try:
        rows = [line.split("\t") for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    except OSError:
        return None
    matches = []
    for row in rows:
        if len(row) < 4 or row[0] != str(hit.get("session") or "") or row[1] != str(hit.get("window") or ""):
            continue
        if hit.get("cwd") and row[2] != str(hit["cwd"]):
            continue
        if CLAUDE_UUID_RE.fullmatch(row[3].strip()):
            matches.append(row[3].strip().lower())
    return matches[0] if len(set(matches)) == 1 else None


def refresh_forge_registry(
    hit: Dict[str, Any], session_id: str, source: str,
    state: Dict[str, Any], log: Log,
) -> None:
    """Persist a live-process UUID through Forge's canonical registry writer."""

    pane = str(hit.get("pane") or "")
    session = str(hit.get("session") or "")
    window = str(hit.get("window") or "")
    cwd = str(hit.get("cwd") or "")
    if not pane or not session or not window or not cwd:
        log.write(
            "Claude registry upsert skipped pane=%s source=%s: tmux metadata missing"
            % (pane or "?", source),
            "WARN",
        )
        return
    pane_state = state.setdefault("claudePanes", {}).setdefault(pane, {})
    if pane_state.get("registryUuid") == session_id:
        return
    updater = str(Path.home() / ".local" / "bin" / "forge-registry-update")
    code, _, stderr = run_command(
        [updater, "--upsert", session, window, cwd, session_id], timeout=15
    )
    if code != 0:
        log.write(
            "Claude registry upsert failed pane=%s source=%s error=%s"
            % (pane, source, stderr.strip()),
            "WARN",
        )
        return
    pane_state["registryUuid"] = session_id
    log.write(
        "Claude registry upsert pane=%s uuid=%s source=%s"
        % (pane, session_id, source)
    )


def scan_claude_panes(
    state: Dict[str, Any], now: float, log: Log,
    inventory_source: Optional[Callable[[], Dict[str, Dict[str, Any]]]] = None,
    config: Optional[Dict[str, Any]] = None,
    pane_inventory: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Turn new Claude in-pane quota banners into account-attributed evidence."""

    panes = state.setdefault("claudePanes", {})
    _prune_claude_wall_hit_tombstones(state, now)
    counters = state.setdefault("operationalCounters", {})
    counters["wall_panes_visible"] = 0
    counters["wall_panes_recognized"] = 0

    code, stdout, stderr = run_command(tmux_argv_scan_claude_panes(), timeout=10)
    if code != 0:
        if any(item in stderr.lower() for item in ("no server running", "failed to connect", "error connecting")):
            panes.clear()
        else:
            log.write("Claude tmux pane scan skipped: %s" % stderr.strip(), "WARN")
        log.write("Claude tmux watcher active panes=0 limitHits=0 newHits=0")
        return []
    inventory = inventory_source() if inventory_source is not None else {}
    auth_signatures = _configured_signatures(
        config, "authDeadSignatures", DEFAULT_CLAUDE_AUTH_DEAD_SIGNATURES
    )
    wall_signatures = _configured_signatures(
        config, "claudeWallSignatures", DEFAULT_CLAUDE_WALL_SIGNATURES
    )
    resume_subject = _resume_subject(config)
    hits: List[Dict[str, Any]] = []
    seen, active, limits = set(), 0, 0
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
        if resume_subject and not _resume_subject_matches(
            {"pane": pane, "session": session}, resume_subject,
        ):
            continue
        if not pane or not pid or Path(foreground).name.lower() != "claude":
            continue
        seen.add(pane)
        info = _pane_claude_info(pid, inventory)
        if info is None:
            continue
        active += 1
        capture_code, capture, _ = run_command(
            tmux_argv_capture_pane(pane, -CLAUDE_WALL_CAPTURE_LINES),
            timeout=10,
        )
        try:
            history_size = int(raw_history)
        except ValueError:
            history_size = 0
        pane_state = panes.setdefault(pane, {})
        previous_capture_digest = str(pane_state.get("lastCaptureDigest") or "")
        previous_capture_at = number(pane_state.get("lastCaptureAt"))
        agent_pid = str(info.get("claudePid") or pid)
        bound_home = str(info.get("home") or "")
        if bound_home:
            try:
                bound_home = str(Path(bound_home).expanduser().resolve())
            except (OSError, RuntimeError, ValueError):
                pass
            pane_state["boundHome"] = bound_home
        base_hit = {
            "pane": pane, "pid": pid, "session": session,
            "window": window, "cwd": cwd, "windowId": window_id,
            "tmuxSessionId": tmux_session_id,
            "paneStartCommand": pane_start,
            "agentPid": agent_pid,
            "agentStartedAt": _inventory_process_start_time(agent_pid, inventory),
            "screenCapture": capture if capture_code == 0 else "",
            "captureDigest": (
                hashlib.sha256(capture.encode("utf-8")).hexdigest()
                if capture_code == 0 else ""
            ),
            # Ephemeral scan authority used by the under-lock nudge
            # reservation. It is never copied into durable state.
            "resumeInventory": inventory,
            "scannedAt": now,
            **info,
        }
        if capture_code == 0:
            pane_state["lastCaptureDigest"] = base_hit["captureDigest"]
            pane_state["lastCaptureAt"] = float(now)
        if capture_code == 0 and _claude_usage_limit_waiting(capture):
            # Option 2 has already been accepted.  This is deliberately not a
            # wall: Claude will retry on either its reset or a later credential
            # handoff, and another injected nudge would only cancel that wait.
            pane_state["wallWaitingHome"] = bound_home
            pane_state["wallWaitingAt"] = float(now)
            state.setdefault("claudeDialogWaitingHomes", {})[bound_home] = float(now)
            for field in (
                "messageFingerprint", "wallFingerprint", "wallResetsAt",
                "consecutiveWallFingerprint", "consecutiveWallSamples",
            ):
                pane_state.pop(field, None)
            subject = str(pane_state.get("wallIncidentSubject") or bound_home)
            if subject:
                resolve_incident(
                    state, "claude", subject, "walled-account", now, log,
                    False, detail="usage-limit dialog is continuing shortly",
                )
            if pane_inventory is not None:
                pane_inventory.append(dict(base_hit, dialogWaiting=True))
            continue
        if bound_home:
            pane_state.pop("wallWaitingHome", None)
            pane_state.pop("wallWaitingAt", None)
            waiting_homes = state.get("claudeDialogWaitingHomes") or {}
            if isinstance(waiting_homes, dict):
                waiting_homes.pop(bound_home, None)
        walked = (
            _claude_tui_status_walk(
                capture.splitlines()[-CLAUDE_WALL_CAPTURE_LINES:],
                wall_signatures,
            )
            if capture_code == 0 else None
        )
        visible_wall = (
            _claude_visible_wall_match(capture, wall_signatures)
            if capture_code == 0 else None
        )
        dialog_match = (
            _claude_usage_limit_dialog_match(capture, wall_signatures)
            if capture_code == 0 else None
        )
        if visible_wall is not None:
            counters["wall_panes_visible"] = int(
                counters.get("wall_panes_visible", 0)
            ) + 1
        if dialog_match is not None or (
            walked is not None and walked.wall_recognition_reason is not None
        ):
            counters["wall_panes_recognized"] = int(
                counters.get("wall_panes_recognized", 0)
            ) + 1
            pane_state["wallRecognitionReason"] = (
                "usage-limit-dialog" if dialog_match is not None
                else walked.wall_recognition_reason
            )
        else:
            pane_state.pop("wallRecognitionReason", None)
        if (
            capture_code == 0
            and visible_wall is not None
            and dialog_match is None
            and (
                walked is None
                or walked.wall_recognition_reason is None
            )
        ):
            _write_wall_miss_capture(
                state, pane, capture, now, log, visible_wall[0],
            )
        if (
            walked is not None
            and walked.wall_match is not None
            and not walked.wall_is_current
            and walked.wall_recognition_reason is not None
        ):
            historical_reset = _parse_claude_reset_text(
                walked.wall_match.banner, now,
            )
            if (
                historical_reset is not None
                and not _claude_reset_is_plausible(
                    walked.wall_match.kind, now, historical_reset,
                )
                and _record_claude_wall_stale_sighting(
                    state, bound_home, walked.wall_match.banner, now,
                )
            ):
                # History never latches or gains a tombstone, but fold 50's
                # stale-sighting telemetry still owns this visible class.
                _increment_operational_counter(
                    state, "claude_wall_stale_banners"
                )
        # The watcher observation must not launch a second process scan merely
        # to enrich evidence. Destructive resume performs the mandatory fresh
        # inventory revalidation immediately before acting.
        source, session_id = claude_live_uuid(base_hit, log, allow_cached=True)
        if session_id:
            base_hit["sessionId"], base_hit["sessionIdSource"] = session_id, source
            refresh_forge_registry(base_hit, session_id, source, state, log)
        auth_fingerprint = (
            claude_auth_dead_fingerprint(
                capture, history_size, auth_signatures, pane
            )
            if capture_code == 0 else None
        )
        if auth_fingerprint is not None:
            goal_signature = "Goal cleared after an unrecoverable error (authentication failed)"
            matched = _claude_auth_dead_match(capture, auth_signatures)
            evidence_hit = {
                **base_hit,
                "fingerprint": auth_fingerprint,
                "authDead": True,
                "goalCleared": bool(matched and matched[1] == goal_signature),
            }
            if pane_inventory is not None:
                pane_inventory.append(dict(evidence_hit))
            if pane_state.get("resumeAttemptFingerprint") == auth_fingerprint:
                # Once this exact status has produced an enforce attempt, do not
                # rebuild it from pane inventory every tick. A changed status
                # fingerprint is new evidence and becomes eligible again.
                continue
            if pane_state.get("authDeadFingerprint") != auth_fingerprint:
                hits.append(evidence_hit)
            pane_state["authDeadFingerprint"] = auth_fingerprint
            continue
        pane_state.pop("authDeadFingerprint", None)
        wall_match = dialog_match or (
            walked.wall_match
            if walked is not None and walked.wall_is_current else None
        )
        fingerprint = (
            claude_limit_fingerprint(
                capture, history_size, now, wall_signatures
            )
            if wall_match is not None else None
        )
        if fingerprint is None:
            if pane_inventory is not None:
                pane_inventory.append(dict(base_hit))
            # Pane truth is the shared final-position matcher finding no
            # current wall pair in a successful capture. It deliberately does
            # not require a bare idle prompt, and it applies to every latch.
            recovery_home = str(pane_state.get("boundHome") or "")
            wall_latch = (
                state.setdefault("providers", {}).setdefault("claude", {})
                .setdefault("walled", {}).get(recovery_home)
            )
            hit_at = (
                number(wall_latch.get("observedAt"))
                if isinstance(wall_latch, dict) else None
            )
            if capture_code == 0 and isinstance(wall_latch, dict):
                digest = base_hit["captureDigest"]
                wall_digest = str(pane_state.get("wallCaptureDigest") or "")
                changed_after_hit = bool(
                    digest
                    and (
                        (wall_digest and digest != wall_digest)
                        or (
                            previous_capture_digest
                            and digest != previous_capture_digest
                            and hit_at is not None
                            and previous_capture_at is not None
                            and previous_capture_at >= hit_at
                        )
                    )
                )
                if changed_after_hit:
                    pane_state["wallRecoveryChanged"] = True
                pane_state["wallRecoveryHome"] = recovery_home
                if pane_state.get("wallRecoveryChanged") is True:
                    pane_state["wallRecoverySamples"] = int(
                        pane_state.get("wallRecoverySamples", 0)
                    ) + 1
            else:
                pane_state.pop("wallRecoveryHome", None)
                pane_state["wallRecoverySamples"] = 0
                pane_state["wallRecoveryChanged"] = False
            if capture_code == 0:
                # A successfully observed non-wall capture is changed pane
                # output and permits a later banner to become new evidence.
                # A capture failure is not evidence and must not erase either
                # the active identity or its tombstone.
                pane_state.pop("messageFingerprint", None)
                pane_state.pop("consecutiveWallFingerprint", None)
                pane_state.pop("consecutiveWallSamples", None)
            continue
        limits += 1
        reset_at = _claude_post_reset_at(wall_match, now)
        base_hit.update({
            "fingerprint": fingerprint,
            "wallStatus": wall_match.banner,
            "wallKind": wall_match.kind,
            "resetsAt": reset_at,
            "postResetNudge": bool(
                reset_at is not None and now >= reset_at
            ),
        })
        if wall_match.kind == CLAUDE_USAGE_LIMIT_DIALOG_KIND:
            base_hit["dialogOptions"] = claude_usage_limit_dialog_options(capture)
        if pane_inventory is not None:
            pane_inventory.append(dict(base_hit))
        # Any returned wall is a new consecutive-evidence run; two later
        # non-wall captures must be consecutive before they can clear it.
        pane_state["wallRecoverySamples"] = 0
        pane_state["wallRecoveryChanged"] = False
        existing_wall = (
            state.setdefault("providers", {}).setdefault("claude", {})
            .setdefault("walled", {}).get(str(pane_state.get("boundHome") or ""))
        )
        if isinstance(existing_wall, dict) and not existing_wall.get("fingerprint"):
            # Fold-34 latches predate hit identity. The first still-visible
            # product banner after reload belongs to that outstanding latch;
            # bind it without moving observedAt so its original cap still
            # consumes it on schedule.
            existing_wall["fingerprint"] = fingerprint
            existing_wall["wallKind"] = wall_match.kind
            existing_wall["wallStatus"] = wall_match.banner
            pane_state.update({
                "wallHome": str(pane_state.get("boundHome") or ""),
                "wallAccountId": str(existing_wall.get("accountId") or ""),
                "wallFingerprint": fingerprint,
                "wallKind": wall_match.kind,
                "wallStatus": wall_match.banner,
                "wallHitAt": existing_wall.get("observedAt"),
                "wallCaptureDigest": str(base_hit.get("captureDigest") or ""),
            })
        existing_deadline = _claude_wall_hit_deadline(existing_wall)
        if (
            isinstance(existing_wall, dict)
            and existing_wall.get("fingerprint") == fingerprint
            and existing_deadline is not None
        ):
            pane_state["wallExpiresAt"] = existing_deadline
        if (
            isinstance(existing_wall, dict)
            and existing_wall.get("fingerprint") == fingerprint
            and existing_deadline is not None
            and now >= existing_deadline
        ):
            # Scanning precedes reconciliation. Retire the evidence here so
            # the matching API deadline or kind cap cannot turn an unchanged
            # transcript into a new hit during that ordering gap.
            _record_claude_wall_hit_tombstone(
                state, str(pane_state.get("boundHome") or ""), existing_wall,
                now,
                "api-deadline"
                if existing_wall.get("resetSource") == "api"
                else "parsed-banner"
                if isinstance(existing_wall.get("resetAt"), (int, float))
                else "kind-cap",
                fingerprint, wall_match.banner, pane_state,
            )
            continue
        pane_deadline = number(pane_state.get("wallExpiresAt"))
        if (
            pane_state.get("wallFingerprint") == fingerprint
            and pane_deadline is not None
            and now >= pane_deadline
        ):
            _record_claude_wall_hit_tombstone(
                state, str(pane_state.get("boundHome") or ""),
                existing_wall or {}, now,
                "api-deadline"
                if isinstance(existing_wall, dict)
                and existing_wall.get("resetSource") == "api"
                else "parsed-banner"
                if isinstance(existing_wall, dict)
                and isinstance(existing_wall.get("resetAt"), (int, float))
                else "kind-cap",
                fingerprint, wall_match.banner, pane_state,
            )
            continue
        hit_hash = _claude_wall_hit_hash(
            str(pane_state.get("boundHome") or ""), wall_match.banner,
        )
        tombstone_entry = (
            (state.get("wallHitTombstones") or {}).get(hit_hash)
            if hit_hash is not None else None
        )
        tombstoned_at = (
            number(tombstone_entry.get("tombstonedAt"))
            if isinstance(tombstone_entry, dict) else None
        )
        new_output_after_tombstone = bool(
            tombstoned_at is not None
            and previous_capture_digest
            and base_hit["captureDigest"]
            and previous_capture_digest != base_hit["captureDigest"]
            and previous_capture_at is not None
            and previous_capture_at <= tombstoned_at < now
        )
        if _claude_wall_hit_is_tombstoned(
            state, str(pane_state.get("boundHome") or ""),
            wall_match.banner, fingerprint, hit_observed_at(base_hit, now),
            new_output_after_tombstone,
        ):
            continue
        if pane_state.get("consecutiveWallFingerprint") == fingerprint:
            consecutive = int(pane_state.get("consecutiveWallSamples", 0)) + 1
        else:
            consecutive = 1
        pane_state["consecutiveWallFingerprint"] = fingerprint
        pane_state["consecutiveWallSamples"] = consecutive
        adjacent_reset_at = reset_at
        last_resort_confirmed = consecutive >= 2 or adjacent_reset_at is not None
        same_wall = pane_state.get("messageFingerprint") == fingerprint
        if same_wall and isinstance(pane_state.get("wallResetsAt"), (int, float)):
            reset_at = float(pane_state["wallResetsAt"])
        else:
            reset_at = adjacent_reset_at or claude_limit_reset_at(
                capture, now, log, wall_signatures
            )
            if reset_at is None:
                pane_state.pop("wallResetsAt", None)
            else:
                pane_state["wallResetsAt"] = reset_at
        if reset_at is not None and now >= reset_at:
            # The preserved transcript still contains the old banner, but its
            # own provider-stated wall has ended. Do not relatch it for another
            # day merely because the historical line remains in scrollback.
            _record_claude_wall_hit_tombstone(
                state, str(pane_state.get("boundHome") or ""),
                existing_wall or {}, now, "parsed-banner",
                fingerprint, wall_match.banner, pane_state,
            )
            for field in (
                "messageFingerprint", "wallFingerprint", "wallAccountId",
                "wallIncidentSubject", "wallResetsAt",
                "consecutiveWallFingerprint", "consecutiveWallSamples",
            ):
                pane_state.pop(field, None)
            continue
        if (
            reset_at is not None
            and not _claude_reset_is_plausible(wall_match.kind, now, reset_at)
        ):
            # A rolled clock past the product window means the banner is old
            # transcript text, not a wall that starts now.
            if _record_claude_wall_stale_sighting(
                state, str(pane_state.get("boundHome") or ""),
                wall_match.banner, now,
            ):
                _increment_operational_counter(
                    state, "claude_wall_stale_banners"
                )
            stale_latch = {
                "observedAt": now,
                "resetAt": reset_at,
                "fingerprint": fingerprint,
                "wallKind": wall_match.kind,
                "wallStatus": wall_match.banner,
            }
            # The pane identity IS consumed here. This fingerprint is
            # per-capture, so consuming it freezes nothing: only an unchanged
            # transcript is barred, and it is barred for good -- otherwise the
            # same frozen pane relatches the next day, when the banner's rolled
            # clock finally looks plausible.
            _record_claude_wall_hit_tombstone(
                state, str(pane_state.get("boundHome") or ""), stale_latch,
                now, "implausible-reset", fingerprint, wall_match.banner,
                pane_state,
            )
            pane_state.pop("messageFingerprint", None)
            pane_state.pop("wallResetsAt", None)
            pane_state.pop("consecutiveWallFingerprint", None)
            pane_state.pop("consecutiveWallSamples", None)
            continue
        # Do not consume a banner here. A process can expose its transcript
        # before lsof catches up; it remains actionable until Claude answers.
        # `resume_claude_panes` applies the destructive-action debounce.
        if not same_wall:
            _increment_claude_wall_hit_counters(state, wall_match.kind)
            if wall_match.kind == CLAUDE_USAGE_LIMIT_DIALOG_KIND:
                _increment_operational_counter(state, "wall_dialog_seen")
        pane_state["messageFingerprint"] = fingerprint
        hit = {**base_hit, "fingerprint": fingerprint,
               "resetsAt": reset_at,
               "lastResortConfirmed": last_resort_confirmed,
               "wallKind": wall_match.kind,
               "wallStatus": wall_match.banner,
               "newOutputAfterTombstone": new_output_after_tombstone}
        bound_home = str(pane_state.get("boundHome") or hit.get("home") or "")
        try:
            bound_home = str(Path(bound_home).expanduser().resolve())
        except (OSError, RuntimeError, ValueError):
            pass
        binding = (state.get("claudeLaneBindings") or {}).get(bound_home)
        # A repeated scan of the same fingerprint must retain its first
        # provider-verified owner even after that home receives another account.
        digest = (
            pane_state.get("accountDigest")
            if same_wall and pane_state.get("accountDigest") else
            binding.get("digest") if isinstance(binding, dict) else None
        )
        if digest:
            # This is the durable, per-fingerprint ownership used by policy
            # after a later swap changes a physical home.
            hit["accountDigest"] = digest
            pane_state["accountDigest"] = digest
            pane_state["accountDigestObservedAt"] = now
        hits.append(hit)
    if not resume_subject:
        for pane in list(panes):
            if pane not in seen:
                del panes[pane]
    log.write("Claude tmux watcher active panes=%d limitHits=%d newHits=%d" % (active, limits, len(hits)))
    return hits


def resolve_claude_homes(config: Dict[str, Any]) -> List[str]:
    """Canonical configured Claude config homes in their slot order."""

    raw = config.get("homes") if isinstance(config.get("homes"), list) else []
    homes: List[str] = []
    for candidate in raw:
        if not isinstance(candidate, str) or not candidate.strip():
            continue
        try:
            homes.append(str(Path(candidate).expanduser().resolve()))
        except (OSError, RuntimeError, ValueError):
            continue
    return homes


def _claude_home_wall_latch(
    state: Dict[str, Any], home: str, now: float,
) -> Optional[Dict[str, Any]]:
    """Return a live physical-home wall, including walls without a deadline."""

    if not home:
        return None
    try:
        canonical = str(Path(home).expanduser().resolve())
    except (OSError, RuntimeError, ValueError):
        canonical = str(home)
    raw = (
        state.get("providers", {}).get("claude", {}).get("walled", {})
        if isinstance(state, dict) else {}
    )
    latch = raw.get(canonical) if isinstance(raw, dict) else None
    if not isinstance(latch, dict):
        return None
    reset_at = number(latch.get("resetAt"))
    return latch if reset_at is None or now < reset_at else None


def _claude_walled_slots(
    config: Dict[str, Any], state: Dict[str, Any], now: float,
) -> Dict[str, str]:
    """Map each currently walled configured home back to its physical slot."""

    walled: Dict[str, str] = {}
    for index, home in enumerate(resolve_claude_homes(config), 1):
        latch = _claude_home_wall_latch(state, home, now)
        if latch is not None:
            owner = _claude_digest_account_id(
                state, str(latch.get("accountDigest") or ""), config,
            )
            walled[owner or str(index)] = home
    return walled


def _claude_hit_account_id(
    home: str, snapshot: ProviderSnapshot, config: Dict[str, Any]
) -> Optional[str]:
    """Map a process config home to its cswap slot without guessing broadly."""

    if home in {account.account_id for account in snapshot.accounts}:
        return home
    try:
        canonical = str(Path(home).expanduser().resolve())
    except (OSError, RuntimeError, ValueError):
        return None
    for index, candidate in enumerate(resolve_claude_homes(config), 1):
        if canonical == candidate:
            return str(index)
    # The default current account owns ~/.claude; numbered config homes are the
    # historical per-shell convention used by Forge.  Never infer any other
    # directory, because a false attribution would switch the wrong account.
    default_home = str((Path.home() / ".claude").resolve())
    if canonical == default_home:
        return "1"
    match = re.fullmatch(r"\.claude-(\d+)", Path(canonical).name)
    return match.group(1) if match else None


def _claude_digest_account_id(
    state: Optional[Dict[str, Any]], digest: str, config: Dict[str, Any],
) -> Optional[str]:
    """Resolve a provider-verified digest to its current lane or roster slot."""

    if not digest or not isinstance(state, dict):
        return None
    homes = resolve_claude_homes(config)
    for home, binding in (state.get("claudeLaneBindings") or {}).items():
        if isinstance(binding, dict) and str(binding.get("digest") or "") == digest:
            try:
                return str(homes.index(str(Path(home).resolve())) + 1)
            except (OSError, RuntimeError, ValueError):
                continue
    account = (state.get("claudeLaneAccounts") or {}).get(digest)
    if not isinstance(account, dict) or account.get("location") not in (
        "lane", "home"
    ):
        return None
    slot = account.get("slot")
    return str(slot) if slot not in (None, "") else None


_CLAUDE_UNKNOWN_WALL_CAPS = {
    "session": 5 * 60 * 60.0,
    "usage": 7 * 24 * 60 * 60.0,
    "fable": 7 * 24 * 60 * 60.0,
    # The dialog is the interactive rendering of the five-hour session wall.
    CLAUDE_USAGE_LIMIT_DIALOG_KIND: 5 * 60 * 60.0,
}
WALL_HIT_TOMBSTONE_SECONDS = 14 * 24 * 60 * 60.0
WALL_HIT_TOMBSTONES_PER_HOME = 64
WALL_HIT_TOMBSTONE_CONSUMED_LIMIT = 64
WALL_HIT_TOMBSTONE_REASONS = frozenset((
    "api-deadline", "implausible-reset", "kind-cap", "operator-clear",
    "pane-truth", "parsed-banner", "fable-headroom",
))
WALL_STALE_SIGHTINGS_PER_HOME = 64


def _increment_claude_wall_hit_counters(
    state: Dict[str, Any], wall_kind: Any,
) -> None:
    """Count one wall hit in the total and in its product-kind bucket."""

    _increment_operational_counter(state, "claude_wall_hits")
    kind = str(wall_kind or "").lower()
    if kind in _CLAUDE_UNKNOWN_WALL_CAPS:
        _increment_operational_counter(state, "claude_wall_hits_%s" % kind)


def _claude_unknown_wall_cap(wall_kind: Any) -> float:
    """Bound legacy kind-less latches conservatively at the longest cap."""

    return _CLAUDE_UNKNOWN_WALL_CAPS.get(
        str(wall_kind or "").lower(), 7 * 24 * 60 * 60.0,
    )


def _claude_reset_is_plausible(
    wall_kind: Any, observed_at: Any, reset_at: Any,
) -> bool:
    """Bound a banner deadline to its product window from the hit instant."""

    observed = number(observed_at)
    reset = number(reset_at)
    if observed is None or reset is None:
        return False
    return observed <= reset <= observed + _claude_unknown_wall_cap(wall_kind)


def _drop_claude_auth_dead_latch(
    provider_state: Dict[str, Any], slot: str,
) -> None:
    """Retire one provider-scoped auth-dead latch owned by a live wall."""

    for name in ("auth_dead_accounts", "auth_dead_at"):
        nested = provider_state.setdefault(name, {})
        if not isinstance(nested, dict):
            continue
        inner = nested.get("claude")
        if isinstance(inner, dict):
            inner.pop(slot, None)


def _claude_clockless_wall_latch(latch: Any) -> bool:
    """Whether a durable wall is from the self-contained no-clock family."""

    return bool(
        isinstance(latch, dict)
        and number(latch.get("resetAt")) is None
        and CLAUDE_WALL_SELF_HELPER_RE.search(
            canonical_banner_text(latch.get("wallStatus"))
        )
    )


def _claude_wall_hit_deadline(latch: Any) -> Optional[float]:
    """Return the one deadline that consumes a persisted Claude wall hit."""

    if not isinstance(latch, dict):
        return None
    reset_at = number(latch.get("resetAt"))
    if reset_at is not None:
        return reset_at
    if _claude_clockless_wall_latch(latch):
        # No deadline means no deadline. This wall stays authoritative until
        # scoped telemetry supplies its real reset or pane/API evidence clears
        # it; a seven-day guess would violate fold 34's no-invented-clock rule.
        return None
    observed_at = number(latch.get("observedAt"))
    if observed_at is None:
        return None
    return observed_at + _claude_unknown_wall_cap(latch.get("wallKind"))


def _claude_wall_hit_hash(
    home: str, wall_status: str, fingerprint: str = "",
    observed_at: Optional[float] = None,
) -> Optional[str]:
    """Hash the framed home and semantic banner shared by all renderings."""

    del fingerprint, observed_at
    banner = canonical_banner_text(wall_status)
    if not banner:
        return None
    material = json.dumps(
        [str(home), banner], ensure_ascii=False, separators=(",", ":"),
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def hit_observed_at(hit: Dict[str, Any], now: float) -> float:
    """Resolve one hit's observation time, falling back to this tick."""

    observed_at = number(hit.get("observedAt"))
    if observed_at is None:
        observed_at = number(hit.get("scannedAt"))
    return float(observed_at if observed_at is not None else now)


def _fold38_claude_wall_hit_hash(
    home: str, wall_status: str, fingerprint: str = "",
    observed_at: Optional[float] = None,
) -> Optional[str]:
    """Rebuild the fold-38 key while its fourteen-day state ages away."""

    if fingerprint:
        identity = "fingerprint:%s" % fingerprint
    elif observed_at is not None:
        identity = "observedAt:%s" % format(float(observed_at), ".17g")
    else:
        return None
    material = "%s\n%s\n%s" % (home, wall_status.lower(), identity)
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _normalized_claude_wall_consumed(entries: Any) -> List[Dict[str, Any]]:
    """Deduplicate and bound identities consumed by one semantic banner."""

    newest: Dict[Optional[str], Dict[str, Any]] = {}
    if not isinstance(entries, list):
        entries = []
    for raw in entries:
        if not isinstance(raw, dict):
            continue
        raw_fingerprint = raw.get("fingerprint")
        fingerprint = str(raw_fingerprint) if raw_fingerprint else None
        observed_at = number(raw.get("observedAt"))
        candidate = {
            "fingerprint": fingerprint,
            "observedAt": float(observed_at) if observed_at is not None else None,
        }
        prior = newest.get(fingerprint)
        prior_at = (
            number(prior.get("observedAt"))
            if isinstance(prior, dict)
            else None
        )
        if prior is None or (
            observed_at is not None
            and (prior_at is None or observed_at >= prior_at)
        ):
            newest[fingerprint] = candidate
    return sorted(
        newest.values(),
        key=lambda item: (
            number(item.get("observedAt")) is not None,
            number(item.get("observedAt")) or 0.0,
            str(item.get("fingerprint") or ""),
        ),
        reverse=True,
    )[:WALL_HIT_TOMBSTONE_CONSUMED_LIMIT]


def _merge_claude_wall_tombstone_entries(
    first: Any, second: Any,
) -> Dict[str, Any]:
    """Merge two records for one semantic banner identity."""

    left = first if isinstance(first, dict) else {}
    right = second if isinstance(second, dict) else {}
    left_at = number(left.get("tombstonedAt"))
    right_at = number(right.get("tombstonedAt"))
    newest = right if right_at is not None and (
        left_at is None or right_at >= left_at
    ) else left
    tombstoned_at = number(newest.get("tombstonedAt"))
    left_consumed = (
        left.get("consumed") if isinstance(left.get("consumed"), list) else []
    )
    right_consumed = (
        right.get("consumed") if isinstance(right.get("consumed"), list) else []
    )
    return {
        "tombstonedAt": float(tombstoned_at or 0.0),
        "reason": str(newest.get("reason") or "kind-cap"),
        "consumed": _normalized_claude_wall_consumed(
            list(left_consumed) + list(right_consumed)
        ),
    }


def _enforce_claude_wall_hit_tombstone_cap(state: Dict[str, Any]) -> None:
    """Cap stale tombstones without evicting identities visible in panes."""

    tombstones = state.setdefault("wallHitTombstones", {})
    homes = state.setdefault("wallHitTombstoneHomes", {})
    if not isinstance(tombstones, dict) or not isinstance(homes, dict):
        return
    grouped: Dict[str, List[Tuple[str, float]]] = {}
    for hit_hash, home in list(homes.items()):
        entry = tombstones.get(hit_hash)
        if not isinstance(entry, dict):
            homes.pop(hit_hash, None)
            continue
        grouped.setdefault(str(home), []).append((
            str(hit_hash), float(number(entry.get("tombstonedAt")) or 0.0),
        ))
    pane_fingerprints: Dict[str, set] = {}
    visible_banner_hashes = set()
    panes = state.get("claudePanes") or {}
    if isinstance(panes, dict):
        for pane_state in panes.values():
            if not isinstance(pane_state, dict):
                continue
            tracked_fingerprints = set(
                str(pane_state.get(field))
                for field in (
                    "messageFingerprint", "consecutiveWallFingerprint",
                    "wallFingerprint", "expiredWallFingerprint",
                )
                if pane_state.get(field)
            )
            pane_homes = {
                str(pane_state.get(field))
                for field in ("boundHome", "wallHome", "wallRecoveryHome")
                if pane_state.get(field)
            }
            for pane_home in pane_homes:
                pane_fingerprints.setdefault(pane_home, set()).update(
                    tracked_fingerprints
                )
            wall_status = str(pane_state.get("wallStatus") or "")
            if wall_status:
                for pane_home in pane_homes:
                    visible_hash = _claude_wall_hit_hash(pane_home, wall_status)
                    if visible_hash is not None:
                        visible_banner_hashes.add(visible_hash)

    dropped = 0
    over_cap = 0
    for home, entries in grouped.items():
        excess = len(entries) - WALL_HIT_TOMBSTONES_PER_HOME
        if excess <= 0:
            continue
        candidates = []
        for hit_hash, tombstoned_at in entries:
            entry = tombstones.get(hit_hash)
            consumed = _normalized_claude_wall_consumed(
                entry.get("consumed") if isinstance(entry, dict) else []
            )
            protected = hit_hash in visible_banner_hashes or any(
                item.get("fingerprint") in pane_fingerprints.get(home, set())
                for item in consumed
                if item.get("fingerprint")
            )
            if not protected:
                candidates.append((hit_hash, tombstoned_at))
        candidates.sort(key=lambda item: (item[1], item[0]))
        dropped_here = 0
        for hit_hash, _at in candidates[:excess]:
            tombstones.pop(hit_hash, None)
            homes.pop(hit_hash, None)
            dropped += 1
            dropped_here += 1
        if len(entries) - dropped_here > WALL_HIT_TOMBSTONES_PER_HOME:
            over_cap += 1
    if dropped:
        _increment_operational_counter(
            state, "wall_hit_tombstones_dropped", dropped,
        )
    if over_cap:
        _increment_operational_counter(
            state, "wall_hit_tombstones_over_cap", over_cap,
        )


def _record_claude_wall_hit_tombstone(
    state: Dict[str, Any], home: str, latch: Dict[str, Any],
    tombstoned_at: float, reason: str, fingerprint: str = "",
    wall_status: str = "", pane_state: Optional[Dict[str, Any]] = None,
) -> None:
    """Persist one consumed wall outside the ephemeral pane inventory."""

    if reason not in WALL_HIT_TOMBSTONE_REASONS:
        raise ValueError("invalid Claude wall tombstone reason: %s" % reason)
    pane_state = pane_state if isinstance(pane_state, dict) else {}
    identity_fingerprint = str(
        fingerprint
        or latch.get("fingerprint")
        or pane_state.get("wallFingerprint")
        or ""
    )
    identity_status = str(
        wall_status
        or latch.get("wallStatus")
        or pane_state.get("wallStatus")
        or ""
    )
    observation = dict(latch)
    if (
        number(observation.get("observedAt")) is None
        and number(observation.get("scannedAt")) is None
        and number(pane_state.get("wallHitAt")) is not None
    ):
        observation["observedAt"] = pane_state["wallHitAt"]
    observed_at = hit_observed_at(observation, tombstoned_at)
    hit_hash = _claude_wall_hit_hash(
        str(home), identity_status, identity_fingerprint, observed_at,
    )
    if hit_hash is None:
        return
    tombstones = state.setdefault("wallHitTombstones", {})
    incoming = {
        "tombstonedAt": float(tombstoned_at),
        "reason": reason,
        "consumed": [{
            "fingerprint": identity_fingerprint or None,
            "observedAt": float(observed_at) if observed_at is not None else None,
        }],
    }
    tombstones[hit_hash] = _merge_claude_wall_tombstone_entries(
        tombstones.get(hit_hash), incoming,
    )
    homes = state.setdefault("wallHitTombstoneHomes", {})
    if isinstance(homes, dict):
        homes[hit_hash] = str(home)
    _enforce_claude_wall_hit_tombstone_cap(state)
    pane_state.pop("wallHitTombstone", None)
    pane_state.pop("expiredWallFingerprint", None)


def _claude_wall_hit_identity(hit: Dict[str, Any]) -> Tuple[str, str, str]:
    """Resolve the framed home, banner and fingerprint one hit is keyed by."""

    raw_home = str(hit.get("home") or "")
    if not raw_home:
        return "", "", str(hit.get("fingerprint") or "")
    try:
        home = str(Path(raw_home).expanduser().resolve())
    except (OSError, RuntimeError, ValueError):
        home = raw_home
    wall_status = str(hit.get("wallStatus") or "")
    if not wall_status:
        wall_status = next(
            (
                _claude_wall_line(line)
                for line in str(hit.get("screenCapture") or "").splitlines()
                if line.strip()
            ),
            "",
        )
    return home, wall_status, str(hit.get("fingerprint") or "")


def _claude_wall_hit_is_tombstoned_hit(
    state: Dict[str, Any], hit: Dict[str, Any], now: Optional[float] = None,
) -> bool:
    """Return whether one collected pane hit's identity is already consumed."""

    if hit.get("authDead") or not hit.get("home"):
        return False
    home, wall_status, fingerprint = _claude_wall_hit_identity(hit)
    return _claude_wall_hit_is_tombstoned(
        state, home, wall_status, fingerprint,
        hit_observed_at(hit, now if now is not None else time.time()),
        bool(hit.get("newOutputAfterTombstone")),
    )


def _record_claude_wall_stale_sighting(
    state: Dict[str, Any], home: str, wall_status: str, seen_at: float,
) -> bool:
    """Count one stale rejection of this banner; report whether it is the first.

    A stale sighting says a line was rejected once, never that the wall it
    names was consumed, so it is recorded here and NOWHERE in the tombstone
    table: sharing one record let the newest write's reason overwrite a real
    `operator-clear` and void a clearance the operator had just made.
    """

    hit_hash = _claude_wall_hit_hash(str(home), str(wall_status))
    if hit_hash is None:
        return False
    sightings = state.setdefault("wallStaleSightings", {})
    if not isinstance(sightings, dict):
        sightings = {}
        state["wallStaleSightings"] = sightings
    entry = sightings.get(hit_hash)
    first = not isinstance(entry, dict)
    if first:
        entry = {
            "home": str(home),
            "firstSeenAt": float(seen_at),
            "lastSeenAt": float(seen_at),
            "count": 0,
        }
        sightings[hit_hash] = entry
    entry["home"] = str(home)
    entry["lastSeenAt"] = float(seen_at)
    entry["count"] = int(number(entry.get("count")) or 0) + 1
    _enforce_claude_wall_stale_sighting_cap(state, str(home))
    return first


def _enforce_claude_wall_stale_sighting_cap(
    state: Dict[str, Any], home: str,
) -> None:
    """Keep one home's stale record bounded by dropping its oldest sightings."""

    sightings = state.get("wallStaleSightings")
    if not isinstance(sightings, dict):
        return
    owned = [
        (str(key), float(number(entry.get("lastSeenAt")) or 0.0))
        for key, entry in sightings.items()
        if isinstance(entry, dict) and str(entry.get("home") or "") == home
    ]
    excess = len(owned) - WALL_STALE_SIGHTINGS_PER_HOME
    if excess <= 0:
        return
    owned.sort(key=lambda item: (item[1], item[0]))
    for key, _at in owned[:excess]:
        sightings.pop(key, None)


def _prune_claude_wall_stale_sightings(
    state: Dict[str, Any], now: float,
) -> None:
    """Age stale sightings out on the tombstone table's own lifetime."""

    sightings = state.get("wallStaleSightings")
    if not isinstance(sightings, dict):
        return
    for key, entry in list(sightings.items()):
        seen_at = number(entry.get("lastSeenAt")) \
            if isinstance(entry, dict) else None
        if (
            seen_at is None
            or float(now) - float(seen_at) >= WALL_HIT_TOMBSTONE_SECONDS
        ):
            del sightings[key]


def _claude_wall_hit_is_tombstoned(
    state: Dict[str, Any], home: str, wall_status: str,
    fingerprint: str, observed_at: float,
    new_output_after_tombstone: bool = False,
) -> bool:
    """Return whether this exact hit identity is still durably consumed."""

    tombstones = state.get("wallHitTombstones") or {}
    if not isinstance(tombstones, dict):
        return False
    hit_hash = _claude_wall_hit_hash(str(home), str(wall_status))
    entry = tombstones.get(hit_hash) if hit_hash is not None else None
    if not isinstance(entry, dict):
        # Fold 38 keys cannot be re-keyed on load because their values contain
        # no hash preimages. Preserve lookup and lazily re-key a matched hit.
        legacy_keys = (
            _fold38_claude_wall_hit_hash(
                str(home), str(wall_status), str(fingerprint), observed_at,
            ),
            _fold38_claude_wall_hit_hash(
                str(home), str(wall_status), "", observed_at,
            ),
        )
        legacy_key = next(
            (
                key
                for key in legacy_keys
                if key and isinstance(tombstones.get(key), dict)
            ),
            None,
        )
        if legacy_key is None or hit_hash is None:
            return False
        legacy = tombstones.pop(legacy_key)
        homes = state.setdefault("wallHitTombstoneHomes", {})
        if isinstance(homes, dict):
            homes.pop(legacy_key, None)
        incoming = {
            "tombstonedAt": float(number(legacy.get("tombstonedAt")) or 0.0),
            "reason": str(legacy.get("reason") or "kind-cap"),
            "consumed": [{
                "fingerprint": str(fingerprint) or None,
                "observedAt": (
                    float(observed_at) if observed_at is not None else None
                ),
            }],
        }
        tombstones[hit_hash] = _merge_claude_wall_tombstone_entries(
            tombstones.get(hit_hash), incoming,
        )
        if isinstance(homes, dict):
            homes[hit_hash] = str(home)
        _enforce_claude_wall_hit_tombstone_cap(state)
        return True
    consumed = _normalized_claude_wall_consumed(entry.get("consumed"))
    identity = str(fingerprint or "")
    if identity and any(
        item.get("fingerprint") == identity for item in consumed
    ):
        return True
    if (
        not new_output_after_tombstone
        and any(item.get("fingerprint") is None for item in consumed)
    ):
        # An observation-only tombstone has no fingerprint to compare. The
        # semantic key already proves the same canonical banner on the same
        # physical home, so scanner time must not manufacture a new identity.
        return True
    tombstoned_at = number(entry.get("tombstonedAt"))
    if (
        observed_at is not None
        and tombstoned_at is not None
        and float(observed_at) <= tombstoned_at
    ):
        return True
    return bool(identity and observed_at is not None and any(
        item.get("fingerprint") is None
        and number(item.get("observedAt")) is not None
        and float(item["observedAt"]) >= float(observed_at)
        for item in consumed
    ))


def _prune_claude_wall_hit_tombstones(
    state: Dict[str, Any], now: float,
) -> None:
    """Age out consumed-hit proof only after its fourteen-day lifetime."""

    tombstones = state.setdefault("wallHitTombstones", {})
    homes = state.setdefault("wallHitTombstoneHomes", {})
    _prune_claude_wall_stale_sightings(state, now)
    if not isinstance(tombstones, dict):
        return
    for hit_hash, entry in list(tombstones.items()):
        tombstoned_at = (
            number(entry.get("tombstonedAt"))
            if isinstance(entry, dict)
            else None
        )
        if (
            tombstoned_at is not None
            and float(now) - tombstoned_at >= WALL_HIT_TOMBSTONE_SECONDS
        ):
            del tombstones[hit_hash]
            if isinstance(homes, dict):
                homes.pop(hit_hash, None)


def _migrate_fold38_wall_hit_tombstone_table(state: Dict[str, Any]) -> None:
    """Add the fold-39 consumed list once; old keys re-key on first replay."""

    tombstones = state.setdefault("wallHitTombstones", {})
    homes = state.setdefault("wallHitTombstoneHomes", {})
    if not isinstance(tombstones, dict):
        return
    for hit_hash, entry in list(tombstones.items()):
        if not isinstance(entry, dict):
            tombstones.pop(hit_hash, None)
            continue
        if entry.get("reason") == "stale-banner":
            # Fold 49 wrote stale rejections into this table with an empty
            # `consumed` list. Reading one as a tombstone now would freeze its
            # banner for fourteen days, so it leaves this table unconditionally.
            del tombstones[hit_hash]
            seen_at = float(number(entry.get("tombstonedAt")) or 0.0)
            # The key is a one-way hash, so the home map is the only place the
            # framed home can come from. Without it the entry would migrate
            # under home "", where every ownerless sighting shares one bucket
            # and the per-home cap evicts real records for a home nothing owns.
            # A sighting is only a counter's memory: dropping it costs at most
            # one recount, so an underivable home drops the entry.
            home = str(homes.get(hit_hash) or "") if isinstance(homes, dict) else ""
            sightings = state.setdefault("wallStaleSightings", {})
            if home and isinstance(sightings, dict):
                sightings.setdefault(str(hit_hash), {
                    "home": home,
                    "firstSeenAt": seen_at,
                    "lastSeenAt": seen_at,
                    "count": 1,
                })
            if isinstance(homes, dict):
                homes.pop(hit_hash, None)
            continue
        if not isinstance(entry.get("consumed"), list):
            entry["consumed"] = []


def _migrate_legacy_wall_hit_tombstones(state: Dict[str, Any]) -> None:
    """Move fold-35/36 pane tombstones into the durable hit identity map."""

    _migrate_fold38_wall_hit_tombstone_table(state)
    panes = state.setdefault("claudePanes", {})
    if not isinstance(panes, dict):
        return
    for pane, pane_state in list(panes.items()):
        if not isinstance(pane_state, dict):
            continue
        legacy = pane_state.get("wallHitTombstone")
        if isinstance(legacy, dict):
            tombstoned_at = number(legacy.get("expiredAt"))
            if tombstoned_at is not None:
                _record_claude_wall_hit_tombstone(
                    state,
                    str(
                        pane_state.get("boundHome")
                        or pane_state.get("wallHome")
                        or ""
                    ),
                    {
                        "fingerprint": legacy.get("fingerprint"),
                        "wallStatus": legacy.get("wallStatus"),
                        "observedAt": legacy.get("observedAt"),
                    },
                    tombstoned_at,
                    # Legacy state did not retain the deadline source. The
                    # conservative kind-cap label keeps the allowed schema.
                    "kind-cap",
                    pane_state=pane_state,
                )
        pane_state.pop("wallHitTombstone", None)
        pane_state.pop("expiredWallFingerprint", None)
        if str(pane).startswith("wall-tombstone:"):
            del panes[pane]
    _enforce_claude_wall_hit_tombstone_cap(state)


def _matching_claude_wall_api_reset(
    account: AccountSnapshot, wall_kind: Any, hit_at: Any,
    accept_current_telemetry: bool = False,
) -> Optional[float]:
    """Return the scoped API deadline for that exact wall kind.

    Clock-bearing banners keep fold 34's ordering rule: only a provider read
    newer than the banner may repair an unparsed clock. A product banner that
    deliberately carries no clock has no other reset source, so its current
    successful usage telemetry may supply the matching scoped deadline.
    """

    expected_name = {
        "session": "fivehour",
        "usage": "sevenday",
        "fable": "scoped:fable",
    }.get(str(wall_kind or "").lower())
    if (
        expected_name is None
        or not isinstance(hit_at, (int, float))
        or not isinstance(account.observed_at, (int, float))
        or account.error is not None
        or not account.valid_observation
        or (
            not accept_current_telemetry
            and float(account.observed_at) <= float(hit_at)
        )
    ):
        return None
    candidates = [
        float(window.resets_at)
        for window in account.windows
        if window.name.lower() == expected_name
        and isinstance(window.resets_at, (int, float))
        and float(window.resets_at) > float(hit_at)
        and float(window.resets_at)
        <= float(hit_at) + _claude_unknown_wall_cap(wall_kind)
    ]
    return min(candidates) if candidates else None


def _clockless_fable_latch_has_fresh_headroom(
    latch: Dict[str, Any], account: AccountSnapshot, now: float,
    config: Optional[Dict[str, Any]] = None,
) -> bool:
    """Whether authenticated post-wall Fable telemetry proves recovery.

    A clockless Fable banner has no reset clock to wait out.  It remains the
    routing authority until the *same account* later reports enough Fable
    capacity.  The observation and its successful authentication are both
    ordered after the latch, so cached/older usage cannot erase a durable wall.
    """

    hit_at = number(latch.get("observedAt"))
    observed_at = number(account.observed_at)
    authenticated_at = number(account.probe_succeeded_at)
    if (
        not _claude_clockless_wall_latch(latch)
        or str(latch.get("wallKind") or "").lower() != "fable"
        or hit_at is None
        or observed_at is None
        or authenticated_at is None
        or observed_at <= hit_at
        or authenticated_at <= hit_at
        or observed_at > now
        or authenticated_at > now
        or now - observed_at > observation_freshness_seconds(
            config or {}, "claude"
        )
        or now - authenticated_at > observation_freshness_seconds(
            config or {}, "claude"
        )
        or account.error is not None
        or account.probe_error is not None
        or not account.valid_observation
        or not account.credential_usable
    ):
        return False
    # A fresh wall report carried in the snapshot wins over capacity.  In the
    # normal hit path the durable latch has already been updated to that newer
    # observation before reconciliation; this guard also keeps direct callers
    # fail-closed.
    later_wall_at = number(account.limit_observed_at)
    if account.limit_observed and (
        later_wall_at is None or later_wall_at > hit_at
    ):
        return False
    fable = next(
        (window for window in account.windows
         if window.name.lower() == "scoped:fable"),
        None,
    )
    if fable is None:
        return False
    return 100.0 - float(fable.used_percent) >= _claude_fable_floor(config or {})


def _claude_refresh_identity(
    record: Any,
) -> Tuple[str, Optional[float], Optional[float]]:
    """The window one keepalive reservation belongs to.

    A reservation is made at most once per window, across restarts, and the
    window is what the reason names: a wall's observation instant, or an
    access token's expiry deadline. Legacy records carry no reason and are
    wall resets. The two are DISTINCT identities for the same home, so a wall
    reset and a token expiry are separate windows that never silently answer
    for each other.
    """

    if not isinstance(record, dict):
        return ("", None, None)
    return (
        str(record.get("reason") or "wall-reset"),
        number(record.get("wallObservedAt")),
        number(record.get("expiryWindowAt")),
    )


def _claim_claude_refresh_window(
    state: Dict[str, Any], home: str, record: Dict[str, Any],
    log: Optional[Log] = None,
) -> bool:
    """Write one reservation unless this exact window is already claimed.

    One home has one runner, so the record is the slot: a different window
    claims it, the same window never does twice.

    And a RUNNING child is never replaced -- BOUNDED by the same helper that
    bounds pendingness everywhere else. A `requested` record within
    `CLAUDE_REFRESH_PENDING_MAX_SECONDS` means the lock was released and
    `bin/claude-keepalive <home>` was started, so a pending write over it would
    strand that run -- the completion flip matches on the whole window identity
    and would find a record it no longer owns -- and would start a second child
    for a home already being refreshed. Nothing is lost by refusing THAT one:
    both reasons drive the identical child, and if it never answers the orphan
    pass frees the slot within the bound.

    Past the bound there is no child. The record is a crash leftover, and
    refusing for it loses the incoming refresh outright: the wall reset that
    carried it clears its latch either way, so the keepalive it asked for is
    simply dropped, with no counter and no line. The newer window therefore
    TAKES the slot, and takes the leftover's accounting with it --
    `claude_expiry_refresh_orphaned` is counted here exactly as the orphan pass
    would have counted it, because the orphan pass will never see this record:
    `_tick_post_acquisition` persists this replacement in its closing
    `atomic_write(STATE_PATH, ...)` and only then does `tick` call
    `execute_pending_claude_keepalive_refreshes`, which reloads the file. A
    crash before that write leaves the leftover on disk and the orphan pass
    counts it instead, so it is counted once either way, never twice.
    """

    refreshes = state.setdefault("claudeKeepaliveRefreshes", {})
    if not isinstance(refreshes, dict):
        refreshes = {}
        state["claudeKeepaliveRefreshes"] = refreshes
    current = refreshes.get(home)
    if _claude_refresh_identity(current) == _claude_refresh_identity(record):
        return False
    if (
        # Both pending statuses, so a `requested` cannot strand a `requested`
        # either if a future caller ever writes one through the claim.
        record.get("status") in _CLAUDE_REFRESH_IN_FLIGHT
        and isinstance(current, dict)
        and current.get("status") == "requested"
        and _claude_refresh_is_pending(
            current, number(record.get("requestedAt")) or 0.0
        )
    ):
        return False
    if isinstance(current, dict) and current.get("status") == "requested":
        _increment_operational_counter(
            state, "claude_expiry_refresh_orphaned"
        )
        if log is not None:
            log.write(
                "Claude keepalive refresh never answered home=%s reason=%s - "
                "orphaned by the newer %s window claiming the slot"
                % (
                    home,
                    current.get("reason") or "wall-reset",
                    record.get("reason") or "wall-reset",
                ),
                "WARN",
            )
    refreshes[home] = record
    return True


def _request_claude_keepalive_refresh(
    state: Dict[str, Any], home: str, latch: Dict[str, Any], now: float,
    log: Optional[Log] = None,
) -> None:
    """Durably reserve one post-lock server keepalive refresh."""

    if not _claim_claude_refresh_window(state, home, {
        "requestedAt": float(now),
        "reason": "wall-reset",
        "wallObservedAt": number(latch.get("observedAt")),
        "status": "reserved",
    }, log):
        return
    record_operational_event(
        state, "claude-keepalive-refresh", now, "claude", home,
    )


# Claude Code refreshes after its next API request reports expiry; it does not
# trust expiresAt as a trigger. Run the keepalive just after expiry instead of
# spending it ten minutes early as a no-op.
CLAUDE_TOKEN_EXPIRY_GRACE_SECONDS = 30.0
CLAUDE_EXPIRY_REFRESH_RETRY_DELAYS = (60.0, 120.0, 240.0)
_CLAUDE_REFRESH_IN_FLIGHT = ("reserved", "requested")
# The keepalive child's own bound, and its ONE owner: the runner waits exactly
# this long, and pendingness is measured against the same number so the two can
# never drift apart.
CLAUDE_KEEPALIVE_RUNNER_TIMEOUT = 120.0
# PENDINGNESS IS TIME-BOUNDED. A reservation is promoted to `requested`, the
# lock is released, and the child runs; a daemon killed in that window leaves
# `requested` on disk with nobody to re-claim it, and re-reservation cannot
# heal it because the credential never moved and the window identity is
# unchanged. Unbounded, that record holds the invisible gate closed FOREVER and
# makes `account-unusable` unreachable for the home -- the alert this machinery
# exists to protect, disabled by the machinery. A record older than the run it
# describes (the runner's timeout plus one tick, the poll floor) has answered
# by absence.
CLAUDE_REFRESH_PENDING_MAX_SECONDS = CLAUDE_KEEPALIVE_RUNNER_TIMEOUT + 60.0


def _claude_refresh_is_pending(record: Any, now: float) -> bool:
    """Is this reservation still the run it describes?

    One owner for the bound, read by the invisible gate and by the runner's
    orphan pass, so the gate can never call pending what the runner has
    already given up on.

    The age is ABSOLUTE. `now - requestedAt` alone is bounded only from above,
    so a stamp from the FUTURE -- the wall clock stepped backwards after the
    record was persisted, a bad RTC corrected by NTP at boot or a VM snapshot
    restore -- read as a young record until the clock caught up, holding the
    invisible gate closed AND keeping the orphan pass away from it for the
    whole skew, with no counter and no WARN. Either side of the bound the
    refresh has answered by absence.
    """

    if not isinstance(record, dict):
        return False
    if record.get("status") not in _CLAUDE_REFRESH_IN_FLIGHT:
        return False
    requested_at = number(record.get("requestedAt"))
    if requested_at is None:
        # A record with no readable clock cannot be aged, and reading it as
        # brand new would make it pending forever. Fail OPEN.
        return False
    return abs(float(now) - requested_at) <= (
        CLAUDE_REFRESH_PENDING_MAX_SECONDS
    )


def _claude_home_token_expiry(home: str) -> Tuple[Optional[float], bool]:
    """Read one home's access-token deadline and whether it can be refreshed.

    The refresh token never leaves this boundary: only its PRESENCE is
    reported, because a home with no refresh token has nothing the keepalive
    could repair and must fall through to the ordinary unusable path.
    """

    try:
        payload = load_private_json(Path(home) / ".credentials.json")
    except (OSError, ValueError):
        return None, False
    oauth = payload.get("claudeAiOauth") if isinstance(payload, dict) else None
    oauth = (
        oauth if isinstance(oauth, dict)
        else payload if isinstance(payload, dict) else {}
    )
    refresh = oauth.get("refreshToken") or oauth.get("refresh_token")
    refreshable = bool(isinstance(refresh, str) and refresh)
    expires = oauth.get("expiresAt") or oauth.get("expires_at")
    if not isinstance(expires, (int, float)):
        return None, refreshable
    expiry = (
        float(expires) / 1000.0 if float(expires) > 10_000_000_000
        else float(expires)
    )
    return expiry, refreshable


def _request_claude_expiry_refresh(
    state: Dict[str, Any], home: str, expires_at: float, now: float,
    log: Optional[Log] = None,
) -> bool:
    """Reserve one refresh per expiry window; report whether this call made it.

    The reservation is the fold-44 record, so the post-lock runner already
    owns execution and the `requested` state is crash-safe. The window is the
    `(reason, wall observation, expiry deadline)` identity shared with the
    wall-reset path: one deadline earns exactly one request, it survives a
    restart because the record is durable state, and a wall reset for the same
    home is a different window that neither cancels this one nor stands in for
    it.
    """

    if not _claim_claude_refresh_window(state, home, {
        "requestedAt": float(now),
        "expiryWindowAt": float(expires_at),
        "reason": "token-expiry",
        "status": "reserved",
    }, log):
        return False
    record_operational_event(
        state, "claude-expiry-refresh", now, "claude", home,
    )
    return True


def request_claude_expiry_refreshes(
    config: Dict[str, Any], state: Dict[str, Any], now: float,
    log: Optional[Log] = None,
) -> set:
    """Reserve a keepalive refresh for every home whose token is about to die.

    An expiring access token with a live refresh token is work the daemon
    owes, not an unusable account: it is repaired here, BEFORE any
    invisible/unusable classification can start a clock on it. A walled home
    is excluded because the wall path already owns its refresh at reset, and
    an auth-dead home is excluded because its credential is already known bad.
    Returns the slots whose refresh is still in flight, so the invisible clock
    starts only once a refresh has actually failed.
    """

    homes = resolve_claude_homes(config)
    walled_homes = set(_claude_walled_slots(config, state, now).values())
    auth_dead = policy_state(
        state.get("providers", {}).get("claude", {})
    ).auth_dead_accounts.get("claude", {})
    pending = set()
    for index, home in enumerate(homes, 1):
        slot = str(index)
        if home in walled_homes or slot in auth_dead:
            continue
        expiry, refreshable = _claude_home_token_expiry(home)
        if expiry is None or not refreshable:
            continue
        if float(now) < expiry + CLAUDE_TOKEN_EXPIRY_GRACE_SECONDS:
            continue
        if _request_claude_expiry_refresh(state, home, expiry, now, log):
            # Intent, not work: `claude_expiry_refreshes` counts the refreshes
            # that actually COMPLETED, on the runner's completion flip. The two
            # numbers diverging is the signal that reservations are not turning
            # into runs.
            _increment_operational_counter(
                state, "claude_expiry_refreshes_reserved"
            )
            if log is not None:
                log.write(
                    "Claude access token expiring home=%s at=%s - keepalive "
                    "refresh reserved" % (home, utc_stamp(expiry))
                )
        record = (state.get("claudeKeepaliveRefreshes") or {}).get(home)
        if (
            isinstance(record, dict)
            # Only THIS window gates the invisible clock. A wall-reset
            # reservation belongs to the wall's own diagnosis, and the clock
            # lifts the moment this refresh answers -- success or failure.
            and record.get("reason") == "token-expiry"
            # ...or the moment it stops being able to answer: past the
            # bound -- in EITHER direction, so a stamp from a clock that
            # stepped backwards cannot hold the gate for the whole skew -- the
            # refresh has answered by absence and the home's own clock resumes,
            # so a daemon killed mid-refresh cannot disable the alert.
            and _claude_refresh_is_pending(record, now)
        ):
            pending.add(slot)
    return pending


def _claude_keepalive_runner() -> Path:
    """Resolve the tracked wall observer, then the installed systemd path."""

    keepalive = REPO_DIR / "bin" / "claude-keepalive"
    if not keepalive.exists():
        keepalive = Path.home() / ".local" / "bin" / "claude-keepalive"
    return keepalive


def _orphan_expired_claude_refresh_requests(
    persisted: Dict[str, Any], state: Dict[str, Any], now: float,
    log: Optional[Log] = None,
) -> bool:
    """Answer, by absence, every `requested` record older than its own run.

    A `requested` record means the lock was released and the child was started.
    A daemon killed there leaves it on disk with nobody to re-claim it -- and
    while it stays pending the invisible gate never lifts, so
    `account-unusable` is unreachable for that home forever. Past the bound the
    record is marked `orphaned`: not pending, so the clock resumes; NOT a
    credential failure (`auth-401` belongs to a refresh that RAN and failed --
    here the daemon died and the credential was never judged); and still
    claimed, so the same window is never re-run or re-reserved.
    """

    refreshes = persisted.setdefault("claudeKeepaliveRefreshes", {})
    if not isinstance(refreshes, dict):
        return False
    orphaned = False
    for home, record in refreshes.items():
        if not isinstance(record, dict) or record.get("status") != "requested":
            continue
        if _claude_refresh_is_pending(record, now):
            continue
        orphaned = True
        record["status"] = "orphaned"
        record["orphanedAt"] = float(now)
        _increment_operational_counter(
            persisted, "claude_expiry_refresh_orphaned"
        )
        _increment_operational_counter(state, "claude_expiry_refresh_orphaned")
        state.setdefault("claudeKeepaliveRefreshes", {})[str(home)] = dict(record)
        if log is not None:
            log.write(
                "Claude keepalive refresh never answered home=%s reason=%s - "
                "orphaned; the account's own clock resumes"
                % (home, record.get("reason") or "wall-reset"),
                "WARN",
            )
    return orphaned


def execute_pending_claude_keepalive_refreshes(
    state: Dict[str, Any], log: Optional[Log] = None,
    now: Optional[float] = None,
) -> None:
    """Claim durable reset refreshes, then execute them without the tick lock.

    The child can call ``subswitchctl wall-hit``, so it must never run while
    the tick owns ``control.lock``.
    """

    moment = time.time() if now is None else float(now)
    while True:
        handle = acquire_control_lock()
        try:
            persisted = merge_state(load_json(STATE_PATH, {}))
            orphaned = _orphan_expired_claude_refresh_requests(
                persisted, state, moment, log,
            )
            refreshes = persisted.setdefault("claudeKeepaliveRefreshes", {})
            claimed = next(
                (
                    (str(home), dict(record))
                    for home, record in refreshes.items()
                    if (
                        isinstance(record, dict)
                        and record.get("status") == "reserved"
                        and (
                            number(record.get("nextAttemptAt")) is None
                            or number(record.get("nextAttemptAt")) <= moment
                        )
                    )
                ),
                None,
            )
            if claimed is None:
                # The flip still has to reach disk on a tick with nothing to
                # run, or the next restart reads `requested` again.
                if orphaned:
                    _write_control_state(persisted)
                return
            home, record = claimed
            record["status"] = "requested"
            record.pop("nextAttemptAt", None)
            refreshes[home] = record
            _write_control_state(persisted)
            state.setdefault("claudeKeepaliveRefreshes", {})[home] = dict(record)
        finally:
            release_control_lock(handle)

        code, _stdout, stderr = run_command(
            [str(_claude_keepalive_runner()), home],
            timeout=CLAUDE_KEEPALIVE_RUNNER_TIMEOUT,
        )

        handle = acquire_control_lock()
        try:
            persisted = merge_state(load_json(STATE_PATH, {}))
            current = (
                persisted.setdefault("claudeKeepaliveRefreshes", {}).get(home)
                or {}
            )
            if (
                isinstance(current, dict)
                and current.get("status") == "requested"
                # The whole window, not just its wall half: a reservation for
                # a different window replaced this one while the child ran,
                # and stamping it would answer for a run that never happened.
                and _claude_refresh_identity(current)
                == _claude_refresh_identity(record)
            ):
                completed_at = moment
                expiry_before = number(current.get("expiryWindowAt"))
                expiry_after, _refreshable = _claude_home_token_expiry(home)
                verified = bool(
                    code == 0
                    and current.get("reason") == "token-expiry"
                    and expiry_before is not None
                    and expiry_after is not None
                    and expiry_after > completed_at
                    and expiry_after > expiry_before
                )
                if code == 0 and current.get("reason") == "token-expiry" and not verified:
                    retries = int(current.get("unverifiedRetries") or 0)
                    _increment_operational_counter(
                        persisted, "claude_expiry_refresh_unverified"
                    )
                    _increment_operational_counter(
                        state, "claude_expiry_refresh_unverified"
                    )
                    current["refreshVerified"] = False
                    current["lastUnverifiedAt"] = completed_at
                    if retries < len(CLAUDE_EXPIRY_REFRESH_RETRY_DELAYS):
                        current["unverifiedRetries"] = retries + 1
                        current["status"] = "reserved"
                        current["nextAttemptAt"] = completed_at + (
                            CLAUDE_EXPIRY_REFRESH_RETRY_DELAYS[retries]
                        )
                    else:
                        current["status"] = "failed"
                else:
                    current["status"] = "succeeded" if code == 0 else "failed"
                    if current.get("reason") == "token-expiry":
                        current["refreshVerified"] = verified
                current["exitCode"] = int(code)
                current["completedAt"] = completed_at
                # The "did I do my job" counter lives on the COMPLETION flip:
                # counted at reservation it read 1 for a refresh that never
                # ran. `claude_expiry_refreshes_reserved` counts intent, this
                # one counts work, and the two diverging is the signal.
                if (
                    current.get("reason") == "token-expiry"
                    and current.get("status") in ("succeeded", "failed")
                ):
                    _increment_operational_counter(
                        persisted, "claude_expiry_refreshes"
                    )
                    _increment_operational_counter(
                        state, "claude_expiry_refreshes"
                    )
                _write_control_state(persisted)
                state.setdefault("claudeKeepaliveRefreshes", {})[home] = dict(current)
        finally:
            release_control_lock(handle)
        if code != 0 and log is not None:
            log.write(
                "Claude keepalive refresh request failed home=%s rc=%s error=%s"
                % (home, code, stderr.strip()),
                "WARN",
            )


def apply_claude_keepalive_refresh_failures(
    snapshot: ProviderSnapshot, config: Dict[str, Any], state: Dict[str, Any],
) -> ProviderSnapshot:
    """Expose each failed reset refresh once to the existing auth evaluator."""

    homes = resolve_claude_homes(config)
    slots = {str(home): str(index) for index, home in enumerate(homes, 1)}
    failed = set()
    refreshes = state.setdefault("claudeKeepaliveRefreshes", {})
    if not isinstance(refreshes, dict):
        return snapshot
    for home, record in refreshes.items():
        if not isinstance(record, dict) or record.get("status") != "failed":
            continue
        slot = slots.get(str(home))
        if slot:
            failed.add(slot)
            record["status"] = "evaluated"
    if not failed:
        return snapshot
    return dataclasses.replace(
        snapshot,
        accounts=tuple(
            dataclasses.replace(
                account,
                error="auth-401",
                probe_error="auth-401",
                probe_succeeded_at=None,
                valid_observation=False,
                credential_usable=False,
            ) if account.account_id in failed else account
            for account in snapshot.accounts
        ),
    )


def _silently_clear_claude_wall(
    state: Dict[str, Any], home: str, latch: Dict[str, Any], now: float,
    assumed: bool = False, reset_expired: bool = False,
    log: Optional[Log] = None, request_refresh: bool = True,
    implausible_reset: bool = False, operator_reason: Optional[str] = None,
    headroom_clear: bool = False,
) -> None:
    """Clear one physical Claude wall only after its local proof is conclusive."""

    if reset_expired and request_refresh:
        _request_claude_keepalive_refresh(state, home, latch, now, log)
    provider_state = state.setdefault("providers", {}).setdefault("claude", {})
    provider_state.setdefault("walled", {}).pop(home, None)
    account_id = str(latch.get("accountId") or "")
    exhausted = provider_state.setdefault("exhausted", {})
    account_latch = exhausted.get(account_id)
    if (
        isinstance(account_latch, dict)
        and account_latch.get("reason") == "provider-wall"
    ):
        exhausted.pop(account_id, None)
    iid = incident_id("claude", home, "walled-account")
    entry = (state.get("incidents") or {}).get(iid)
    if isinstance(entry, dict) and entry.get("status") == "open":
        entry.update({
            "status": "resolved",
            "resolvedAt": float(now),
            "updatedAt": float(now),
            "resolvedDetail": (
                "implausible-reset" if implausible_reset
                else "operator wall-clear: %s" % operator_reason
                if operator_reason is not None
                else "fresh Fable headroom"
                if headroom_clear
                else "assumed provider wall reset" if assumed
                else "provider wall window reset" if reset_expired
                else "pane recovery evidence"
            ),
        })
        if not entry.get("wallResolvedCounted"):
            _wall_counter(state, "claude", "resolved")
            entry["wallResolvedCounted"] = True
    tombstone_reason = (
        "implausible-reset" if implausible_reset
        else "operator-clear" if operator_reason is not None
        else "fable-headroom" if headroom_clear
        else "kind-cap" if assumed
        else "api-deadline"
        if reset_expired and latch.get("resetSource") == "api"
        else "parsed-banner" if reset_expired
        else "pane-truth"
    )
    tombstoned = False
    for pane_state in (state.get("claudePanes") or {}).values():
        if isinstance(pane_state, dict) and (
            pane_state.get("wallHome") == home
            or pane_state.get("wallRecoveryHome") == home
            or pane_state.get("boundHome") == home
        ):
            if pane_state.get("wallFingerprint") and (
                not latch.get("fingerprint")
                or pane_state.get("wallFingerprint") == latch.get("fingerprint")
            ):
                _record_claude_wall_hit_tombstone(
                    state, home, latch, now, tombstone_reason,
                    pane_state=pane_state,
                )
                tombstoned = True
            for field in (
                "wallHome", "wallAccountId", "wallFingerprint", "wallKind",
                "wallStatus", "wallHitAt", "wallExpiresAt",
                "wallCaptureDigest", "wallRecoverySamples",
                "wallRecoveryChanged", "wallRecoveryHome",
            ):
                pane_state.pop(field, None)
    if not tombstoned:
        # The durable wall latch can outlive its pane. Its own hit identity is
        # sufficient and must not be placed back into ephemeral pane state.
        _record_claude_wall_hit_tombstone(
            state, home, latch, now, tombstone_reason,
        )
    if assumed:
        record_operational_event(state, "assumed-reset", now, "claude", home)
    elif implausible_reset:
        record_operational_event(
            state, "implausible-reset", now, "claude", home
        )
    elif operator_reason is not None:
        record_operational_event(
            state, "wall-clear", now, "claude",
            "%s reason=%s" % (home, operator_reason),
        )
    elif headroom_clear:
        _increment_operational_counter(
            state, "claude_wall_latch_cleared_by_headroom"
        )
        if log is not None:
            log.write(
                "Claude wall latch cleared by Fable headroom home=%s account=%s"
                % (home, account_id),
            )


def _clear_implausible_claude_wall_latches(
    state: Dict[str, Any], now: float, log: Optional[Log] = None,
) -> int:
    """Remove persisted banner deadlines that exceed their kind's hard cap."""

    provider_state = state.setdefault("providers", {}).setdefault("claude", {})
    walled = provider_state.setdefault("walled", {})
    cleared = 0
    for home, raw_latch in list(walled.items()):
        if not isinstance(raw_latch, dict):
            continue
        observed_at = number(raw_latch.get("observedAt"))
        reset_at = number(raw_latch.get("resetAt"))
        if reset_at is None or observed_at is None:
            continue
        if _claude_reset_is_plausible(
            raw_latch.get("wallKind"), observed_at, reset_at
        ):
            continue
        _silently_clear_claude_wall(
            state, str(home), raw_latch, now, log=log,
            request_refresh=False, implausible_reset=True,
        )
        cleared += 1
    if cleared:
        update_claude_wall_gauge(state, policy_state(provider_state), now)
        state["updatedAt"] = now
    return cleared


def _reconcile_claude_wall_latches(
    snapshot: ProviderSnapshot, state: Dict[str, Any], now: Optional[float],
    log: Optional[Log] = None, clear_expired: bool = True,
    config: Optional[Dict[str, Any]] = None,
) -> None:
    """Reconcile physical Claude walls without treating API as recovery."""

    provider_state = state.setdefault("providers", {}).setdefault("claude", {})
    walled = provider_state.setdefault("walled", {})
    accounts = {account.account_id: account for account in snapshot.accounts}
    for home, raw_latch in list(walled.items()):
        if not isinstance(raw_latch, dict):
            continue
        latch = raw_latch
        persisted_hit_at = number(latch.get("observedAt"))
        persisted_reset = number(latch.get("resetAt"))
        if (
            persisted_reset is not None
            and persisted_hit_at is not None
            and not _claude_reset_is_plausible(
                latch.get("wallKind"), persisted_hit_at, persisted_reset
            )
        ):
            if now is not None:
                _silently_clear_claude_wall(
                    state, str(home), latch, now, log=log,
                    request_refresh=False, implausible_reset=True,
                )
            continue
        account = accounts.get(str(latch.get("accountId") or ""))
        if (
            now is not None
            and account is not None
            and _clockless_fable_latch_has_fresh_headroom(
                latch, account, now, config,
            )
        ):
            _silently_clear_claude_wall(
                state, str(home), latch, now, log=log,
                request_refresh=False, headroom_clear=True,
            )
            update_claude_wall_gauge(
                state, policy_state(provider_state), now,
            )
            state["updatedAt"] = now
            continue
        if not isinstance(latch.get("resetAt"), (int, float)) and account is not None:
            reset_at = _matching_claude_wall_api_reset(
                account, latch.get("wallKind"), latch.get("observedAt"),
                accept_current_telemetry=_claude_clockless_wall_latch(latch),
            )
            if reset_at is not None:
                latch["resetAt"] = reset_at
                latch["resetSource"] = "api"
                for pane_state in (state.get("claudePanes") or {}).values():
                    if (
                        isinstance(pane_state, dict)
                        and pane_state.get("wallHome") == home
                        and (
                            not latch.get("fingerprint")
                            or pane_state.get("wallFingerprint")
                            == latch.get("fingerprint")
                        )
                    ):
                        # Scanning runs before this reconciler on the next
                        # tick, so publish the API deadline into the durable
                        # pane hit record now.
                        pane_state["wallExpiresAt"] = reset_at
                account_latch = provider_state.setdefault("exhausted", {}).get(
                    str(latch.get("accountId") or "")
                )
                if (
                    isinstance(account_latch, dict)
                    and account_latch.get("reason") == "provider-wall"
                    and not isinstance(account_latch.get("resetAt"), (int, float))
                ):
                    account_latch["resetAt"] = reset_at
                iid = incident_id("claude", str(home), "walled-account")
                entry = (state.get("incidents") or {}).get(iid)
                if isinstance(entry, dict) and entry.get("status") == "open":
                    entry["resetAt"] = reset_at
                    entry["updatedAt"] = float(account.observed_at)
        if now is None or not clear_expired:
            continue
        hit_at = latch.get("observedAt")
        cap = _claude_unknown_wall_cap(latch.get("wallKind"))
        if (
            isinstance(latch.get("resetAt"), (int, float))
            and now >= float(latch["resetAt"])
        ):
            # The one site that reaches `_request_claude_keepalive_refresh`
            # (reset_expired AND the default request_refresh=True): its
            # `reserved` write can land on a home whose token-expiry refresh is
            # already `requested`. The claim refuses that while the child is
            # still running, and takes the slot once the record is past the
            # pending bound -- this clear drops the latch either way, so
            # refusing a crash leftover would silently drop the reset's
            # keepalive.
            _silently_clear_claude_wall(
                state, str(home), latch, now, reset_expired=True, log=log,
            )
            continue
        if (
            not isinstance(latch.get("resetAt"), (int, float))
            and not _claude_clockless_wall_latch(latch)
            and isinstance(hit_at, (int, float))
            and now >= float(hit_at) + cap
        ):
            # request_refresh defaults True here and at the pane-recovery
            # clear below, but reset_expired is False, so neither site requests
            # a refresh at all.
            _silently_clear_claude_wall(
                state, str(home), latch, now, assumed=True, log=log,
            )
            continue
        recovery_samples = [
            pane_state
            for pane_state in (state.get("claudePanes") or {}).values()
            if isinstance(pane_state, dict)
            and pane_state.get("wallRecoveryHome") == home
            and int(pane_state.get("wallRecoverySamples", 0)) >= 2
            and pane_state.get("wallRecoveryChanged") is True
        ]
        if recovery_samples:
            _silently_clear_claude_wall(state, str(home), latch, now, log=log)


def apply_claude_wall_hits(
    snapshot: ProviderSnapshot, hits: Sequence[Dict[str, Any]], config: Dict[str, Any],
    state: Optional[Dict[str, Any]] = None, now: Optional[float] = None,
    log: Optional[Log] = None, clear_expired: bool = True,
    include_persisted: bool = False,
) -> ProviderSnapshot:
    """Overlay provider-confirmed pane walls on their owning Claude accounts."""

    walls: Dict[str, Dict[str, Any]] = {}
    if state is not None and now is not None:
        _prune_claude_wall_hit_tombstones(state, now)
    for hit in hits:
        if hit.get("authDead") or not hit.get("home"):
            continue
        pane = str(hit.get("pane") or "")
        hit_home, wall_status, fingerprint = _claude_wall_hit_identity(hit)
        pane_state = (
            state.setdefault("claudePanes", {}).setdefault(pane, {})
            if state is not None and pane else {}
        )
        # The physical home can receive another account after the banner was
        # captured.  Preserve the scan-time digest through the policy overlay
        # so later consumers never need to infer ownership from that home.
        account_digest_at_hit = str(
            hit.get("accountDigest") or pane_state.get("accountDigest") or ""
        )
        if state is not None and _claude_wall_hit_is_tombstoned(
            state, hit_home, wall_status, fingerprint,
            hit_observed_at(hit, now if now is not None else time.time()),
            bool(hit.get("newOutputAfterTombstone")),
        ):
            # The watcher has already consumed this exact stale transcript at
            # its bounded assumed reset. Do not rebuild a policy overlay for
            # it if a caller replays the same hit before a non-wall capture.
            continue
        pane_deadline = number(pane_state.get("wallExpiresAt"))
        if (
            now is not None
            and pane_state.get("wallFingerprint") == fingerprint
            and pane_deadline is not None
            and now >= pane_deadline
        ):
            active_latch = (
                state.setdefault("providers", {}).setdefault("claude", {})
                .setdefault("walled", {}).get(
                    str(pane_state.get("wallHome") or hit_home)
                )
                if state is not None else None
            )
            _record_claude_wall_hit_tombstone(
                state, hit_home, active_latch or {}, now,
                "api-deadline"
                if isinstance(active_latch, dict)
                and active_latch.get("resetSource") == "api"
                else "parsed-banner"
                if isinstance(active_latch, dict)
                and isinstance(active_latch.get("resetAt"), (int, float))
                else "kind-cap",
                fingerprint, wall_status, pane_state,
            )
            continue
        account_id = _claude_digest_account_id(
            state, account_digest_at_hit, config,
        )
        if account_id is None and pane_state.get("wallFingerprint") == fingerprint:
            pinned = pane_state.get("wallAccountId")
            if isinstance(pinned, str) and pinned:
                account_id = pinned
        if account_id is None and not account_digest_at_hit:
            account_id = _claude_hit_account_id(str(hit["home"]), snapshot, config)
        if not account_id:
            continue
        if pane_state is not None:
            pane_state["wallFingerprint"] = fingerprint
            pane_state["wallAccountId"] = account_id
        hit["accountId"] = account_id
        candidate = hit.get("resetsAt")
        reset_at = float(candidate) if isinstance(candidate, (int, float)) else None
        observed_at = hit_observed_at(
            hit, now if now is not None else time.time()
        )
        # The latch writer below defaults a kind-less hit to `usage`, so the
        # bound reads the same default. A hit missing `wallKind` or `scannedAt`
        # is still a deadline that must be inside its product window.
        if (
            reset_at is not None
            and not _claude_reset_is_plausible(
                str(hit.get("wallKind") or "usage"), observed_at, reset_at
            )
        ):
            # A rolled deadline beyond the product window is stale evidence.
            if state is not None:
                rejected_at = now if now is not None else observed_at
                if _record_claude_wall_stale_sighting(
                    state, hit_home, wall_status, rejected_at,
                ):
                    _increment_operational_counter(
                        state, "claude_wall_stale_banners"
                    )
                # Same rule as the scanner: this hit's fingerprint belongs to
                # one capture, so consuming it bars only the replay of that
                # exact transcript, never the banner text itself.
                _record_claude_wall_hit_tombstone(
                    state, hit_home, {
                        "observedAt": observed_at,
                        "resetAt": reset_at,
                        "fingerprint": fingerprint,
                        "wallKind": str(hit.get("wallKind") or "usage"),
                        "wallStatus": wall_status,
                    }, rejected_at, "implausible-reset",
                    fingerprint, wall_status, pane_state,
                )
            continue
        if state is not None:
            wall_home = hit_home
            provider_state = state.setdefault("providers", {}).setdefault(
                "claude", {}
            )
            walled = provider_state.setdefault("walled", {})
            prior_wall = walled.get(wall_home)
            same_wall = bool(
                isinstance(prior_wall, dict)
                and prior_wall.get("fingerprint") == fingerprint
            )
            if (
                reset_at is None
                and same_wall
                and isinstance(prior_wall.get("resetAt"), (int, float))
            ):
                reset_at = float(prior_wall["resetAt"])
            reset_source = (
                "banner"
                if isinstance(candidate, (int, float))
                else prior_wall.get("resetSource")
                if same_wall and isinstance(prior_wall, dict)
                else "unknown"
            )
            prior_sessions = (
                list(prior_wall.get("sessions") or [])
                if isinstance(prior_wall, dict) else []
            )
            session = str(hit.get("session") or "")
            if session and session not in prior_sessions:
                prior_sessions.append(session)
            walled[wall_home] = {
                "accountId": account_id,
                "accountDigest": account_digest_at_hit,
                "observedAt": (
                    prior_wall.get("observedAt")
                    if same_wall else float(hit.get("scannedAt") or 0.0)
                ),
                "resetAt": reset_at,
                "reason": "provider-wall",
                "fingerprint": fingerprint,
                "wallKind": str(hit.get("wallKind") or "usage"),
                "wallStatus": wall_status,
                "resetSource": reset_source,
                "lastResortConfirmed": bool(hit.get("lastResortConfirmed")),
                "sessions": sorted(str(value) for value in prior_sessions if value),
                "session": session or str(
                    prior_wall.get("session") or ""
                    if isinstance(prior_wall, dict) else ""
                ),
                "pane": pane,
            }
            for tracked in state.setdefault("claudePanes", {}).values():
                if isinstance(tracked, dict) and (
                    tracked.get("boundHome") == wall_home
                    or tracked.get("wallHome") == wall_home
                ):
                    tracked.pop("wallRecoveryHome", None)
                    tracked["wallRecoverySamples"] = 0
                    tracked["wallRecoveryChanged"] = False
            pane_state.update({
                "wallHome": wall_home,
                "wallAccountId": account_id,
                "wallFingerprint": fingerprint,
                "wallKind": str(hit.get("wallKind") or "usage"),
                "wallStatus": str(hit.get("wallStatus") or ""),
                "wallHitAt": walled[wall_home]["observedAt"],
                "wallExpiresAt": _claude_wall_hit_deadline(walled[wall_home]),
                "wallCaptureDigest": str(hit.get("captureDigest") or ""),
                "wallRecoverySamples": 0,
                "wallRecoveryChanged": False,
            })
        previous = walls.get(account_id)
        if previous is None:
            walls[account_id] = {
                "resetAt": reset_at,
                "accountDigest": account_digest_at_hit,
                "lastResortConfirmed": bool(hit.get("lastResortConfirmed")),
                "observedAt": (
                    walled[wall_home]["observedAt"]
                    if state is not None else float(hit.get("scannedAt") or 0.0)
                ),
                "wallKind": str(hit.get("wallKind") or "usage"),
                "home": wall_home if state is not None else str(hit.get("home") or ""),
            }
        else:
            previous_reset = previous.get("resetAt")
            if reset_at is not None and (
                previous_reset is None or reset_at < previous_reset
            ):
                previous["resetAt"] = reset_at
            previous["lastResortConfirmed"] = bool(
                previous.get("lastResortConfirmed")
                or hit.get("lastResortConfirmed")
            )
    if state is not None:
        _reconcile_claude_wall_latches(
            snapshot, state, now, log, clear_expired=clear_expired,
            config=config,
        )
        live_walls = state.setdefault("providers", {}).setdefault(
            "claude", {}
        ).setdefault("walled", {})
        walls = {
            account_id: wall
            for account_id, wall in walls.items()
            if isinstance(live_walls.get(wall.get("home")), dict)
        }
        for wall in walls.values():
            live_latch = live_walls.get(wall.get("home"))
            if isinstance(live_latch, dict):
                # Reconciliation may attach a clockless banner's scoped API
                # reset after this tick-local overlay was first assembled.
                wall["resetAt"] = number(live_latch.get("resetAt"))
        for home, latch in live_walls.items() if include_persisted else ():
            if not isinstance(latch, dict):
                continue
            account_id = str(latch.get("accountId") or "")
            if not account_id:
                continue
            account = next(
                (item for item in snapshot.accounts if item.account_id == account_id),
                None,
            )
            walls.setdefault(account_id, {
                "resetAt": number(latch.get("resetAt")),
                "accountDigest": str(latch.get("accountDigest") or ""),
                "lastResortConfirmed": bool(
                    latch.get("lastResortConfirmed")
                    or (account and account.limit_last_resort_confirmed)
                ),
                "observedAt": float(number(latch.get("observedAt")) or 0.0),
                "wallKind": str(latch.get("wallKind") or "usage"),
                "home": str(home),
            })
        locked_provider_state = state["providers"]["claude"]
        for account_id in walls:
            _drop_claude_auth_dead_latch(locked_provider_state, account_id)
    accounts = tuple(
        dataclasses.replace(
            account,
            limit_observed=True,
            limit_resets_at=walls[account.account_id]["resetAt"],
            limit_observed_at=walls[account.account_id]["observedAt"],
            limit_kind=walls[account.account_id]["wallKind"],
            limit_last_resort_confirmed=bool(
                walls[account.account_id]["lastResortConfirmed"]
            ),
            # A provider wall owns the diagnosis until reset. An access token
            # expiring while requests are refused is not independent auth death.
            probe_error=None,
        )
        if account.account_id in walls else account
        for account in snapshot.accounts
    )
    return dataclasses.replace(
        snapshot, accounts=accounts,
        hard_limit_observed=(snapshot.active_account_id in walls) or snapshot.hard_limit_observed,
    )


def apply_claude_auth_hits(
    snapshot: ProviderSnapshot, hits: Sequence[Dict[str, Any]],
    config: Dict[str, Any], state: Optional[Dict[str, Any]] = None,
) -> ProviderSnapshot:
    """Overlay exact in-product login failure text as confirmed local auth death."""

    dead = set()
    for hit in hits:
        if not hit.get("authDead") or not hit.get("home"):
            continue
        account_id = _claude_hit_account_id(str(hit["home"]), snapshot, config)
        if not account_id:
            continue
        current = next(
            (item for item in snapshot.accounts if item.account_id == account_id),
            None,
        )
        scanned_at = hit.get("scannedAt")
        fresh_after_scan = bool(
            current is not None
            and current.credential_usable
            and current.error is None
            and (
                scanned_at is None
                or current.valid_observation
                or (
                    isinstance(current.probe_succeeded_at, (int, float))
                    and float(current.probe_succeeded_at) >= float(scanned_at)
                )
            )
        )
        if fresh_after_scan:
            continue
        hit["accountId"] = account_id
        dead.add(account_id)
        if state is not None and hit.get("goalCleared"):
            state.setdefault("claudePanes", {}).setdefault(
                str(hit.get("pane") or ""), {}
            )["goalCleared"] = True
    if not dead:
        return snapshot
    return dataclasses.replace(
        snapshot,
        accounts=tuple(
            dataclasses.replace(
                account,
                windows=tuple(),
                observed_at=account.observed_at,
                error="credentials-empty",
                probe_error="credentials-empty",
                probe_succeeded_at=None,
                valid_observation=False,
                credential_usable=False,
            ) if account.account_id in dead else account
            for account in snapshot.accounts
        ),
    )


def claude_resume_uuid(
    hit: Dict[str, Any], watcher: Dict[str, Any], log: Log,
    inventory_source: Optional[Callable[[], Dict[str, Dict[str, Any]]]] = None,
) -> Tuple[str, Optional[str]]:
    """Live process pins win; the registry is only a conservative fallback."""

    source, session_id = claude_live_uuid(
        hit, log, rescan_children=True, inventory_source=inventory_source,
    )
    if session_id:
        log.write("Claude AUTO-RESUME UUID pane=%s source=%s" % (hit.get("pane"), source))
        return source, session_id
    if source in ("ambiguous-uuid", "changed-uuid"):
        log.write(
            "Claude AUTO-RESUME refused pane=%s reason=%s"
            % (hit.get("pane"), source),
            "ERROR",
        )
        return source, None
    session_id = claude_registry_uuid(hit, watcher)
    if session_id:
        log.write("Claude AUTO-RESUME UUID pane=%s source=registry" % hit.get("pane"))
        return "registry", session_id
    return "", None


def _claude_resume_target_admissible(
    result: PolicyResult, account: AccountEvaluation,
) -> bool:
    """Whether an evaluated Claude account may receive a resumed wall pane."""

    return (
        account.healthy
        and not account.auth_dead
        and account.ineligible_reason is None
        and account.account_id not in result.next_state.exhausted
        and account.account_id not in result.next_state.auth_dead_accounts.get(
            "claude", {}
        )
    )


def healthy_claude_target(
    result: PolicyResult, config: Dict[str, Any], current_home: str
) -> Optional[str]:
    """Map policy-ranked admissible slots to config homes for replacement."""

    homes = {str(index): home for index, home in enumerate(resolve_claude_homes(config), 1)}
    candidates = (
        item for item in result.accounts
        if _claude_resume_target_admissible(result, item)
    )
    for item in sorted(candidates, key=lambda value: (value.score, value.account_id)):
        home = homes.get(item.account_id)
        if home is not None and home != current_home:
            return home
    return None


def _claude_fable_floor(config: Dict[str, Any]) -> float:
    """The Fable headroom a peer must still hold to take a capped pane."""

    return float(_cfg_num(config, "fableReserveFloorPct", 20))


def _claude_landing_fable_headroom(
    selection_snapshot: Optional[ProviderSnapshot], state: Dict[str, Any],
    config: Dict[str, Any], landed_account: str, now: float,
) -> Tuple[bool, str, float]:
    """Re-prove Fable capacity at the unlocked resume/landing boundary.

    A policy result describes capacity when selection occurred. It cannot
    authorize starting a replacement after that capacity has been consumed, so
    use the newest persisted account-authenticated observation and require it
    to be at least as new as the selection proof.
    """

    if selection_snapshot is None:
        return False, "selection-proof-absent", 0.0
    selection = next(
        (
            account for account in selection_snapshot.accounts
            if account.account_id == landed_account
        ),
        None,
    )
    if selection is None or selection.observed_at is None:
        return False, "selection-proof-absent", 0.0
    landed_snapshot = _persisted_provider_snapshot(
        state, "claude", selection_snapshot.active_account_id,
    )
    landed = next(
        (
            account for account in landed_snapshot.accounts
            if account.account_id == landed_account
        ),
        None,
    )
    if landed is None or landed.observed_at is None:
        return False, "landing-observation-absent", 0.0
    if float(landed.observed_at) < float(selection.observed_at):
        return False, "landing-observation-older", 0.0
    freshness = _cfg_num(
        config, "_observationFreshnessSeconds",
        observation_freshness_seconds(config, "claude"),
    )
    if (
        float(landed.observed_at) > now
        or now - float(landed.observed_at) > freshness
    ):
        return False, "landing-observation-stale", 0.0
    probe_succeeded_at = number(landed.probe_succeeded_at)
    if probe_succeeded_at is None or not math.isfinite(probe_succeeded_at):
        return False, "landing-auth-proof-absent", 0.0
    if float(probe_succeeded_at) < float(selection.observed_at):
        return False, "landing-auth-proof-older", 0.0
    if (
        float(probe_succeeded_at) > now
        or now - float(probe_succeeded_at) > freshness
    ):
        return False, "landing-auth-proof-stale", 0.0
    if (
        not landed.valid_observation
        or not landed.credential_usable
        or landed.error is not None
        or landed.probe_error is not None
    ):
        return False, "landing-observation-unverified", 0.0
    fable = next(
        (
            window for window in landed.windows
            if window.name.lower() == "scoped:fable"
        ),
        None,
    )
    if fable is None:
        return False, "landing-fable-absent", 0.0
    headroom = max(0.0, 100.0 - float(fable.used_percent))
    if headroom < _claude_fable_floor(config):
        return False, "landing-fable-below-floor", headroom
    return True, "ok", headroom


def _claude_fable_peer_targets(
    result: PolicyResult, hit_account: str, floor: float,
) -> List[str]:
    """Healthy peers that still hold enough Fable headroom to take the pane."""

    return sorted(
        item.account_id for item in result.accounts
        if _claude_resume_target_admissible(result, item)
        and item.account_id != hit_account
        and fable_headroom_percent(item) >= floor
    )


def mark_claude_fable_cap_peers(
    hits: Sequence[Dict[str, Any]], result: PolicyResult,
    config: Dict[str, Any], state: Dict[str, Any],
) -> int:
    """Stamp each Fable-capped hit with whether a peer can still serve it.

    This is a FACT on the hit, not a decision: the incident renders it and the
    shadow counter measures it. Resuming a Fable-capped pane onto an account
    that is itself near the cap only re-hits the wall, and nudging it re-hits
    it immediately, so the remedy is inside the session (`/model`) or the
    reset -- never another lap of the same machinery.
    """

    floor = _claude_fable_floor(config)
    peerless = 0
    for hit in hits:
        if str(hit.get("wallKind") or "").lower() != "fable":
            hit.pop("fableCapNoPeer", None)
            hit.pop("fableCapPeers", None)
            continue
        peers = _claude_fable_peer_targets(
            result, str(hit.get("accountId") or ""), floor,
        )
        hit["fableCapPeers"] = peers
        hit["fableCapNoPeer"] = not peers
        if not peers:
            peerless += 1
    if peerless:
        _increment_operational_counter(state, "fable_cap_no_peer", peerless)
    return peerless


def _claude_has_resume_target(result: PolicyResult, hit: Dict[str, Any], config: Dict[str, Any]) -> bool:
    target = healthy_claude_target(result, config, str(hit.get("home") or ""))
    if target is not None:
        return True
    # Mac's current global ~/.claude config deliberately has no per-slot homes;
    # after cswap switches, the shim reads that current global credential.
    return any(
        _claude_resume_target_admissible(result, item)
        and item.account_id != _claude_hit_account_id(
            str(hit.get("home") or ""),
            ProviderSnapshot("claude", "", tuple()), config,
        )
        for item in result.accounts
    )


def _live_claude_processes_with_uuid(
    session_id: str, jsonl_path: Optional[str] = None,
    inventory_source: Optional[Callable[[], Dict[str, Dict[str, Any]]]] = None,
) -> List[str]:
    live = set()
    expected_path = None
    if jsonl_path:
        try:
            expected_path = str(Path(jsonl_path).resolve())
        except (OSError, RuntimeError, ValueError):
            expected_path = None
    if inventory_source is not None:
        inventory = (
            inventory_source() if callable(inventory_source) else inventory_source
        ) or {}
        pids = [str(pid) for pid in inventory if str(pid).isdigit()]
        for pid in pids:
            for raw_path in _claude_open_paths(pid, inventory):
                try:
                    resolved = str(Path(raw_path).resolve())
                except (OSError, RuntimeError, ValueError):
                    continue
                if (
                    (expected_path is not None and resolved == expected_path)
                    or (expected_path is None and Path(resolved).name == session_id + ".jsonl")
                ):
                    live.add(pid)
        for pid in pids:
            info = _claude_process_argv(pid, inventory)
            if info is not None and _claude_resume_uuid(info[0]) == session_id:
                live.add(pid)
        return sorted(live)
    if sys.platform.startswith("linux"):
        try:
            pids = [entry.name for entry in CLAUDE_PROC_ROOT.iterdir()]
        except OSError:
            return []
        for pid in pids:
            if not pid.isdigit():
                continue
            for raw_path in _linux_claude_open_paths(pid):
                try:
                    resolved = str(Path(raw_path).resolve())
                except (OSError, RuntimeError, ValueError):
                    continue
                if (
                    (expected_path is not None and resolved == expected_path)
                    or (expected_path is None and Path(resolved).name == session_id + ".jsonl")
                ):
                    live.add(pid)
    elif sys.platform == "darwin":
        lsof = "/usr/sbin/lsof" if Path("/usr/sbin/lsof").is_file() else (shutil.which("lsof") or "lsof")
        if expected_path is not None:
            code, stdout, _ = run_command([lsof, "-t", "--", expected_path], timeout=10)
            if code in (0, 1):
                live.update(pid for pid in stdout.split() if pid.isdigit())
        else:
            # A resumed transcript can be held by a Node helper or any other
            # process name.  Enumerate lsof's machine-readable PID/path pairs;
            # pgrep(claude) below remains only the argv fallback.
            code, stdout, _ = run_command([lsof, "-Fn"], timeout=10)
            if code in (0, 1):
                holder_pid = ""
                expected_name = session_id + ".jsonl"
                for line in stdout.splitlines():
                    if line.startswith("p") and line[1:].isdigit():
                        holder_pid = line[1:]
                    elif (
                        holder_pid and line.startswith("n")
                        and Path(line[1:]).name == expected_name
                    ):
                        live.add(holder_pid)
        code, stdout, _ = run_command(["pgrep", "-x", "claude"], timeout=5)
        pids = stdout.split() if code in (0, 1) else []
    else:
        return []
    for pid in pids:
        if not pid.isdigit():
            continue
        info = _claude_process_argv(pid)
        if info is not None and _claude_resume_uuid(info[0]) == session_id:
            live.add(pid)
    return sorted(live)


def _claude_tmux_ok(arguments: Sequence[str], log: Log, stage: str) -> bool:
    code, _, stderr = run_command(arguments, timeout=10)
    if code != 0:
        log.write(
            "Claude auto-resume %s failed: %s" % (stage, stderr.strip()),
            "ERROR",
        )
        return False
    return True


def _claude_prompt_and_message(
    pane: str, log: Log, *, reservation: Dict[str, Any],
    state: Dict[str, Any],
    inventory_source: Callable[[], Dict[str, Dict[str, Any]]],
) -> bool:
    """Handle exact safe modals, then hand off with per-key authorization."""

    expected = {
        "paneId": pane,
        "panePid": str(reservation.get("replacementPanePid") or ""),
        "agentPid": str(reservation.get("replacementAgentPid") or ""),
        "agentStartedAt": reservation.get("replacementAgentStartedAt"),
        "home": str(reservation.get("targetHome") or ""),
        "sessionId": str(reservation.get("sessionId") or ""),
    }
    modal_keys = {
        "workspace-trust": ("Enter",),
        "resume-picker": ("Down", "Enter"),
        "bypass-confirm": ("Down", "Enter"),
    }
    handled = set()
    for attempt in range(20):
        observation = _authorize_claude_action(
            pane, None, "observe", expected=expected,
            inventory_source=inventory_source,
        )
        modal_state = observation.modal_state
        if not observation.authorized:
            _increment_operational_counter(state, "handoff_aborted_stale")
            log.write(
                "Claude handoff observation refused pane=%s state=%s: %s"
                % (pane, modal_state, observation.reason),
                "WARN",
            )
            return False
        if modal_state == "bare-prompt" and observation.readiness.ready:
            break
        if modal_state in ("busy", "draft", "unknown-modal", "unavailable"):
            _increment_operational_counter(state, "handoff_aborted_stale")
            log.write(
                "Claude handoff refused pane=%s state=%s: %s"
                % (pane, modal_state, observation.reason),
                "WARN",
            )
            return False
        if modal_state in modal_keys and modal_state not in handled:
            for key in modal_keys[modal_state]:
                modal_expected = dict(expected, modalState=modal_state)
                result, authorization = _run_authorized_claude_action(
                    tmux_argv_send_key(pane, key),
                    pane, None, "modal-%s" % modal_state,
                    expected=modal_expected,
                    inventory_source=inventory_source,
                )
                if result is None or result[0] != 0:
                    _increment_operational_counter(state, "modal_aborted_stale")
                    log.write(
                        "Claude modal action refused pane=%s state=%s: %s"
                        % (pane, modal_state, authorization.reason),
                        "WARN",
                    )
                    return False
            handled.add(modal_state)
            log.write("Claude auto-resume answered modal=%s" % modal_state)
        if attempt < 19:
            time.sleep(0.5)
    else:
        _increment_operational_counter(state, "handoff_aborted_stale")
        return False
    text_result, text_authorization = _run_authorized_claude_action(
        tmux_argv_nudge_text(pane, CLAUDE_RESUME_MESSAGE),
        pane, None, "handoff", expected=expected,
        inventory_source=inventory_source,
    )
    if text_result is None or text_result[0] != 0:
        _increment_operational_counter(state, "handoff_aborted_stale")
        log.write(
            "Claude handoff text refused pane=%s: %s"
            % (pane, text_authorization.reason), "WARN",
        )
        return False
    submit_result, submit_authorization = _run_authorized_claude_action(
        tmux_argv_nudge_enter(pane),
        pane, None, "handoff-submit",
        expected=dict(expected, ownedDraft=CLAUDE_RESUME_MESSAGE),
        inventory_source=inventory_source,
    )
    if submit_result is None or submit_result[0] != 0:
        _increment_operational_counter(state, "handoff_aborted_stale")
        log.write(
            "Claude handoff submit refused pane=%s: %s"
            % (pane, submit_authorization.reason), "WARN",
        )
        return False
    log.write("Claude auto-resume sent handoff message")
    return True


@dataclasses.dataclass(frozen=True)
class ClaudeResumeReadiness:
    """The single authorization predicate for a resumed Claude pane."""

    prompt_present: bool
    bare_prompt: bool
    spinner_absent: bool
    background_pending: bool
    expected_wall_current: bool
    pane_pid_pinned: bool
    agent_pid_pinned: bool
    agent_start_pinned: bool
    no_direct_children: bool
    target_home_exact: bool
    uuid_holder_in_pane_tree: bool
    pane_alive: bool

    @property
    def idle(self) -> bool:
        return bool(
            self.prompt_present
            and self.bare_prompt
            and self.spinner_absent
            and not self.background_pending
            and self.expected_wall_current
            and self.pane_pid_pinned
            and self.agent_pid_pinned
            and self.agent_start_pinned
            and self.no_direct_children
            and self.pane_alive
        )

    @property
    def home_uuid_ready(self) -> bool:
        return self.target_home_exact and self.uuid_holder_in_pane_tree

    @property
    def ready(self) -> bool:
        return self.idle and self.home_uuid_ready

    def fields(self) -> Dict[str, bool]:
        return {
            "promptPresent": self.prompt_present,
            "barePrompt": self.bare_prompt,
            "spinnerAbsent": self.spinner_absent,
            "backgroundAbsent": not self.background_pending,
            "wallCurrent": self.expected_wall_current,
            "panePid": self.pane_pid_pinned,
            "agentPid": self.agent_pid_pinned,
            "agentStart": self.agent_start_pinned,
            "noDirectChildren": self.no_direct_children,
            "targetHome": self.target_home_exact,
            "uuidHeld": self.uuid_holder_in_pane_tree,
            "alive": self.pane_alive,
        }


@dataclasses.dataclass(frozen=True)
class ClaudeActionAuthorization:
    """One fresh, process-pinned decision immediately preceding an action."""

    authorized: bool
    captured_at: float
    kind: str
    modal_state: str
    reason: str
    readiness: ClaudeResumeReadiness
    capture: str = ""
    pane_pid: str = ""
    agent_pid: str = ""
    inventory: Optional[Dict[str, Dict[str, Any]]] = None
    history_size: int = 0
    owned_draft_payload: str = ""
    modal_token: Tuple[str, ...] = ()


CLAUDE_ACTION_MODAL_LINES = {
    "usage-limit-dialog": frozenset(("what do you want to do?",)),
    "resume-picker": frozenset(("resume full session",)),
    "bypass-confirm": frozenset(("keep bypass permissions",)),
    "workspace-trust": frozenset((
        "do you trust the files in this folder?",
        "yes, i trust this folder",
    )),
}

# This is the authoritative per-kind policy for every Claude action owner.
# Keep predicates here instead of growing call-site authorization branches.
CLAUDE_ACTION_REQUIRED_PREDICATES = {
    "usage-limit-dialog": frozenset((
        "identity", "wall-current", "expected-modal",
    )),
    "nudge-claim": frozenset(("ready", "bare-prompt")),
    "nudge": frozenset(("ready", "bare-prompt")),
    "nudge-submit": frozenset((
        "identity", "no-direct-children", "spinner-absent",
        "background-absent", "wall-current", "owned-draft",
    )),
    "observe": frozenset(("identity", "no-direct-children")),
    "modal-workspace-trust": frozenset((
        "identity", "no-direct-children", "spinner-absent",
        "background-absent", "expected-modal",
    )),
    "modal-resume-picker": frozenset((
        "identity", "no-direct-children", "spinner-absent",
        "background-absent", "expected-modal",
    )),
    "modal-bypass-confirm": frozenset((
        "identity", "no-direct-children", "spinner-absent",
        "background-absent", "expected-modal",
    )),
    "handoff": frozenset(("ready", "bare-prompt")),
    "handoff-submit": frozenset((
        "identity", "no-direct-children", "spinner-absent",
        "background-absent", "wall-current", "owned-draft",
    )),
    "replacement-kill": frozenset(("identity",)),
    "create": frozenset(("ready", "bare-prompt")),
    "original-kill": frozenset(("ready", "bare-prompt")),
    "rename": frozenset(("identity",)),
}


def _claude_action_modal_state(
    capture: str, readiness: ClaudeResumeReadiness,
) -> str:
    """Classify only exact, reviewed Claude modal lines; unknowns fail closed."""

    if _claude_usage_limit_dialog_match(capture) is not None:
        return "usage-limit-dialog"
    if readiness.spinner_absent is False or readiness.background_pending:
        return "busy"
    if readiness.prompt_present:
        return "bare-prompt" if readiness.bare_prompt else "draft"
    lines = {line.strip().casefold() for line in capture.splitlines() if line.strip()}
    for state, required in CLAUDE_ACTION_MODAL_LINES.items():
        if required <= lines or (
            state != "workspace-trust" and bool(required & lines)
        ):
            return state
    return "unknown-modal"


def _claude_action_modal_token(capture: str, modal_state: str) -> Tuple[str, ...]:
    """Return the exact capture bytes that recognized a reviewed modal."""

    if modal_state == "usage-limit-dialog":
        match = _claude_usage_limit_dialog_match(capture)
        return (match.banner,) if match is not None else ()
    required = CLAUDE_ACTION_MODAL_LINES.get(modal_state)
    if not required:
        return ()
    recognized = {}
    for line in capture.splitlines():
        normalized = line.strip().casefold()
        if normalized in required:
            recognized.setdefault(normalized, line)
    return tuple(recognized.get(line, "") for line in sorted(required))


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
    lines = capture.splitlines()[-CLAUDE_WALL_CAPTURE_LINES:]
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


def _claude_owned_draft_matches(capture: str, expected_text: str) -> bool:
    """Accept only the exact draft inserted by our immediately prior action.

    Claude wraps editor text across physical rows.  Join only the rows needed
    to reconstruct the expected one-line text, stopping before footer chrome;
    any extra draft content fails closed.
    """

    expected = str(expected_text)
    return bool(expected and _claude_owned_draft_payload(capture, expected) == expected)


def _authorize_claude_action(
    pane: str, expected_wall: Optional[str], kind: str, *,
    expected: Dict[str, Any],
    inventory_source: Callable[[], Dict[str, Dict[str, Any]]],
    final_capture: bool = False,
) -> ClaudeActionAuthorization:
    """Freshly authorize one Claude mutation after all persistence/locks.

    The capture timestamp is returned to the sole dispatcher, which enforces
    the 0.5-second window.  Callers must obtain a new authorization for every
    tmux action, including text and Enter as separate actions.
    """

    empty = ClaudeResumeReadiness(
        prompt_present=False, bare_prompt=False, spinner_absent=False,
        background_pending=False, expected_wall_current=False,
        pane_pid_pinned=False, agent_pid_pinned=False,
        agent_start_pinned=False, no_direct_children=False,
        target_home_exact=False, uuid_holder_in_pane_tree=False,
        pane_alive=False,
    )
    required_identity = (
        expected.get("panePid"), expected.get("agentPid"),
        expected.get("agentStartedAt"), expected.get("home"),
        expected.get("sessionId"),
    )
    if kind != "replacement-kill" and any(
        value is None or value == "" for value in required_identity
    ):
        return ClaudeActionAuthorization(
            False, time.monotonic(), kind, "identity-incomplete",
            "required process identity is incomplete", empty,
        )
    # The dispatcher's second authorization must observe inventory before its
    # final capture.  Nothing external runs after that capture before dispatch.
    inventory = inventory_source() or {} if final_capture else None
    code, metadata, metadata_error = run_command(
        tmux_argv_action_metadata(pane), timeout=10,
    )
    fields = metadata.rstrip("\n").split("\t") if code == 0 else []
    if len(fields) != 5 or not fields[3].isdigit():
        return ClaudeActionAuthorization(
            False, time.monotonic(), kind, "unavailable",
            "pane identity unavailable: %s" % metadata_error.strip(), empty,
        )
    pane_id, pane_pid, _command, history_size, pane_dead = fields
    expected_pane_id = str(expected.get("paneId") or pane)
    expected_pane_pid = str(expected.get("panePid") or "")
    if pane_id != expected_pane_id or (
        expected_pane_pid and pane_pid != expected_pane_pid
    ):
        return ClaudeActionAuthorization(
            False, time.monotonic(), kind, "identity-changed",
            "pane identity changed", empty,
        )
    capture_code, capture, capture_error = run_command(
        tmux_argv_nudge_capture(pane), timeout=10,
    )
    captured_at = time.monotonic()
    if capture_code != 0:
        return ClaudeActionAuthorization(
            False, captured_at, kind, "unavailable",
            "fresh capture failed: %s" % capture_error.strip(), empty,
        )
    if inventory is None:
        inventory = inventory_source() or {}
    agent_pid = str(
        expected.get("agentPid")
        or _pane_agent_pid(pane_pid, "claude", inventory)
        or ""
    )
    readiness = _claude_resume_readiness(
        capture, pane_pid, pane_dead == "1",
        str(expected.get("home") or "") or None,
        str(expected.get("sessionId") or ""), inventory,
        agent_pid=agent_pid or None,
        expected_wall=expected_wall,
        expected_pane_pid=expected_pane_pid or pane_pid,
        expected_agent_pid=str(expected.get("agentPid") or "") or None,
        expected_agent_started_at=expected.get("agentStartedAt"),
    )
    modal_state = _claude_action_modal_state(capture, readiness)
    modal_token = _claude_action_modal_token(capture, modal_state)
    identity_ready = bool(
        readiness.pane_pid_pinned
        and readiness.agent_pid_pinned
        and readiness.agent_start_pinned
        and readiness.target_home_exact
        and readiness.uuid_holder_in_pane_tree
        and readiness.pane_alive
    )
    expected_modal = str(expected.get("modalState") or "")
    expected_draft = str(expected.get("ownedDraft") or "")
    owned_draft_payload = _claude_owned_draft_payload(capture, expected_draft)
    predicate_values = {
        "identity": identity_ready,
        "ready": readiness.ready,
        "bare-prompt": modal_state == "bare-prompt",
        "no-direct-children": readiness.no_direct_children,
        "spinner-absent": readiness.spinner_absent,
        "background-absent": not readiness.background_pending,
        "wall-current": readiness.expected_wall_current,
        "owned-draft": bool(
            modal_state == "draft"
            and owned_draft_payload == expected_draft
        ),
        "expected-modal": modal_state == expected_modal,
    }
    required = CLAUDE_ACTION_REQUIRED_PREDICATES.get(kind)
    authorized = bool(
        required is not None
        and all(predicate_values[predicate] for predicate in required)
    )
    if authorized:
        reason = ""
    elif required is None:
        reason = "owner refused unknown action kind=%s" % kind
    else:
        failed = sorted(
            predicate for predicate in required
            if not predicate_values[predicate]
        )
        reason = "owner refused state=%s predicates=%s" % (
            modal_state, ",".join(failed),
        )
    return ClaudeActionAuthorization(
        authorized, captured_at, kind, modal_state, reason, readiness,
        capture=capture, pane_pid=pane_pid, agent_pid=agent_pid,
        inventory=inventory, history_size=int(history_size),
        owned_draft_payload=owned_draft_payload, modal_token=modal_token,
    )


def _claude_action_state(
    item: ClaudeActionAuthorization, expected: Dict[str, Any],
    signatures: Tuple[Tuple[str, ...], ...],
) -> Tuple[Any, ...]:
    """The immutable, capture-derived state compared by the dispatcher."""

    inventory = item.inventory or {}
    return (
        item.modal_state,
        item.modal_token,
        item.pane_pid,
        item.agent_pid,
        _inventory_process_start_time(item.agent_pid, inventory),
        tuple(sorted(item.readiness.fields().items())),
        item.owned_draft_payload,
        claude_limit_fingerprint(item.capture, item.history_size, 0.0, signatures),
    )


def _run_authorized_claude_action(
    arguments: Sequence[str], pane: str, expected_wall: Optional[str], kind: str,
    *, expected: Dict[str, Any],
    inventory_source: Callable[[], Dict[str, Dict[str, Any]]],
) -> Tuple[Optional[Tuple[int, str, str]], ClaudeActionAuthorization]:
    """Dispatch only after matching pre-check and final owner captures."""

    precheck = _authorize_claude_action(
        pane, expected_wall, kind, expected=expected,
        inventory_source=inventory_source,
    )
    if not precheck.authorized:
        return None, precheck
    authorization = _authorize_claude_action(
        pane, expected_wall, kind, expected=expected,
        inventory_source=inventory_source, final_capture=True,
    )
    signatures = DEFAULT_CLAUDE_WALL_SIGNATURES + (
        (str(expected_wall),) if expected_wall else ()
    )

    if _claude_action_state(authorization, expected, signatures) != _claude_action_state(
        precheck, expected, signatures,
    ):
        authorization = dataclasses.replace(
            authorization, authorized=False,
            reason="%s_aborted_state_changed" % kind,
        )
        return None, authorization
    elapsed = time.monotonic() - authorization.captured_at
    if (
        not authorization.authorized
        or elapsed < 0.0
        or elapsed > ACTION_FINAL_WINDOW_SECONDS
    ):
        if authorization.authorized:
            authorization = dataclasses.replace(
                authorization, authorized=False,
                reason="final authorization window expired",
            )
        return None, authorization
    return run_command(arguments, timeout=10), authorization


def _claude_resume_readiness(
    capture: str, pane_pid: str, pane_dead: bool,
    target_home: Optional[str], session_id: str,
    inventory: Dict[str, Dict[str, Any]],
    agent_pid: Optional[str] = None,
    expected_wall: Optional[str] = None,
    expected_pane_pid: Optional[str] = None,
    expected_agent_pid: Optional[str] = None,
    expected_agent_started_at: Any = None,
) -> ClaudeResumeReadiness:
    """Own every live-pane predicate shared by replacement and nudge paths."""

    signatures = DEFAULT_CLAUDE_WALL_SIGNATURES + (
        (str(expected_wall),) if expected_wall else ()
    )
    walked = _claude_tui_status_walk(
        capture.splitlines()[-CLAUDE_WALL_CAPTURE_LINES:], signatures,
    )
    dialog_wall = _claude_usage_limit_dialog_match(capture, signatures)
    resolved_agent = agent_pid or (
        _pane_agent_pid(pane_pid, "claude", inventory) if pane_pid else None
    )
    info = (
        _inventory_claude_process_argv(resolved_agent, inventory)
        if resolved_agent else None
    )
    expected_home = (
        str(Path(target_home).expanduser().resolve()) if target_home else None
    )
    home_exact = bool(
        info is not None
        and expected_home is not None
        and str(Path(info[1]).expanduser().resolve()) == expected_home
    )
    pane_tree = set(_pane_process_tree(pane_pid, inventory)) if pane_pid else set()
    holders = set(
        _live_claude_processes_with_uuid(session_id, None, inventory)
    ) if session_id else set()
    children = (
        _direct_child_pids(str(resolved_agent), inventory)
        if resolved_agent else []
    )
    return ClaudeResumeReadiness(
        prompt_present=walked.prompt_index is not None,
        bare_prompt=bool(
            walked.prompt_index is not None
            and PANE_IDLE_PROMPT_RE.fullmatch(walked.prompt)
        ),
        spinner_absent=walked.spinner_index is None,
        background_pending=walked.background_pending,
        expected_wall_current=bool(
            not expected_wall
            or (
                (
                    walked.wall_is_current and walked.wall_match is not None
                    and canonical_banner_text(walked.wall_match.banner)
                    == canonical_banner_text(expected_wall)
                )
                or (
                    dialog_wall is not None
                    and canonical_banner_text(dialog_wall.banner)
                    == canonical_banner_text(expected_wall)
                )
            )
        ),
        pane_pid_pinned=bool(
            expected_pane_pid is None or pane_pid == str(expected_pane_pid)
        ),
        agent_pid_pinned=bool(
            expected_agent_pid is None
            or str(resolved_agent or "") == str(expected_agent_pid)
        ),
        agent_start_pinned=bool(
            expected_agent_started_at is None
            or _inventory_process_start_time(
                str(resolved_agent or ""), inventory,
            ) == expected_agent_started_at
        ),
        no_direct_children=not children,
        target_home_exact=home_exact,
        uuid_holder_in_pane_tree=bool(
            resolved_agent
            and str(resolved_agent) in pane_tree
            and str(resolved_agent) in holders
        ),
        pane_alive=not pane_dead,
    )


def _resume_readiness_detail(
    readiness: ClaudeResumeReadiness, elapsed: float, timeout_seconds: float,
    session: str, never_observed: Optional[Sequence[str]] = None,
) -> str:
    fields = readiness.fields()
    never = list(never_observed) if never_observed is not None else [
        name for name, value in fields.items() if not value
    ]
    rendered = " ".join(
        "%s=%s" % (name, "yes" if value else "no")
        for name, value in fields.items()
    )
    return "session=%s timeout=%gs elapsed=%.1fs never=%s %s" % (
        session or "unknown", timeout_seconds, elapsed,
        ",".join(never) or "none", rendered,
    )


def _record_claude_resume_readiness(
    readiness: ClaudeResumeReadiness, hit: Dict[str, Any],
    pane_state: Dict[str, Any], state: Dict[str, Any], now: float, log: Log,
) -> bool:
    """Apply bookkeeping for the shared predicate without redefining it."""

    if readiness.ready:
        pane_state.pop("deferredBusyAt", None)
        pane_state.pop("deferredBusyWarned", None)
        pane_state.pop("pendingBusy", None)
        return True
    _increment_operational_counter(state, "panes_deferred_busy")
    first = float(pane_state.setdefault("deferredBusyAt", now))
    pane_state["pendingBusy"] = True
    failed = [name for name, value in readiness.fields().items() if not value]
    log.write(
        "Claude pane %s pending: readiness=%s"
        % (hit.get("pane") or "?", ",".join(failed) or "unknown"),
        "INFO",
    )
    if (
        hit.get("authDead")
        and now - first > 1800.0
        and not pane_state.get("deferredBusyWarned")
    ):
        pane_state["deferredBusyWarned"] = True
        log.write(
            "Claude pane %s busy for more than 30m on a dead home; left running"
            % (hit.get("pane") or "?"),
            "WARN",
        )
    return False


def _authorize_claude_resume_observation(
    capture: str, hit: Dict[str, Any], pane_state: Dict[str, Any],
    state: Dict[str, Any], now: float, log: Log,
    inventory: Dict[str, Dict[str, Any]], session_id: str,
    expected_wall: Optional[str], *, pane_dead: bool = False,
) -> bool:
    """Route an observed original pane through the one readiness owner."""

    pane_pid = str(
        hit.get("pid") or (hit.get("pids") or [""])[0] or ""
    )
    readiness = _claude_resume_readiness(
        capture, pane_pid, pane_dead, str(hit.get("home") or ""),
        session_id, inventory,
        agent_pid=str(
            hit.get("claudePid") or hit.get("agentPid") or ""
        ) or None,
        expected_wall=expected_wall,
        expected_pane_pid=pane_pid,
        expected_agent_pid=str(
            hit.get("claudePid") or hit.get("agentPid") or ""
        ) or None,
        expected_agent_started_at=hit.get("agentStartedAt"),
    )
    return _record_claude_resume_readiness(
        readiness, hit, pane_state, state, now, log,
    )


def _fresh_claude_resume_authorized(
    hit: Dict[str, Any], pane_state: Dict[str, Any], state: Dict[str, Any],
    now: float, log: Log,
    inventory_source: Callable[[], Dict[str, Dict[str, Any]]],
    session_id: str, expected_wall: Optional[str],
) -> bool:
    """Capture once, then delegate fresh authorization to the one owner."""

    pane = str(hit.get("pane") or "")
    code, capture, error = run_command(
        tmux_argv_nudge_capture(pane), timeout=10,
    )
    if code != 0:
        log.write(
            "Claude pane %s pending: fresh capture failed: %s"
            % (pane or "?", error.strip()),
            "WARN",
        )
        return False
    return _authorize_claude_resume_observation(
        capture, hit, pane_state, state, now, log,
        inventory_source(), session_id, expected_wall,
    )


def _verify_claude_replacement(
    pane: str, session_id: str, target_home: Optional[str],
    inventory_source: Callable[[], Dict[str, Dict[str, Any]]], log: Log,
    *, timeout_seconds: float = RESUME_READY_TIMEOUT_SECONDS,
    reservation: Optional[Dict[str, Any]] = None,
    clock: Optional[Clock] = None,
) -> Tuple[bool, str]:
    """Prove strict readiness inside one hard process-monotonic budget."""

    scheduler_clock = clock or SYSTEM_CLOCK
    timeout_seconds = min(
        RESUME_READY_TIMEOUT_MAX_SECONDS,
        max(1.0, float(timeout_seconds)),
    )
    started_mono = scheduler_clock.now_mono()
    deadline = started_mono + timeout_seconds
    record = reservation if isinstance(reservation, dict) else {}
    record.setdefault("replacementStartedAt", scheduler_clock.now_wall())
    session = str(record.get("session") or "")
    log.write(
        "Claude AUTO-RESUME readiness started pane=%s session=%s timeout=%gs"
        % (pane, session or "unknown", timeout_seconds)
    )
    last = ClaudeResumeReadiness(
        prompt_present=False,
        bare_prompt=False,
        spinner_absent=True,
        background_pending=False,
        expected_wall_current=True,
        pane_pid_pinned=True,
        agent_pid_pinned=True,
        agent_start_pinned=True,
        no_direct_children=False,
        target_home_exact=False,
        uuid_holder_in_pane_tree=False,
        pane_alive=False,
    )
    ever_observed = {
        **{name: False for name in last.fields()},
        "homeUuidReady": False,
        "idle": False,
        "ready": False,
    }
    while scheduler_clock.now_mono() < deadline:
        remaining = max(0.0, deadline - scheduler_clock.now_mono())
        command_timeout = max(0.001, min(10.0, remaining))
        code, capture, stderr = run_command(
            tmux_argv_capture_pane(pane, -40), timeout=command_timeout,
        )
        if code != 0:
            elapsed = max(0.0, scheduler_clock.now_mono() - started_mono)
            return False, (
                "session=%s elapsed=%.1fs predicate=capture error=rc=%s:%s"
                % (session or "unknown", elapsed, code, stderr.strip())
            )
        if "no conversation found" in capture.lower():
            elapsed = max(0.0, scheduler_clock.now_mono() - started_mono)
            return False, (
                "session=%s elapsed=%.1fs predicate=uuidHeld error=no-conversation-found"
                % (session or "unknown", elapsed)
            )
        remaining = max(0.0, deadline - scheduler_clock.now_mono())
        if remaining <= 0.0:
            break
        status_code, status, status_error = run_command(
            tmux_argv_display_pane_status(pane),
            timeout=max(0.001, min(10.0, remaining)),
        )
        fields = status.strip().split("\t")
        if status_code != 0 or not fields or not fields[0].isdigit():
            elapsed = max(0.0, scheduler_clock.now_mono() - started_mono)
            return False, (
                "session=%s elapsed=%.1fs predicate=alive error=status-rc=%s:%s"
                % (session or "unknown", elapsed, status_code, status_error.strip())
            )
        pane_dead = len(fields) >= 2 and fields[1] == "1"
        inventory = inventory_source() or {}
        last = _claude_resume_readiness(
            capture, fields[0], pane_dead, target_home, session_id, inventory,
        )
        current_observation = {
            **last.fields(),
            "homeUuidReady": last.home_uuid_ready,
            "idle": last.idle,
            "ready": last.ready,
        }
        for name, value in current_observation.items():
            ever_observed[name] = ever_observed[name] or value
        record["finalReadiness"] = dict(current_observation)
        observed_at = scheduler_clock.now_wall()
        if last.home_uuid_ready and "firstHomeUuidReadyAt" not in record:
            record["firstHomeUuidReadyAt"] = observed_at
            log.write(
                "Claude AUTO-RESUME readiness home+uuid held pane=%s session=%s"
                % (pane, session or "unknown")
            )
        if last.idle and "firstIdleAt" not in record:
            record["firstIdleAt"] = observed_at
        if last.ready:
            replacement_agent = str(
                _pane_agent_pid(fields[0], "claude", inventory) or ""
            )
            replacement_info = _inventory_claude_process_argv(
                replacement_agent, inventory,
            )
            record.update({
                "paneId": pane,
                "replacementPanePid": fields[0],
                "replacementAgentPid": replacement_agent,
                "replacementAgentStartedAt": _inventory_process_start_time(
                    replacement_agent, inventory,
                ),
                "replacementHome": (
                    replacement_info[1] if replacement_info is not None else ""
                ),
            })
            log.write(
                "Claude AUTO-RESUME readiness idle pane=%s session=%s"
                % (pane, session or "unknown")
            )
            return True, "idle,target-home,uuid-held"
        remaining = max(0.0, deadline - scheduler_clock.now_mono())
        if remaining <= 0.0:
            break
        time.sleep(min(RESUME_READY_SAMPLE_SECONDS, remaining))
    elapsed = max(0.0, scheduler_clock.now_mono() - started_mono)
    never_observed = [
        name for name, value in ever_observed.items() if not value
    ]
    record["neverReadyPredicates"] = never_observed
    return False, _resume_readiness_detail(
        last, elapsed, timeout_seconds, session, never_observed
    )


@dataclasses.dataclass(frozen=True)
class Resolved:
    """One global-inventory proof for a journaled replacement."""

    state: str
    object_id: str = ""
    session_id: str = ""
    owner: str = ""
    name: str = ""
    detail: str = ""
    # A formatted global owner is only one observation. It can inherit from a
    # parent scope, so destructive paths require the strict scoped observation
    # to agree with it exactly.
    global_owner_observed: bool = False


_CLAUDE_REPLACEMENT_OWNER_OPTION = "@subswitch_owner"


# The Claude resume/reconciliation tmux boundary is deliberately represented
# by pure argv builders.  Besides keeping the command surface auditable, this
# gives the tmux 3.4 conformance contract the exact production argv to run.
def tmux_argv_scan_claude_panes() -> List[str]:
    return [
        "tmux", "list-panes", "-a", "-F",
        "#{pane_id}\t#{pane_pid}\t#{pane_current_command}\t#{history_size}\t"
        "#{session_name}\t#{window_name}\t#{pane_current_path}\t#{window_id}\t"
        "#{session_id}\t#{pane_start_command}",
    ]


def tmux_argv_capture_pane(target: str, start: int) -> List[str]:
    return ["tmux", "capture-pane", "-p", "-S", str(start), "-t", target]


def tmux_argv_send_keys_down_enter(target: str) -> List[str]:
    return ["tmux", "send-keys", "-t", target, "Down", "Enter"]


def tmux_argv_send_keys_text(target: str, text: str) -> List[str]:
    return ["tmux", "send-keys", "-t", target, text]


def tmux_argv_send_keys_enter(target: str) -> List[str]:
    return ["tmux", "send-keys", "-t", target, "Enter"]


def tmux_argv_send_key(target: str, key: str) -> List[str]:
    return ["tmux", "send-keys", "-t", target, key]


def tmux_argv_display_pane_status(target: str) -> List[str]:
    return [
        "tmux", "display-message", "-p", "-t", target,
        "#{pane_pid}\t#{pane_dead}\t#{pane_dead_status}",
    ]


def tmux_argv_exact_absence(kind: str, object_id: str) -> List[str]:
    formats = {
        "window": ("list-panes", "#{window_id}"),
        "session": ("list-windows", "#{session_id}"),
        "pane": ("list-panes", "#{pane_id}"),
    }
    command, format_value = formats[kind]
    return ["tmux", command, "-t", object_id, "-F", format_value]


def tmux_argv_read_owner(kind: str, object_id: str) -> List[str]:
    arguments = ["tmux", "show-options"]
    if kind == "window":
        arguments.append("-w")
    return arguments + [
        "-v", "-t", object_id, _CLAUDE_REPLACEMENT_OWNER_OPTION,
    ]


def tmux_argv_set_owner(kind: str, object_id: str, owner: str) -> List[str]:
    arguments = ["tmux", "set-option"]
    if kind == "window":
        arguments.append("-w")
    return arguments + ["-t", object_id, _CLAUDE_REPLACEMENT_OWNER_OPTION, owner]


def tmux_argv_uuid_pane_tree(object_id: str) -> List[str]:
    return ["tmux", "list-panes", "-t", object_id, "-F", "#{pane_id}\t#{pane_pid}"]


def tmux_argv_replacement_inventory(kind: str) -> List[str]:
    if kind == "window":
        return [
            "tmux", "list-windows", "-a", "-F",
            "#{window_id}\t#{session_id}\t#{window_name}\t#{@subswitch_owner}",
        ]
    return [
        "tmux", "list-sessions", "-F",
        "#{session_id}\t#{session_name}\t#{@subswitch_owner}",
    ]


def tmux_argv_original_pane_inventory() -> List[str]:
    return [
        "tmux", "list-panes", "-a", "-F",
        "#{session_id}\t#{window_id}\t#{pane_id}\t#{pane_pid}\t#{pane_dead}",
    ]


def tmux_argv_orphan_pane_identity(pane: str) -> List[str]:
    return ["tmux", "display-message", "-p", "-t", pane, "#{pane_id}\t#{pane_pid}"]


def tmux_argv_cleanup(kind: str, target: str) -> List[str]:
    return ["tmux", "kill-session" if kind == "session" else "kill-window", "-t", target]


def tmux_argv_kill_pane(target: str) -> List[str]:
    return ["tmux", "kill-pane", "-t", target]


def tmux_argv_rename_session(target: str, name: str) -> List[str]:
    return ["tmux", "rename-session", "-t", target, name]


def tmux_argv_rename_window(target: str, name: str) -> List[str]:
    return ["tmux", "rename-window", "-t", target, name]


def tmux_argv_new_session(
    session: str, window: str, launch: str, cwd: Optional[str] = None,
) -> List[str]:
    arguments = [
        "tmux", "new-session", "-d", "-P", "-F",
        "#{session_id}\t#{window_id}\t#{pane_id}", "-s", session, "-n", window,
    ]
    if cwd:
        arguments.extend(["-c", cwd])
    return arguments + [launch]


def tmux_argv_new_window(
    session_id: str, window: str, launch: str, cwd: Optional[str] = None,
) -> List[str]:
    arguments = [
        "tmux", "new-window", "-d", "-P", "-F", "#{window_id}\t#{pane_id}",
        "-t", session_id, "-n", window,
    ]
    if cwd:
        arguments.extend(["-c", cwd])
    return arguments + [launch]


def tmux_argv_process_inventory_panes() -> List[str]:
    return [
        "tmux", "list-panes", "-a", "-F",
        "#{session_name}\t#{pane_pid}\t#{pane_current_command}",
    ]


def tmux_argv_scan_codex_panes() -> List[str]:
    return [
        "tmux", "list-panes", "-a", "-F",
        "#{pane_id}\t#{pane_current_command}\t#{pane_pid}\t#{history_size}\t"
        "#{session_name}",
    ]


def tmux_argv_capture_codex_pane(pane: str) -> List[str]:
    return ["tmux", "capture-pane", "-p", "-S", "-40", "-t", pane]


def tmux_argv_nudge_metadata(pane: str) -> List[str]:
    return [
        "tmux", "display-message", "-p", "-t", pane,
        "#{pane_id}\t#{pane_pid}\t#{pane_current_command}\t"
        "#{history_size}\t#{pane_start_command}\t#{pane_dead}",
    ]


def tmux_argv_action_metadata(pane: str) -> List[str]:
    return [
        "tmux", "display-message", "-p", "-t", pane,
        "#{pane_id}\t#{pane_pid}\t#{pane_current_command}\t"
        "#{history_size}\t#{pane_dead}",
    ]


def tmux_argv_nudge_capture(pane: str) -> List[str]:
    return [
        "tmux", "capture-pane", "-p", "-S",
        "-%d" % CLAUDE_WALL_CAPTURE_LINES, "-t", pane,
    ]


def tmux_argv_nudge_text(pane: str, text: str) -> List[str]:
    return ["tmux", "send-keys", "-t", pane, "-l", text]


def tmux_argv_nudge_enter(pane: str) -> List[str]:
    return ["tmux", "send-keys", "-t", pane, "Enter"]


def tmux_argv_resume_codex_steps(
    pane: str, probe_command: str,
) -> List[List[str]]:
    return [
        ["tmux", "set-option", "-p", "-t", pane, "remain-on-exit", "on"],
        ["tmux", "send-keys", "-t", pane, "C-c"],
        ["tmux", "send-keys", "-t", pane, "C-c"],
        ["tmux", "respawn-pane", "-k", "-t", pane, probe_command],
        ["tmux", "set-option", "-p", "-t", pane, "remain-on-exit", "off"],
    ]


def _exact_tmux_object_absence(kind: str, object_id: str) -> Tuple[bool, str]:
    """Require a target-specific tmux miss in addition to global omission."""

    # `display-message -t @missing` is unfortunately rc=0/empty on tmux 3.4.
    # These target-specific list commands have a stable exact-miss contract.
    if kind not in ("window", "session", "pane"):
        return False, "invalid exact-id object kind"
    arguments = tmux_argv_exact_absence(kind, object_id)
    code, output, error = run_command(arguments, timeout=10)
    expected_error = "can't find %s: %s" % (kind, object_id)
    if code != 0 and not output and error.strip() == expected_error:
        return True, ""
    if code == 0:
        if not output.strip():
            return False, "exact-id probe returned rc=0 with no identity"
        return False, "exact-id probe still sees %s as %s" % (
            object_id, output.strip(),
        )
    return False, "exact-id absence probe failed: %s" % (
        error.strip() or "unrecognized tmux error"
    )


def _read_exact_claude_replacement_owner(
    kind: str, object_id: str,
) -> Tuple[str, str]:
    arguments = tmux_argv_read_owner(kind, object_id)
    code, output, error = run_command(arguments, timeout=10)
    values = output.splitlines()
    if code != 0:
        # This is tmux's strict-scope representation of an unset user option;
        # it is an unowned object, not a transport or identity proof failure.
        if (
            code == 1 and output == ""
            and error.strip() == "invalid option: %s" % _CLAUDE_REPLACEMENT_OWNER_OPTION
        ):
            return "", ""
        return "", error.strip() or "exact owner-option read failed"
    if len(values) != 1 or not values[0]:
        return "", "exact owner-option read malformed"
    return values[0], ""


def _idless_replacement_identity(
    resolved: Resolved, reservation: Dict[str, Any],
    inventory_source: Optional[Callable[[], Dict[str, Dict[str, Any]]]],
) -> Tuple[Optional[Dict[str, Any]], str]:
    """Bind one ID-less object to one exact UUID-holding pane identity."""

    code, output, error = run_command(
        tmux_argv_uuid_pane_tree(resolved.object_id), timeout=10,
    )
    if code != 0:
        return None, error.strip() or "candidate pane inventory failed"
    pane_rows: List[Tuple[str, str]] = []
    for line in output.splitlines():
        fields = line.split("\t")
        if (
            len(fields) != 2 or not fields[0].startswith("%")
            or not fields[1].isdigit()
        ):
            return None, "candidate pane inventory malformed"
        pane_rows.append((fields[0], fields[1]))
    if not pane_rows:
        return None, "candidate has no parseable panes"
    original_pane = str(reservation.get("originalPaneId") or "")
    if original_pane and any(pane_id == original_pane for pane_id, _ in pane_rows):
        return None, "candidate pane tree still contains the original pane"
    source = inventory_source or _system_claude_inventory_source
    inventory = source() or {}
    session_id = str(reservation.get("sessionId") or "")
    if not session_id:
        return None, "journal has no pinned Claude UUID"
    holders = set(_live_claude_processes_with_uuid(
        session_id, None, inventory,
    ))
    matches: List[Tuple[str, str, str]] = []
    for pane_id, pane_pid in pane_rows:
        for holder in sorted(holders.intersection(
            set(_pane_process_tree(pane_pid, inventory))
        )):
            matches.append((pane_id, pane_pid, holder))
    if not matches:
        return None, "owner option matched but UUID holder was outside pane tree"
    if len(matches) != 1:
        return None, "UUID holder identity is ambiguous inside candidate pane tree"
    pane_id, pane_pid, agent_pid = matches[0]
    info = _inventory_claude_process_argv(agent_pid, inventory)
    started = _inventory_process_start_time(agent_pid, inventory)
    if info is None or started is None:
        return None, "UUID holder process identity is incomplete"
    return {
        "paneId": pane_id,
        "panePid": pane_pid,
        "agentPid": agent_pid,
        "agentStartedAt": started,
        "home": info[1],
        "sessionId": session_id,
    }, ""


def _idless_replacement_holds_uuid(
    resolved: Resolved, reservation: Dict[str, Any],
    inventory_source: Optional[Callable[[], Dict[str, Dict[str, Any]]]],
) -> Tuple[bool, str]:
    """Independently bind an ID-less journal to its UUID-holding pane tree."""

    identity, detail = _idless_replacement_identity(
        resolved, reservation, inventory_source,
    )
    return identity is not None, detail


def _strictly_mark_idless_replacement(
    kind: str, object_id: str, expected_owner: str,
    reservation: Dict[str, Any],
    inventory_source: Optional[Callable[[], Dict[str, Dict[str, Any]]]],
) -> Tuple[bool, str]:
    """Authorize marking a UUID-proved create, then strictly read it back."""

    owner, detail = _read_exact_claude_replacement_owner(kind, object_id)
    if detail:
        return False, detail
    if owner and owner != expected_owner:
        return False, "UUID candidate already has a different strict owner"
    if not owner:
        resolved = Resolved("found", object_id=object_id)
        identity, detail = _idless_replacement_identity(
            resolved, reservation, inventory_source,
        )
        if identity is None:
            return False, detail
        pane = str(identity["paneId"])
        source = inventory_source or _system_claude_inventory_source
        result, authorization = _run_authorized_claude_action(
            tmux_argv_set_owner(kind, object_id, expected_owner),
            pane, None, "rename", expected=identity,
            inventory_source=source,
        )
        if result is None:
            return False, "owner marking authorization refused: %s" % (
                authorization.reason,
            )
        if result[0] != 0:
            return False, result[2].strip() or "could not mark UUID-proved candidate"
        reservation.update({
            "paneId": pane,
            "replacementPanePid": str(identity["panePid"]),
            "replacementAgentPid": str(identity["agentPid"]),
            "replacementAgentStartedAt": identity["agentStartedAt"],
        })
        owner, detail = _read_exact_claude_replacement_owner(kind, object_id)
        if detail:
            return False, detail
    if owner != expected_owner:
        return False, "strict owner option did not prove our nonce"
    return True, ""

def _resolve_claude_replacement(
    reservation: Dict[str, Any],
    inventory_source: Optional[
        Callable[[], Dict[str, Dict[str, Any]]]
    ] = None,
) -> Resolved:
    """Resolve only from one rc-0, server-global stable-id inventory.

    The temporary display name is carried only for session-name restoration;
    it is never a selection key.  A journal without an object id (the create
    timeout case) is adopted only after both its object option and UUID-holding
    pane tree independently match the durable journal.
    """

    kind = str(reservation.get("kind") or "")
    if kind not in ("window", "session"):
        return Resolved("unreadable", detail="invalid replacement kind")
    arguments = tmux_argv_replacement_inventory(kind)
    code, output, error = run_command(arguments, timeout=10)
    if code != 0:
        return Resolved(
            "unreadable", detail=error.strip() or "global inventory failed"
        )

    objects: List[Resolved] = []
    for line in output.splitlines():
        fields = line.split("\t")
        if (
            kind == "window" and len(fields) == 4
            and fields[0].startswith("@") and fields[1].startswith("$")
        ):
            objects.append(Resolved(
                "found", fields[0], fields[1], fields[3], fields[2], "", True,
            ))
        elif (
            kind == "session" and len(fields) == 3
            and fields[0].startswith("$")
        ):
            objects.append(Resolved(
                "found", fields[0], fields[0], fields[2], fields[1], "", True,
            ))
        else:
            return Resolved(
                "unreadable", detail="global replacement inventory malformed"
            )

    expected_id = str(reservation.get("objectId") or "")
    expected_owner = str(reservation.get("ownerMarker") or "")
    if not expected_owner:
        return Resolved("unreadable", detail="journal owner marker missing")
    if len({item.object_id for item in objects}) != len(objects):
        return Resolved(
            "unreadable", detail="global replacement inventory has ambiguous stable ids",
        )

    def strict_candidate(item: Resolved) -> Tuple[Optional[Resolved], str]:
        """Prove one actual ownership/adoption candidate, never a bystander."""

        strict_owner, detail = _read_exact_claude_replacement_owner(
            kind, item.object_id,
        )
        if detail:
            return None, "strict owner read failed: %s" % detail
        if item.global_owner_observed and item.owner != strict_owner:
            return None, "global and strict owner observations disagree"
        return dataclasses.replace(item, owner=strict_owner), ""

    if expected_id:
        exact_rows = [item for item in objects if item.object_id == expected_id]
        if not exact_rows:
            absent, detail = _exact_tmux_object_absence(kind, expected_id)
            return (
                Resolved("absent") if absent
                else Resolved("unreadable", detail=detail)
            )
        if len(exact_rows) != 1:
            return Resolved(
                "unreadable", object_id=expected_id,
                detail="exact stable id is ambiguous in global inventory",
            )
        exact, detail = strict_candidate(exact_rows[0])
        if exact is None:
            return Resolved(
                "unreadable", object_id=expected_id, detail=detail,
            )
        if exact.owner == expected_owner:
            if reservation.get("idlessOwnerMarkerPending"):
                original_id = str((
                    reservation.get("originalSessionId") if kind == "session"
                    else reservation.get("originalWindowId")
                ) or "")
                if exact.object_id == original_id:
                    return Resolved(
                        "unreadable", detail="ID-less candidate overlaps original container",
                    )
                identity, detail = _idless_replacement_identity(
                    exact, reservation, inventory_source,
                )
                if identity is None:
                    return Resolved("unreadable", detail=detail)
                reservation.update({
                    "paneId": str(identity["paneId"]),
                    "replacementPanePid": str(identity["panePid"]),
                    "replacementAgentPid": str(identity["agentPid"]),
                    "replacementAgentStartedAt": identity["agentStartedAt"],
                    "replacementHome": str(identity["home"]),
                })
                reservation.pop("idlessOwnerMarkerPending", None)
                reservation["idlessOwnerMarkerConfirmed"] = True
                reservation["idlessOwnerMarkerConfirmedAt"] = time.time()
            return exact
        if not exact.owner:
            return dataclasses.replace(
                exact, state="unreadable", detail="exact object owner option empty",
            )
        return dataclasses.replace(
            exact, state="foreign", detail="exact object owner option differs",
        )

    if (
        kind == "session" and reservation.get("status") == "reserved"
        and not reservation.get("createIdentityUncertain")
        and any(item.name == str(reservation.get("name") or "") for item in objects)
    ):
        return Resolved("foreign", detail="session name collision before create")

    identity_uncertain = bool(
        reservation.get("createIdentityUncertain")
        or reservation.get("status") != "reserved"
    )
    if identity_uncertain:
        # The owner marker cannot exist before a timed-out create reply. First
        # select UUID-tree candidates without reading unrelated owner options;
        # then strictly prove only the unique contender before marking it.
        original_id = str((
            reservation.get("originalSessionId") if kind == "session"
            else reservation.get("originalWindowId")
        ) or "")
        uuid_candidates: List[Resolved] = []
        for candidate in objects:
            if candidate.object_id == original_id:
                continue
            holds_uuid, detail = _idless_replacement_holds_uuid(
                candidate, reservation, inventory_source,
            )
            if holds_uuid:
                uuid_candidates.append(candidate)
            elif detail.startswith("candidate pane inventory"):
                return Resolved("unreadable", detail=detail)
        unique_uuid_candidates = {
            candidate.object_id: candidate for candidate in uuid_candidates
        }
        if len(unique_uuid_candidates) != 1:
            return Resolved(
                "unreadable",
                detail=(
                    "ID-less create journal has ambiguous UUID holders"
                    if unique_uuid_candidates else
                    "ID-less create journal has no independently proved object"
                ),
            )
        candidate = next(iter(unique_uuid_candidates.values()))
        identity, detail = _idless_replacement_identity(
            candidate, reservation, inventory_source,
        )
        if identity is None:
            return Resolved(
                "unreadable", object_id=candidate.object_id, detail=detail,
            )
        reservation.update({
            "paneId": str(identity["paneId"]),
            "replacementPanePid": str(identity["panePid"]),
            "replacementAgentPid": str(identity["agentPid"]),
            "replacementAgentStartedAt": identity["agentStartedAt"],
            "replacementHome": str(identity["home"]),
        })
        strict_item, detail = strict_candidate(candidate)
        if strict_item is None:
            return Resolved(
                "unreadable", object_id=candidate.object_id, detail=detail,
            )
        if strict_item.owner and strict_item.owner != expected_owner:
            return Resolved(
                "unreadable", object_id=candidate.object_id,
                detail="UUID candidate already has a different strict owner",
            )
        if not strict_item.owner:
            marked, detail = _strictly_mark_idless_replacement(
                kind, candidate.object_id, expected_owner,
                reservation, inventory_source,
            )
            if not marked:
                return Resolved("unreadable", detail=detail)
        # Do not turn the first UUID-only observation into a same-call cleanup.
        # This checkpoint is mandatory even when the option already matches:
        # the daemon may have crashed after set-option but before journaling it.
        reservation["objectId"] = candidate.object_id
        if kind == "window":
            reservation["windowId"] = candidate.object_id
        reservation["idlessOwnerMarkerPending"] = True
        reservation["idlessOwnerMarkerSetAt"] = time.time()
        return Resolved(
            "unreadable",
            detail="ID-less UUID candidate marked; awaiting later strict confirmation",
        )

    # Normal owner-marker discovery selects only rows whose formatted global
    # observation matches our nonce; strict reads then prove those exact IDs.
    global_owned = [item for item in objects if item.owner == expected_owner]
    owned: List[Resolved] = []
    for item in global_owned:
        strict_item, detail = strict_candidate(item)
        if strict_item is None:
            return Resolved(
                "unreadable", object_id=item.object_id, detail=detail,
            )
        owned.append(strict_item)
    if len(owned) == 1:
        return owned[0]
    if owned:
        return Resolved(
            "unreadable", detail="multiple objects carry reservation owner marker"
        )
    return Resolved("absent")


def _has_actionable_claude_replacement_reservations(
    state: Dict[str, Any],
) -> bool:
    return any(
        isinstance(entry, dict)
        and entry.get("status") in _CLAUDE_REPLACEMENT_ACTIONABLE_STATUSES
        for entry in (
            state.get("claudeReplacementReservations") or {}
        ).values()
    )


def _claude_resume_executor_needed(
    hits: Sequence[Dict[str, Any]], state: Dict[str, Any],
) -> bool:
    return bool(hits) or _has_actionable_claude_replacement_reservations(state)


def _prune_claude_replacement_reservations(
    state: Dict[str, Any], now: float,
) -> int:
    """Bound completed replacement journals without touching live recovery work."""

    ledger = state.setdefault("claudeReplacementReservations", {})
    if not isinstance(ledger, dict):
        state["claudeReplacementReservations"] = {}
        return 0
    removed = 0
    grouped: Dict[str, List[Tuple[str, float]]] = {}
    for attempt_id, entry in list(ledger.items()):
        if not isinstance(entry, dict):
            ledger.pop(attempt_id, None)
            removed += 1
            continue
        if entry.get("status") in _CLAUDE_REPLACEMENT_ACTIONABLE_STATUSES:
            continue
        outcome_at = number(
            entry.get("completedAt")
            or entry.get("incidentAt")
            or entry.get("cutoverAt")
            or entry.get("replacementStartedAt")
            or entry.get("reservedAt")
        )
        if (
            outcome_at is None
            or float(now) - float(outcome_at)
            >= CLAUDE_REPLACEMENT_RESERVATION_SECONDS
        ):
            ledger.pop(attempt_id, None)
            removed += 1
            continue
        home = str(entry.get("home") or entry.get("targetHome") or "")
        grouped.setdefault(home, []).append((str(attempt_id), float(outcome_at)))
    for entries in grouped.values():
        entries.sort(key=lambda item: (item[1], item[0]), reverse=True)
        for attempt_id, _outcome_at in entries[
            CLAUDE_REPLACEMENT_RESERVATIONS_PER_HOME:
        ]:
            if attempt_id in ledger:
                ledger.pop(attempt_id, None)
                removed += 1
    return removed


def _persist_claude_replacement_reservations(
    state: Dict[str, Any], control_lock: Optional["ControlLock"],
) -> None:
    """Durably reserve replacement identity before tmux can create anything."""

    handle = _acquire_persistence_lock(control_lock)
    try:
        persisted = merge_state(load_json(STATE_PATH, {}))
        disk = persisted.setdefault("claudeReplacementReservations", {})
        memory = state.setdefault("claudeReplacementReservations", {})
        if isinstance(disk, dict) and isinstance(memory, dict):
            for attempt_id, entry in disk.items():
                memory.setdefault(str(attempt_id), copy.deepcopy(entry))
            persisted["claudeReplacementReservations"] = copy.deepcopy(memory)
        atomic_write(STATE_PATH, json.dumps(persisted, indent=2, sort_keys=True) + "\n")
    finally:
        if handle is not None:
            release_control_lock(handle)


_CLAUDE_RESUME_COUNTERS = (
    "resume_failed", "resume_skipped_attempted",
    "resume_skipped_owned_elsewhere", "panes_resumed",
    "panes_recreated_wrapper", "resume_shadow_would_act",
    "resume_shadow_blocked_by_guard",
    "resume_aborted_wall_gone",
    "create_aborted_stale", "original_kill_aborted_stale",
    "replacement_kill_aborted_stale", "handoff_aborted_stale",
    "modal_aborted_stale",
)


def _persist_claude_resume_outcome(
    state: Dict[str, Any], counter_before: Dict[str, int],
    incidents_before: Dict[str, Any], auto_resumes_before: int,
) -> None:
    """Merge one unlocked executor's deltas without losing control writes."""

    handle = acquire_control_lock()
    try:
        persisted = merge_state(load_json(STATE_PATH, {}))
        disk_counters = persisted.setdefault("operationalCounters", {})
        memory_counters = state.setdefault("operationalCounters", {})
        for name in _CLAUDE_RESUME_COUNTERS:
            before = int(counter_before.get(name, 0))
            after = int(memory_counters.get(name, 0))
            delta = max(0, after - before)
            combined = max(int(disk_counters.get(name, 0)), before) + delta
            disk_counters[name] = combined
            memory_counters[name] = combined
        disk_panes = persisted.setdefault("claudePanes", {})
        for pane, pane_state in (state.get("claudePanes") or {}).items():
            if isinstance(pane_state, dict):
                disk_panes[str(pane)] = copy.deepcopy(pane_state)
        disk_reservations = persisted.setdefault(
            "claudeReplacementReservations", {}
        )
        memory_reservations = state.setdefault(
            "claudeReplacementReservations", {}
        )
        if isinstance(disk_reservations, dict) and isinstance(
            memory_reservations, dict
        ):
            for attempt_id, entry in disk_reservations.items():
                memory_reservations.setdefault(
                    str(attempt_id), copy.deepcopy(entry)
                )
            persisted["claudeReplacementReservations"] = copy.deepcopy(
                memory_reservations
            )
        current_incidents = state.get("incidents") or {}
        disk_incidents = persisted.setdefault("incidents", {})
        for key, incident in current_incidents.items():
            if (
                isinstance(incident, dict)
                and incident.get("kind") == "resume-failed"
                and incident != incidents_before.get(key)
            ):
                disk_incidents[key] = copy.deepcopy(incident)
        memory_auto = int(state.get("claudeAutoResumes", 0))
        delta_auto = max(0, memory_auto - int(auto_resumes_before))
        combined_auto = max(
            int(persisted.get("claudeAutoResumes", 0)),
            int(auto_resumes_before),
        ) + delta_auto
        persisted["claudeAutoResumes"] = combined_auto
        state["claudeAutoResumes"] = combined_auto
        persisted["updatedAt"] = max(
            float(persisted.get("updatedAt") or 0.0), time.time()
        )
        atomic_write(
            STATE_PATH, json.dumps(persisted, indent=2, sort_keys=True) + "\n"
        )
    finally:
        release_control_lock(handle)


def _reserve_claude_replacement(
    state: Dict[str, Any], kind: str, session: str, label: str, now: float,
    log: Log, control_lock: Optional["ControlLock"], *,
    session_id: str = "", fingerprint: str = "",
    original_session_id: str = "",
) -> Tuple[Optional[Dict[str, Any]], str]:
    """Choose a live-unique name and durably bind it to an unguessable marker."""

    attempt_id = uuid.uuid4().hex
    safe_label = re.sub(r"[^A-Za-z0-9_-]+", "-", label)[:40] or "claude"
    name = "subswitch-%s-%s" % (safe_label, attempt_id[:8])
    owner_marker = "%s:%s" % (SYSTEM_CLOCK.boot_id, attempt_id)
    candidate = {
        "kind": kind, "name": name, "ownerMarker": owner_marker,
        "objectId": "", "status": "reserved",
    }
    resolved = _resolve_claude_replacement(candidate)
    if resolved.state == "unreadable":
        detail = "replacement uniqueness check failed: %s" % (
            resolved.detail or "unknown"
        )
        log.write("Claude AUTO-RESUME refused: %s" % detail, "ERROR")
        return None, detail
    if resolved.state != "absent":
        detail = "replacement collision left untouched: %s" % (
            resolved.detail or resolved.state
        )
        log.write("Claude AUTO-RESUME refused: %s" % detail, "WARN")
        return None, detail
    reservations = state.setdefault("claudeReplacementReservations", {})
    reservation: Dict[str, Any] = {
        "attemptId": attempt_id, "kind": kind, "session": session,
        "name": name, "ownerMarker": owner_marker,
        "reservedAt": float(now), "status": "reserved",
        "sessionId": session_id, "fingerprint": fingerprint,
        "originalSessionId": original_session_id,
    }
    reservations[attempt_id] = reservation
    _persist_claude_replacement_reservations(state, control_lock)
    return reservation, ""


def _claim_claude_resume(
    state: Dict[str, Any], pane: str, session_id: str, fingerprint: str,
    kind: str, session: str, label: str, now: float,
    original: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[Dict[str, Any]], str]:
    """Atomically claim one fingerprint and its future replacement identity."""

    handle = acquire_control_lock()
    try:
        persisted = merge_state(load_json(STATE_PATH, {}))
        disk_reservations = persisted.setdefault(
            "claudeReplacementReservations", {}
        )
        memory_reservations = state.setdefault(
            "claudeReplacementReservations", {}
        )
        if isinstance(disk_reservations, dict) and isinstance(
            memory_reservations, dict
        ):
            for attempt_id, entry in disk_reservations.items():
                memory_reservations.setdefault(
                    str(attempt_id), copy.deepcopy(entry)
                )
        disk_pane = persisted.setdefault("claudePanes", {}).setdefault(pane, {})
        memory_pane = state.setdefault("claudePanes", {}).setdefault(pane, {})
        if isinstance(disk_pane, dict):
            merged_pane = dict(memory_pane)
            merged_pane.update(disk_pane)
        else:
            merged_pane = dict(memory_pane)
        allowed, reason = _resume_attempt_allowed(
            merged_pane, session_id, fingerprint, now
        )
        if not allowed:
            state["claudePanes"][pane] = merged_pane
            return None, reason
        _record_resume_attempt(merged_pane, session_id, fingerprint, now)
        state["claudePanes"][pane] = copy.deepcopy(merged_pane)
        persisted["claudePanes"][pane] = copy.deepcopy(merged_pane)

        attempt_id = uuid.uuid4().hex
        safe_label = re.sub(r"[^A-Za-z0-9_-]+", "-", label)[:40] or "claude"
        reservation: Dict[str, Any] = {
            "attemptId": attempt_id,
            "kind": kind,
            "session": session,
            "name": "subswitch-%s-%s" % (safe_label, attempt_id[:8]),
            "ownerMarker": "%s:%s" % (SYSTEM_CLOCK.boot_id, attempt_id),
            "reservedAt": float(now),
            "status": "reserved",
            "sessionId": session_id,
            "fingerprint": fingerprint,
        }
        source = original if isinstance(original, dict) else {}
        reservation.update({
            "originalSessionId": str(source.get("tmuxSessionId") or ""),
            "originalWindowId": str(source.get("windowId") or ""),
            "originalPaneId": str(source.get("pane") or pane),
            "originalPanePid": str(source.get("pid") or ""),
            "originalAgentPid": str(
                source.get("claudePid") or source.get("agentPid") or ""
            ),
            "originalAgentStartedAt": source.get("agentStartedAt"),
            "home": str(source.get("home") or ""),
        })
        state.setdefault("claudeReplacementReservations", {})[attempt_id] = copy.deepcopy(
            reservation
        )
        persisted.setdefault("claudeReplacementReservations", {})[attempt_id] = copy.deepcopy(
            reservation
        )
        persisted["updatedAt"] = max(
            float(persisted.get("updatedAt") or 0.0), float(now)
        )
        atomic_write(
            STATE_PATH, json.dumps(persisted, indent=2, sort_keys=True) + "\n"
        )
        return state["claudeReplacementReservations"][attempt_id], ""
    finally:
        release_control_lock(handle)


def _claude_replacement_is_reserved(
    state: Dict[str, Any], reservation: Dict[str, Any],
) -> bool:
    attempt_id = str(reservation.get("attemptId") or "")
    stored = (state.get("claudeReplacementReservations") or {}).get(attempt_id)
    return bool(
        isinstance(stored, dict)
        and stored.get("ownerMarker") == reservation.get("ownerMarker")
        and stored.get("name") == reservation.get("name")
    )


def _reload_claude_replacement_claim(
    state: Dict[str, Any], reservation: Dict[str, Any],
) -> bool:
    """Reacquire briefly and prove the durable claim before cutover."""

    handle = acquire_control_lock()
    try:
        persisted = merge_state(load_json(STATE_PATH, {}))
        attempt_id = str(reservation.get("attemptId") or "")
        current = (
            persisted.get("claudeReplacementReservations") or {}
        ).get(attempt_id)
        if not isinstance(current, dict):
            return False
        valid = bool(
            current.get("ownerMarker") == reservation.get("ownerMarker")
            and current.get("name") == reservation.get("name")
            and current.get("status") == "created"
        )
        if valid:
            reservation.clear()
            reservation.update(current)
            state.setdefault("claudeReplacementReservations", {})[
                attempt_id
            ] = reservation
        return valid
    finally:
        release_control_lock(handle)


def _retry_claude_replacement_cleanup(
    reservation: Dict[str, Any], reason: str, detail: str,
) -> None:
    """Keep a transport-failed cleanup actionable instead of terminal.

    Every caller either has not touched the original yet or has just re-proved
    it alive, so returning the record to `created` lets
    `reconcile_claude_replacement_reservations` retry the same
    ownership-proved removal on a later tick.  A terminal status here strands
    the daemon's replacement beside the live original -- two writers holding
    `claude --resume <uuid>` on one transcript -- in a status reconciliation
    never revisits and pruning eventually deletes.
    """

    reservation["status"] = "created"
    reservation["cleanupStatus"] = reason
    reservation["cleanupFailedAt"] = time.time()
    reservation["cleanupFailureNote"] = detail


def _release_claude_resume_attempt_in_state(
    reservation: Dict[str, Any], state: Dict[str, Any],
) -> None:
    """Release one exact attempt from one state object without doing I/O."""

    # `_claim_claude_resume` rebinds the pane record, so read it from state.
    pane = str(reservation.get("originalPaneId") or "")
    pane_state = (state.get("claudePanes") or {}).get(pane)
    if not isinstance(pane_state, dict):
        return
    fingerprint = reservation.get("fingerprint")
    if pane_state.get("resumeAttemptFingerprint") != fingerprint:
        return
    pane_state.pop("resumeAttemptFingerprint", None)
    session_id = str(reservation.get("sessionId") or "")
    recorded_at = number(reservation.get("reservedAt"))
    attempts = pane_state.get("resumeAttempts")
    entry = attempts.get(session_id) if isinstance(attempts, dict) else None
    if not isinstance(entry, dict) or recorded_at is None:
        return
    timestamps = list(entry.get("timestamps") or [])
    for index in range(len(timestamps) - 1, -1, -1):
        value = timestamps[index]
        if isinstance(value, (int, float)) and float(value) == recorded_at:
            timestamps.pop(index)
            break
    entry["timestamps"] = timestamps
    if timestamps:
        entry["lastAttemptAt"] = float(timestamps[-1])
    else:
        attempts.pop(session_id, None)


def _release_claude_resume_attempt(
    reservation: Dict[str, Any], state: Dict[str, Any],
) -> None:
    """Durably release only this attempt's fingerprint and timestamp."""

    _release_claude_resume_attempt_in_state(reservation, state)
    handle = acquire_control_lock()
    try:
        persisted = merge_state(load_json(STATE_PATH, {}))
        _release_claude_resume_attempt_in_state(reservation, persisted)
        atomic_write(
            STATE_PATH, json.dumps(persisted, indent=2, sort_keys=True) + "\n"
        )
    finally:
        release_control_lock(handle)


def _release_failed_precreate_claim(
    reservation: Dict[str, Any], state: Dict[str, Any],
) -> None:
    """Atomically terminalize a no-create reservation and release its claim."""

    reservation.update({
        "status": "reservation-failed",
        "completedAt": time.time(),
        "completionNote": "pre-create uniqueness proof did not succeed",
    })
    _release_claude_resume_attempt_in_state(reservation, state)
    handle = acquire_control_lock()
    try:
        persisted = merge_state(load_json(STATE_PATH, {}))
        _release_claude_resume_attempt_in_state(reservation, persisted)
        pane = str(reservation.get("originalPaneId") or "")
        if pane:
            persisted.setdefault("claudePanes", {})[pane] = copy.deepcopy(
                (state.get("claudePanes") or {}).get(pane, {})
            )
        attempt_id = str(reservation.get("attemptId") or "")
        persisted.setdefault("claudeReplacementReservations", {})[
            attempt_id
        ] = copy.deepcopy(reservation)
        state.setdefault("claudeReplacementReservations", {})[
            attempt_id
        ] = reservation
        atomic_write(
            STATE_PATH, json.dumps(persisted, indent=2, sort_keys=True) + "\n"
        )
    finally:
        release_control_lock(handle)


def _finish_claude_replacement_cleanup(
    reservation: Dict[str, Any], state: Dict[str, Any], status: str,
) -> None:
    """Book one proved cleanup and release its retry claim exactly once."""

    reservation["status"] = status
    if reservation.get("rollbackPending"):
        _complete_pending_claude_rollback(reservation, state, time.time())
    else:
        _release_claude_resume_attempt(reservation, state)

def _cleanup_claude_replacement(
    kind: str, target: str, reservation: Dict[str, Any],
    state: Dict[str, Any], log: Log,
    inventory_source: Optional[
        Callable[[], Dict[str, Dict[str, Any]]]
    ] = None,
) -> str:
    """Resolve globally, prove exact ownership, then authorize one exact kill."""

    if not _claude_replacement_is_reserved(state, reservation):
        detail = "replacement reservation mismatch target=%s left untouched" % target
        _retry_claude_replacement_cleanup(
            reservation, "reservation-mismatch", detail,
        )
        log.write(detail, "WARN")
        return detail
    source = inventory_source or _system_claude_inventory_source
    resolved = _resolve_claude_replacement(reservation, source)
    if resolved.state not in ("found", "absent"):
        if reservation.get("idlessOwnerMarkerPending"):
            # The resolver has just written the first, non-destructive
            # UUID-only adoption checkpoint. A later reconciliation must see
            # it before this object can become a cleanup target.
            _persist_claude_replacement_reservations(state, None)
        detail = "replacement lookup unreadable: %s; cleanup retried" % (
            resolved.detail or resolved.state
        )
        _retry_claude_replacement_cleanup(
            reservation, "lookup-unreadable", detail,
        )
        log.write(detail, "WARN")
        return detail
    if resolved.state == "absent":
        _finish_claude_replacement_cleanup(
            reservation, state, "absent-after-create",
        )
        return ""
    if not reservation.get("objectId"):
        reservation["objectId"] = resolved.object_id
        if str(reservation.get("kind") or kind) == "window":
            reservation["windowId"] = resolved.object_id
        reservation["adoptedFromIdlessAt"] = time.time()
        reservation.pop("createIdentityUncertain", None)
        _persist_claude_replacement_reservations(state, None)
    elif reservation.get("idlessOwnerMarkerConfirmed"):
        # Persist the second-tick UUID/tree + strict-owner confirmation before
        # any destructive tmux command.
        _persist_claude_replacement_reservations(state, None)

    target = resolved.object_id
    kind = str(reservation.get("kind") or kind)
    pane = str(reservation.get("paneId") or "")
    if not pane:
        detail = "replacement pane identity unavailable target=%s; cleanup retried" % target
        _retry_claude_replacement_cleanup(
            reservation, "pane-unavailable", detail,
        )
        log.write(detail, "WARN")
        return detail
    expected = {
        "paneId": pane,
        "panePid": str(reservation.get("replacementPanePid") or ""),
        "agentPid": str(reservation.get("replacementAgentPid") or ""),
        "agentStartedAt": reservation.get("replacementAgentStartedAt"),
        "home": str(
            reservation.get("replacementHome")
            or reservation.get("targetHome") or reservation.get("home") or ""
        ),
        "sessionId": str(reservation.get("sessionId") or ""),
    }
    result, authorization = _run_authorized_claude_action(
        tmux_argv_cleanup(kind, target), pane, None, "replacement-kill",
        expected=expected, inventory_source=source,
    )
    if result is None:
        _increment_operational_counter(state, "replacement_kill_aborted_stale")
        detail = "replacement cleanup authorization refused target=%s: %s" % (
            target, authorization.reason,
        )
        _retry_claude_replacement_cleanup(
            reservation, "authorization-refused", detail,
        )
        log.write(detail, "WARN")
        return detail
    if result[0] == 0:
        _finish_claude_replacement_cleanup(reservation, state, "cleaned")
        reservation.pop("cleanupStatus", None)
        reservation.pop("cleanupFailedAt", None)
        return ""
    log.write(
        "Claude auto-resume remove abandoned replacement failed: %s"
        % result[2].strip(),
        "ERROR",
    )
    detail = "replacement cleanup failed target=%s" % target
    _retry_claude_replacement_cleanup(reservation, "cleanup-failed", detail)
    return detail

def _cleanup_named_claude_replacement(
    reservation: Dict[str, Any], state: Dict[str, Any], log: Log,
    inventory_source: Optional[
        Callable[[], Dict[str, Dict[str, Any]]]
    ] = None,
) -> str:
    """Resolve an uncertain create by object option plus UUID, never by name."""

    return _cleanup_claude_replacement(
        str(reservation.get("kind") or ""),
        str(reservation.get("objectId") or ""),
        reservation, state, log,
        inventory_source or _system_claude_inventory_source,
    )

def _tmux_object_is_absent(error: str, object_type: str = "") -> bool:
    value = str(error or "").lower()
    nouns = (object_type,) if object_type in ("pane", "session", "window") else (
        "pane", "session", "window",
    )
    return any(
        marker in value for noun in nouns
        for marker in ("can't find %s" % noun, "no such %s" % noun)
    )


def _reverify_original_claude_pane(
    reservation: Dict[str, Any], hit: Dict[str, Any], session_id: str,
    inventory_source: Callable[[], Dict[str, Dict[str, Any]]], log: Log,
    include_identity: bool = False,
) -> Any:
    """Re-prove pinned pane/process identity from a global stable-id inventory."""

    def result(
        status: str, reason: str, identity: Optional[Dict[str, str]] = None,
    ) -> Any:
        # Keep the historical two-tuple seam for external callers/tests while
        # giving destructive callers the stable current pane/window/session.
        if include_identity:
            return status, reason, identity or {}
        return status, reason

    pane = str(reservation.get("originalPaneId") or "")
    code, metadata, error = run_command(
        tmux_argv_original_pane_inventory(), timeout=10,
    )
    if code != 0:
        return result("unreadable", "original pane identity unreadable: %s" % error.strip())
    rows = [
        line.rstrip("\n").split("\t") for line in metadata.splitlines()
    ]
    if any(
        len(row) != 5
        or not row[0].startswith("$")
        or not row[1].startswith("@")
        or not row[2].startswith("%")
        or not row[3].isdigit()
        or row[4] not in ("0", "1")
        for row in rows
    ):
        return result("unreadable", "global pane inventory malformed")
    pane_ids = [row[2] for row in rows]
    if len(set(pane_ids)) != len(pane_ids):
        return result("unreadable", "global pane inventory has ambiguous stable ids")
    fields = next(
        (row for row in rows if row[2] == pane), None
    )
    if fields is None:
        absent, detail = _exact_tmux_object_absence("pane", pane)
        if absent:
            return result("gone", "global and exact pane probes prove original absent")
        return result("unreadable", "global pane inventory omitted pane: %s" % detail)
    if (
        fields[3] != str(reservation.get("originalPanePid") or "")
        or fields[4] == "1"
    ):
        return result("changed", "original tmux object identity changed")

    inventory = inventory_source() or {}
    info = _pane_claude_info(fields[3], inventory)
    agent_pid = str((info or {}).get("claudePid") or "")
    expected_agent = str(reservation.get("originalAgentPid") or "")
    expected_started = reservation.get("originalAgentStartedAt")
    if (
        info is None
        or not expected_agent
        or agent_pid != expected_agent
        or expected_started is None
        or _inventory_process_start_time(agent_pid, inventory) != expected_started
    ):
        return result("changed", "original Claude process identity changed")
    holders = set(_live_claude_processes_with_uuid(session_id, None, inventory))
    pane_tree = set(_pane_process_tree(fields[3], inventory))
    if agent_pid not in holders or agent_pid not in pane_tree:
        return result("changed", "original UUID holder changed")

    capture_code, capture, capture_error = run_command(
        tmux_argv_capture_pane(pane, -15), timeout=10,
    )
    if capture_code != 0:
        return result("unreadable", "original pane capture failed: %s" % capture_error.strip())
    readiness = _claude_resume_readiness(
        capture, fields[3], False, str(hit.get("home") or ""), session_id,
        inventory, agent_pid=agent_pid,
        expected_wall=str(hit.get("wallStatus") or "") or None,
        expected_pane_pid=str(reservation.get("originalPanePid") or "") or None,
        expected_agent_pid=expected_agent,
        expected_agent_started_at=expected_started,
    )
    if not readiness.expected_wall_current:
        return result("wall-gone", "original wall is no longer current")
    if not readiness.ready:
        return result("unreadable", "original pane readiness is no longer proved")
    identity = {
        "paneId": fields[2], "windowId": fields[1], "sessionId": fields[0],
    }
    moved = bool(
        fields[0] != str(reservation.get("originalSessionId") or "")
        or fields[1] != str(reservation.get("originalWindowId") or "")
    )
    return result(
        "alive", "original pane moved containers" if moved else "", identity,
    )


def _cleanup_expired_owned_elsewhere_orphan(
    state: Dict[str, Any], reservation: Dict[str, Any], holder_pids: Iterable[str],
    inventory: Dict[str, Dict[str, Any]], log: Log,
) -> set:
    """Remove one expired, ownership-proven daemon orphan by stable object id."""

    if reservation.get("status") != "created":
        return set()
    pane = str(reservation.get("paneId") or "")
    code, output, _ = run_command(
        tmux_argv_orphan_pane_identity(pane), timeout=10,
    )
    fields = output.rstrip("\n").split("\t") if code == 0 else []
    if len(fields) != 2 or fields[0] != pane:
        return set()
    pane_holders = set(_pane_process_tree(fields[1], inventory)) & {
        str(pid) for pid in holder_pids
    }
    resolved = _resolve_claude_replacement(reservation)
    if resolved.state != "found" or not pane_holders:
        return set()
    detail = _cleanup_claude_replacement(
        str(reservation.get("kind") or ""),
        resolved.object_id, reservation, state, log, lambda: inventory,
    )
    _persist_claude_replacement_reservations(state, None)
    if detail or reservation.get("status") != "cleaned":
        return set()
    return pane_holders


def _warn_unresolvable_cutover_reclaim(
    reservation: Dict[str, Any], log: Log, detail: str,
    now: Optional[float] = None,
) -> bool:
    """Log one unresolvable reclaim at most once per ten minutes per record.

    The record stays `cutover` and its `resume-failed` incident stays open;
    only the per-tick repetition of the same line is suppressed.  Returns
    whether the record changed, so the caller persists the new stamp.
    """

    moment = time.time() if now is None else float(now)
    last = number(reservation.get("reclaimWarnAt"))
    if last is not None and moment - float(last) < CUTOVER_RECLAIM_WARN_SECONDS:
        return False
    reservation["reclaimWarnAt"] = moment
    log.write(detail, "WARN")
    return True


def _finalize_cutover_recovery(
    reservation: Dict[str, Any], state: Dict[str, Any], log: Log,
    now: Optional[float] = None,
    inventory_source: Optional[
        Callable[[], Dict[str, Dict[str, Any]]]
    ] = None,
) -> bool:
    """Recover a cutover journal without ever deleting its user-owned object."""

    kind = str(reservation.get("kind") or "")
    session = str(reservation.get("session") or "")
    source = inventory_source or _system_claude_inventory_source
    resolved = _resolve_claude_replacement(reservation, source)
    if resolved.state == "unreadable":
        detail = resolved.detail or "global replacement inventory unreadable"
        changed = reservation.get("cleanupStatus") != "lookup-unreadable"
        reservation["cleanupStatus"] = "lookup-unreadable"
        reservation["cleanupFailureNote"] = detail
        log.write(
            "Claude replacement cutover lookup unreadable: %s" % detail,
            "WARN",
        )
        return changed
    if resolved.state == "found":
        target = resolved.object_id
        replacement_pane = str(reservation.get("paneId") or "")
        replacement_identity = {
            "paneId": replacement_pane,
            "panePid": str(reservation.get("replacementPanePid") or ""),
            "agentPid": str(reservation.get("replacementAgentPid") or ""),
            "agentStartedAt": reservation.get("replacementAgentStartedAt"),
            "home": str(
                reservation.get("replacementHome")
                or reservation.get("targetHome") or reservation.get("home") or ""
            ),
            "sessionId": str(reservation.get("sessionId") or ""),
        }
        if kind == "session" and resolved.name != session:
            rename_result, rename_authorization = _run_authorized_claude_action(
                tmux_argv_rename_session(target, session),
                replacement_pane, None, "rename",
                expected=replacement_identity, inventory_source=source,
            )
            if rename_result is None or rename_result[0] != 0:
                rename_error = (
                    rename_authorization.reason
                    if rename_result is None else rename_result[2].strip()
                )
                return _warn_unresolvable_cutover_reclaim(
                    reservation, log,
                    "Claude replacement reclaim unresolved attempt=%s "
                    "target=%s: %s" % (
                        str(reservation.get("attemptId") or "unknown"),
                        target, rename_error or "unknown",
                    ),
                    now,
                )
            _increment_operational_counter(state, "panes_recreated_wrapper")
        if reservation.get("handoffPending"):
            if not replacement_pane or not _claude_prompt_and_message(
                replacement_pane, log, reservation=reservation,
                state=state, inventory_source=source,
            ):
                _release_claude_resume_attempt(reservation, state)
                return _warn_unresolvable_cutover_reclaim(
                    reservation, log,
                    "Claude replacement handoff unresolved attempt=%s "
                    "target=%s" % (
                        str(reservation.get("attemptId") or "unknown"), target,
                    ), now,
                )
            original_pane = str(reservation.get("originalPaneId") or "")
            completed_at = time.time()
            state.setdefault("claudePanes", {}).setdefault(
                replacement_pane, {}
            ).update({
                "lastResumeAt": completed_at,
                "target": str(
                    reservation.get("targetHome") or "active-global"
                ),
                "sessionId": str(reservation.get("sessionId") or ""),
            })
            if original_pane:
                state.setdefault("claudePanes", {}).setdefault(
                    original_pane, {}
                ).update({
                    "lastResumeAt": completed_at,
                    "fingerprint": str(reservation.get("fingerprint") or ""),
                    "target": str(
                        reservation.get("targetHome") or "active-global"
                    ),
                    "sessionId": str(reservation.get("sessionId") or ""),
                })
                resolve_incident(
                    state, "claude", original_pane, "resume-failed",
                    completed_at, log, False, detail="resume recovered",
                )
            state["claudeAutoResumes"] = int(
                state.get("claudeAutoResumes", 0)
            ) + 1
            _increment_operational_counter(state, "panes_resumed")
        reservation.update({
            "status": "completed-recovered",
            "completedAt": time.time(),
            "completionNote": "startup finalized an interrupted cutover",
        })
        reservation.pop("handoffPending", None)
        reservation.pop("cleanupStatus", None)
        log.write(
            "Claude replacement restart finalized live cutover target=%s" % target,
            "WARN",
        )
        return True

    reservation.update({
        "status": "cutover-incident",
        "incidentAt": time.time(),
        "completionNote": (
            "cutover replacement stable id has a foreign owner"
            if resolved.object_id else "cutover replacement is absent"
        ),
    })
    attempt_id = str(reservation.get("attemptId") or "unknown")
    open_incident(
        state, "claude", attempt_id, "resume-cutover", "replacement-missing",
        "Claude resume cutover %s cannot prove its replacement is alive; no tmux "
        "object was removed." % attempt_id,
        "inspect the tmux session and resume the pinned Claude UUID manually",
        None, time.time(), log, False,
    )
    log.write(
        "Claude replacement restart found dead/unproved cutover attempt=%s; "
        "left every tmux object untouched" % attempt_id,
        "ERROR",
    )
    return True

def _complete_pending_claude_rollback(
    reservation: Dict[str, Any], state: Dict[str, Any], now: float,
) -> bool:
    """Finish a rollback whose replacement removal only succeeded on retry."""

    if not reservation.get("rollbackPending"):
        return False
    reservation.pop("rollbackPending", None)
    note = str(reservation.get("completionNote") or "")
    reservation.update({
        "status": "rolled-back",
        "completedAt": float(now),
        "completionNote": (
            "%s; replacement removed by reconciliation" % note if note
            else "replacement removed by reconciliation"
        ),
    })
    _release_claude_resume_attempt(reservation, state)
    return True


def _reconcile_unreadable_original_cutover(
    reservation: Dict[str, Any], state: Dict[str, Any], log: Log, now: float,
    inventory_source: Optional[Callable[[], Dict[str, Dict[str, Any]]]],
) -> Tuple[bool, int]:
    """Resolve an uncertain original kill before touching either holder."""

    source = inventory_source or _system_claude_inventory_source
    status, reason = _reverify_original_claude_pane(
        reservation, {"home": str(reservation.get("home") or "")},
        str(reservation.get("sessionId") or ""), source, log,
    )
    if status == "unreadable":
        detail = reason or status
        changed = reservation.get("originalUnreadable") != detail
        reservation["originalUnreadable"] = detail
        return changed, 0
    if status == "gone":
        reservation.pop("originalUnreadable", None)
        reservation.pop("rollbackPending", None)
        return _finalize_cutover_recovery(
            reservation, state, log, now,
        ), 0

    detail = _cleanup_named_claude_replacement(
        reservation, state, log, inventory_source,
    )
    if reservation.get("status") == "rolled-back":
        reservation.pop("originalUnreadable", None)
        return True, 1
    if reservation.get("status") in ("cleaned", "absent-after-create"):
        reservation.pop("originalUnreadable", None)
        return _complete_pending_claude_rollback(
            reservation, state, now,
        ), 1
    if reservation.get("status") == "created":
        # A cleanup transport failure cannot be retried without first proving
        # the original alive again on that later tick.
        reservation["status"] = "cutover"
        reservation["originalUnreadable"] = detail or "cleanup unproved"
    return True, 0


def reconcile_claude_replacement_reservations(
    state: Dict[str, Any], log: Log, now: Optional[float] = None,
    inventory_source: Optional[
        Callable[[], Dict[str, Dict[str, Any]]]
    ] = None,
) -> int:
    """Recover journals; a cutover object is user-owned and is never removed."""

    moment = time.time() if now is None else float(now)
    cleaned = 0
    changed = False
    for reservation in (
        state.get("claudeReplacementReservations") or {}
    ).values():
        if (
            isinstance(reservation, dict)
            and reservation.get("status") == "cutover"
            and reservation.get("rollbackPending")
            and reservation.get("originalUnreadable")
        ):
            recovered, removed = _reconcile_unreadable_original_cutover(
                reservation, state, log, moment, inventory_source,
            )
            changed = recovered or changed
            cleaned += removed
            continue
        if isinstance(reservation, dict) and reservation.get("status") == "cutover":
            changed = _finalize_cutover_recovery(
                reservation, state, log, moment,
                inventory_source=inventory_source,
            ) or changed
            continue
        if (
            not isinstance(reservation, dict)
            or reservation.get("status") not in ("reserved", "created")
        ):
            continue
        started = number(
            reservation.get("replacementStartedAt")
            or reservation.get("reservedAt")
        )
        timeout = _resume_ready_timeout({
            "resumeReadyTimeoutSeconds": reservation.get("readyTimeoutSeconds")
        })
        if started is not None and moment - float(started) < timeout:
            continue
        before = str(reservation.get("status") or "")
        rollback_was_pending = bool(reservation.get("rollbackPending"))
        detail = _cleanup_named_claude_replacement(
            reservation, state, log,
            inventory_source or _system_claude_inventory_source,
        )
        changed = changed or str(reservation.get("status") or "") != before
        # `absent-after-create` is only assigned after a successful listing,
        # so both statuses prove that no replacement remains.
        if reservation.get("status") in ("cleaned", "absent-after-create"):
            cleaned += 1
            changed = _complete_pending_claude_rollback(
                reservation, state, moment,
            ) or changed
        elif rollback_was_pending and reservation.get("status") == "rolled-back":
            cleaned += 1
        if detail:
            log.write(
                "Claude replacement restart reconciliation: %s" % detail,
                "WARN",
            )
    if changed:
        _persist_claude_replacement_reservations(state, None)
    return cleaned


def resume_claude_panes(
    hits: Sequence[Dict[str, Any]], result: PolicyResult, config: Dict[str, Any],
    state: Dict[str, Any], now: float, enforce: bool, log: Log,
    landed_account: Optional[str] = None,
    inventory_source: Optional[Callable[[], Dict[str, Dict[str, Any]]]] = None,
    control_lock: Optional["ControlLock"] = None,
    selection_snapshot: Optional[ProviderSnapshot] = None,
) -> List[str]:
    """Replace a walled Claude pane only with a process-pinned session UUID."""

    moved: List[str] = []
    requested = _resume_subject(config)
    if requested:
        hits = [
            hit for hit in hits if _resume_subject_matches(hit, requested)
        ]
    # The tick's lock phase only queues this executor.  No process or tmux
    # observation is trustworthy enough to justify holding the machine-wide
    # control capability for as long as replacement startup can take.
    if _has_control_lock(control_lock):
        return moved
    watcher = config.get("watcher", {})
    if not watcher.get("autoResume", True):
        return moved
    counter_before = {
        name: int((state.get("operationalCounters") or {}).get(name, 0))
        for name in _CLAUDE_RESUME_COUNTERS
    }
    incidents_before = copy.deepcopy(state.get("incidents") or {})
    auto_resumes_before = int(state.get("claudeAutoResumes", 0))
    reconcile_claude_replacement_reservations(
        state, log, now, inventory_source=inventory_source,
    )
    wall_signatures = _configured_signatures(
        config, "claudeWallSignatures", DEFAULT_CLAUDE_WALL_SIGNATURES
    )
    panes = state.setdefault("claudePanes", {})
    debounce = max(600.0, _cfg_num(watcher, "debounceSeconds", 600))
    mode = _resume_mode(config)
    for hit in hits:
        capture = str(hit.get("screenCapture") or "")
        if (
            not hit.get("authDead")
            and capture
            and hit.get("wallStatus")
            and _claude_wall_match(capture, wall_signatures) is None
        ):
            continue
        pane = str(hit.get("pane") or "")
        if not pane:
            continue
        pane_state = panes.setdefault(pane, {})
        shadow_session_id = str(hit.get("sessionId") or "")
        shadow_remedy = ""
        if mode == "shadow" and (
            (sys.platform.startswith("linux") and hit.get("session"))
            or shadow_session_id
        ):
            shadow_remedy = _resume_manual_remedy(
                "claude", hit, shadow_session_id
            )
            pane_state["shadowManualRemedy"] = shadow_remedy
        if now - float(pane_state.get("lastResumeAt", 0.0)) < debounce:
            if mode == "shadow":
                _shadow_resume(
                    state, log, "block", hit, shadow_session_id,
                    str(hit.get("home") or ""), "?", ["debounce"], blocked=True,
                )
            continue
        inventory = inventory_source() if inventory_source is not None else {}
        hit_account = str(hit.get("accountId") or _claude_hit_account_id(
            str(hit.get("home") or ""), ProviderSnapshot("claude", "", tuple()), config
        ) or "")
        landed_evaluation = next(
            (
                item for item in result.accounts
                if item.account_id == landed_account
            ),
            None,
        )
        landed_admissible = bool(
            landed_evaluation is not None
            and _claude_resume_target_admissible(result, landed_evaluation)
        )
        landed_last_resort = bool(
            landed_account
            and landed_account != hit_account
            and landed_account not in result.next_state.auth_dead_accounts.get("claude", {})
            and landed_account not in result.next_state.exhausted
            and any(
                isinstance(decision, SwitchDecision)
                and decision.reason == "confirmed-wall target=last-resort"
                and decision.to_account_id == landed_account
                and decision.from_account_id == hit_account
                for decision in result.decisions
            )
        )
        homes = {
            str(index): home
            for index, home in enumerate(resolve_claude_homes(config), 1)
        }
        if not (
            landed_account
            and landed_account != hit_account
            and (landed_admissible or landed_last_resort)
        ):
            log.write(
                "Claude usage-limit pane hit but no different landed healthy target",
                "WARN",
            )
            if mode == "shadow":
                _shadow_resume(
                    state, log, "block", hit, str(hit.get("sessionId") or ""),
                    str(hit.get("home") or ""), "?", ["landed-target=no"],
                    blocked=True,
                )
            continue
        if str(hit.get("wallKind") or "").lower() == "fable":
            floor = _claude_fable_floor(config)
            target_eval = landed_evaluation
            headroom = (
                fable_headroom_percent(target_eval)
                if target_eval is not None else 0.0
            )
            if target_eval is None or headroom < floor:
                log.write(
                    "Claude pane %s resume refused: landed target %s holds "
                    "%.0f%% Fable headroom, below the %.0f%% floor"
                    % (pane, landed_account or "?", headroom, floor),
                    "WARN",
                )
                if mode == "shadow":
                    _shadow_resume(
                        state, log, "block", hit,
                        str(hit.get("sessionId") or ""),
                        str(hit.get("home") or ""), str(landed_account),
                        ["fable-headroom"], blocked=True,
                    )
                continue
            landing_ok, landing_reason, landing_headroom = (
                _claude_landing_fable_headroom(
                    selection_snapshot, state, config,
                    str(landed_account), now,
                )
            )
            if not landing_ok:
                log.write(
                    "Claude pane %s resume refused: landing-fable-headroom "
                    "target=%s reason=%s headroom=%.0f%% floor=%.0f%%"
                    % (
                        pane, landed_account or "?", landing_reason,
                        landing_headroom, floor,
                    ),
                    "WARN",
                )
                if mode == "shadow":
                    _shadow_resume(
                        state, log, "block", hit,
                        str(hit.get("sessionId") or ""),
                        str(hit.get("home") or ""), str(landed_account),
                        ["landing-fable-headroom"], blocked=True,
                    )
                continue
        target_home = homes.get(landed_account) if landed_account else None
        if homes and target_home is None:
            log.write(
                "Claude pane %s resume deferred: landed target has no configured home"
                % pane,
                "WARN",
            )
            if mode == "shadow":
                _shadow_resume(
                    state, log, "block", hit, str(hit.get("sessionId") or ""),
                    str(hit.get("home") or ""), str(landed_account),
                    ["target-home-missing"], blocked=True,
                )
            continue
        guards = ["landed-target", "target-home"]
        source, session_id = claude_resume_uuid(hit, watcher, log, inventory)
        expected_wall = (
            str(hit.get("wallStatus") or "") or None
            if not hit.get("authDead") else None
        )
        initial_ready = _authorize_claude_resume_observation(
            capture, hit, pane_state, state, now, log, inventory,
            str(session_id or hit.get("sessionId") or ""), expected_wall,
            pane_dead=bool(hit.get("paneDead")),
        )
        if session_id is None:
            log.write("Claude AUTO-RESUME refused pane=%s: no validated pinned UUID" % pane, "ERROR")
            if mode == "shadow":
                _shadow_resume(
                    state, log, "block", hit, "", str(hit.get("home") or ""),
                    target_home or "active-global", guards + ["uuid-missing"],
                    blocked=True,
                )
            continue
        guards.append("uuid-pinned")
        if not initial_ready:
            if mode == "shadow":
                _shadow_resume(
                    state, log, "block", hit, session_id,
                    str(hit.get("home") or ""), target_home or "active-global",
                    guards + ["current-idle-pinned=no"], blocked=True,
                )
            continue
        guards.extend(["current-idle", "no-children", "identity-pinned"])
        if mode == "shadow":
            shadow_remedy = _resume_manual_remedy("claude", hit, session_id)
            pane_state["shadowManualRemedy"] = shadow_remedy
        fingerprint = str(hit.get("fingerprint") or "")
        old_pids = {str(pid) for pid in hit.get("pids", [])}
        jsonl_path = str(hit.get("jsonlPath") or "") or None
        live = set(_live_claude_processes_with_uuid(
            session_id,
            jsonl_path,
            inventory,
        ))
        if live - old_pids:
            elsewhere_minutes = _cfg_num(
                watcher, "resumeOwnedElsewhereMinutes",
                RESUME_OWNED_ELSEWHERE_MINUTES,
            )
            owned_elsewhere = _recent_owned_elsewhere_reservation(
                state, session_id, fingerprint, now,
                elsewhere_minutes,
            )
            owned_claim = _owned_elsewhere_reservation(
                state, session_id, fingerprint,
            )
            if owned_elsewhere is None and owned_claim is not None:
                removed_holders = _cleanup_expired_owned_elsewhere_orphan(
                    state, owned_claim, live - old_pids, inventory, log,
                )
                if removed_holders:
                    live -= removed_holders
            recent_external = _recent_external_uuid_holder(
                live - old_pids, inventory, now, elsewhere_minutes,
            )
            if live - old_pids and (owned_elsewhere is not None or recent_external):
                _increment_operational_counter(
                    state, "resume_skipped_owned_elsewhere"
                )
                log.write(
                    "Claude AUTO-RESUME skipped pane=%s reason=owned-elsewhere "
                    "attempt=%s holders=%s"
                    % (
                        pane,
                        (owned_elsewhere or {}).get("attemptId") or "external",
                        ",".join(sorted(live - old_pids)),
                    )
                )
                continue
            if live - old_pids:
                log.write("Claude AUTO-RESUME refused pane=%s: UUID is live elsewhere" % pane, "ERROR")
                _resume_failed(
                    "claude", hit, session_id,
                    "UUID live elsewhere pids=%s" % ",".join(sorted(live - old_pids)),
                    state, now, log, bool(config.get("_notifyEnabled", True)), control_lock,
                )
                if mode == "shadow":
                    _shadow_resume(
                        state, log, "block", hit, session_id,
                        str(hit.get("home") or ""), target_home or "active-global",
                        guards + ["uuid-live-elsewhere"], blocked=True,
                    )
                continue
        guards.append("uuid-not-live-elsewhere")
        session, window, old_window = (str(hit.get(key) or "") for key in ("session", "window", "windowId"))
        if not session or not window or not old_window:
            log.write("Claude AUTO-RESUME refused pane=%s: tmux session/window metadata missing" % pane, "ERROR")
            if mode == "shadow":
                _shadow_resume(
                    state, log, "block", hit, session_id,
                    str(hit.get("home") or ""), target_home or "active-global",
                    guards + ["tmux-metadata-missing"], blocked=True,
                )
            continue
        guards.append("tmux-metadata")
        command_parts = [str(Path.home() / ".local" / "bin" / "claude"), "--resume", session_id]
        if target_home:
            command_parts = ["env", "CLAUDE_CONFIG_DIR=%s" % target_home] + command_parts
        command = shlex.join(command_parts)
        wrapper_name = str(
            watcher.get("wrapperProgram") or DEFAULT_CLAUDE_WRAPPER_PROGRAM
        )
        pane_start = str(hit.get("paneStartCommand") or "")
        # Watcher-produced hits always carry this field. An empty tmux start
        # command still lacks the wrapper and is therefore the dangerous
        # direct-program shape; legacy injected callers that omit the field
        # retain the established placeholder-window path.
        try:
            pane_start_argv = shlex.split(pane_start)
        except ValueError:
            pane_start_argv = []
        first_program = Path(pane_start_argv[0]).name if pane_start_argv else ""
        bare_claude = (
            "paneStartCommand" in hit
            and first_program != Path(wrapper_name).name
        )
        action = "new-session" if bare_claude else "new-window"
        wrapper_command: Optional[str] = None
        replacement_session = ""
        if bare_claude:
            if not str(hit.get("tmuxSessionId") or ""):
                log.write(
                    "Claude AUTO-RESUME refused pane=%s: stable tmux session id missing"
                    % pane,
                    "ERROR",
                )
                if mode == "shadow":
                    _shadow_resume(
                        state, log, "block", hit, session_id,
                        str(hit.get("home") or ""), target_home or "active-global",
                        guards + ["tmux-session-id-missing"], blocked=True,
                    )
                continue
            # A direct-Claude sole window disappears with its tmux session as
            # soon as Claude exits. Build the wrapped replacement as a separate
            # session first, then stop the old session and atomically reclaim
            # its name. There is always at least one live tmux window.
            wrapper = (
                wrapper_name
                if os.path.isabs(wrapper_name) and Path(wrapper_name).is_file()
                else shutil.which(wrapper_name)
            )
            if not wrapper:
                log.write(
                    "Claude AUTO-RESUME refused pane=%s: wrapper %s unavailable"
                    % (pane, wrapper_name),
                    "ERROR",
                )
                open_incident(
                    state, "claude", pane, "resume-wrapper-missing", "unavailable",
                    "pane %s runs Claude without wrapper; %s is unavailable"
                    % (pane, wrapper_name),
                    "install %s for pane %s" % (wrapper_name, pane),
                    None, now, log, bool(config.get("_notifyEnabled", True)),
                    control_lock=control_lock,
                )
                if mode == "shadow":
                    _shadow_resume(
                        state, log, "block", hit, session_id,
                        str(hit.get("home") or ""), target_home or "active-global",
                        guards + ["wrapper-unavailable"], blocked=True,
                    )
                continue
            template = str(
                watcher.get("wrapperRecreateCommand")
                or DEFAULT_CLAUDE_WRAPPER_RECREATE_COMMAND
            )
            try:
                wrapper_command = template.format(
                    wrapper=shlex.quote(str(wrapper)),
                    session=shlex.quote(session),
                    command_b64=base64.b64encode(command.encode("utf-8")).decode("ascii"),
                )
            except (KeyError, ValueError) as error:
                log.write(
                    "Claude AUTO-RESUME refused pane=%s: invalid wrapper template: %s"
                    % (pane, error),
                    "ERROR",
                )
                if mode == "shadow":
                    _shadow_resume(
                        state, log, "block", hit, session_id,
                        str(hit.get("home") or ""), target_home or "active-global",
                        guards + ["wrapper-template-invalid"], blocked=True,
                    )
                continue
            guards.append("wrapper-available")

        allowed, attempt_guard = _resume_attempt_allowed(
            pane_state, session_id, fingerprint, now
        )
        if not allowed:
            if attempt_guard == "fingerprint-already-attempted":
                _increment_operational_counter(
                    state, "resume_skipped_attempted"
                )
                log.write(
                    "Claude AUTO-RESUME skipped pane=%s reason=%s"
                    % (pane, attempt_guard)
                )
            else:
                _resume_failed(
                    "claude", hit, session_id, attempt_guard, state, now, log,
                    bool(config.get("_notifyEnabled", True)), control_lock,
                )
            if mode == "shadow":
                _shadow_resume(
                    state, log, "block", hit, session_id,
                    str(hit.get("home") or ""), target_home or "active-global",
                    guards + [attempt_guard], blocked=True,
                )
            continue
        guards.append(attempt_guard)
        prefix = "" if enforce else "DRY-RUN "
        live_inventory_source = inventory_source or (lambda: {})
        if not _fresh_claude_resume_authorized(
            hit, pane_state, state, now, log, live_inventory_source,
            session_id, expected_wall,
        ):
            if mode == "shadow":
                _shadow_resume(
                    state, log, "block", hit, session_id,
                    str(hit.get("home") or ""), target_home or "active-global",
                    guards + ["fresh-current-idle=no-or-children"], blocked=True,
                )
            continue
        guards.extend(["fresh-current-idle", "fresh-no-children"])
        current_inventory = live_inventory_source()
        live = set(_live_claude_processes_with_uuid(session_id, jsonl_path, current_inventory))
        if live - old_pids:
            _resume_failed(
                "claude", hit, session_id, "UUID became live elsewhere before create",
                state, now, log, bool(config.get("_notifyEnabled", True)), control_lock,
            )
            if mode == "shadow":
                _shadow_resume(
                    state, log, "block", hit, session_id,
                    str(hit.get("home") or ""), target_home or "active-global",
                    guards + ["fresh-uuid-live-elsewhere"], blocked=True,
                )
            continue
        guards.append("fresh-uuid-not-live-elsewhere")
        log.write("%sCLAUDE AUTO-RESUME pane=%s uuidSource=%s target=%s" % (
            prefix, pane, source, target_home or "active-global"))
        if mode == "shadow":
            moved.append("%s shadow session=%s remedy=%s" % (
                pane, hit.get("session") or pane, shadow_remedy
            ))
            _shadow_resume(
                state, log, action, hit, session_id,
                str(hit.get("home") or ""), target_home or "active-global",
                guards,
            )
            continue
        if not enforce:
            continue
        cleanup_kind = "session" if bare_claude else "window"
        reservation, reservation_error = _claim_claude_resume(
            state, pane, session_id, fingerprint, cleanup_kind, session,
            session if bare_claude else window, now, original=hit,
        )
        if reservation is None:
            if reservation_error == "fingerprint-already-attempted":
                _increment_operational_counter(
                    state, "resume_skipped_attempted"
                )
            else:
                _resume_failed(
                    "claude", hit, session_id, reservation_error,
                    state, now, log, bool(config.get("_notifyEnabled", True)),
                    control_lock,
                )
            continue
        reservation["readyTimeoutSeconds"] = _resume_ready_timeout(watcher)
        reservation["targetHome"] = target_home or "active-global"
        uniqueness = _resolve_claude_replacement(reservation)
        if uniqueness.state != "absent":
            reservation["status"] = "reservation-failed"
            reservation_error = (
                "replacement owner-marker uniqueness check failed: %s"
                % (uniqueness.detail or uniqueness.state)
            )
            _release_failed_precreate_claim(reservation, state)
            _resume_failed(
                "claude", hit, session_id, reservation_error,
                state, now, log, bool(config.get("_notifyEnabled", True)),
                control_lock,
            )
            continue
        owner_marker = str(reservation["ownerMarker"])
        replacement_session = ""
        if bare_claude:
            replacement_session = str(reservation["name"])
            cleanup_target = ""
            launch_command = str(wrapper_command)
        else:
            replacement_window = str(reservation["name"])
            cleanup_target = ""
            launch_command = command
        cwd = str(hit["cwd"]) if hit.get("cwd") else None
        create = (
            tmux_argv_new_session(replacement_session, window, launch_command, cwd)
            if bare_claude else tmux_argv_new_window(
                str(reservation.get("originalSessionId") or ""),
                replacement_window, launch_command, cwd,
            )
        )
        reservation["replacementStartedAt"] = time.time()
        reservation["createIdentityUncertain"] = True
        _persist_claude_replacement_reservations(state, None)
        original_action_identity = {
            "paneId": pane,
            "panePid": str(hit.get("pid") or ""),
            "agentPid": str(
                hit.get("claudePid") or hit.get("agentPid") or ""
            ),
            "agentStartedAt": hit.get("agentStartedAt"),
            "home": str(hit.get("home") or ""),
            "sessionId": session_id,
        }
        create_result, create_authorization = _run_authorized_claude_action(
            create, pane, expected_wall, "create",
            expected=original_action_identity,
            inventory_source=live_inventory_source,
        )
        if create_result is None:
            _increment_operational_counter(state, "create_aborted_stale")
            reservation.update({
                "status": "create-aborted-stale",
                "completedAt": time.time(),
                "completionNote": create_authorization.reason,
            })
            _release_claude_resume_attempt(reservation, state)
            _persist_claude_replacement_reservations(state, None)
            _resume_failed(
                "claude", hit, session_id,
                "replacement create authorization refused: %s"
                % create_authorization.reason,
                state, now, log, bool(config.get("_notifyEnabled", True)),
                control_lock,
            )
            continue
        code, created, stderr = create_result
        fields = created.strip().split("\t")
        expected_fields = 3 if bare_claude else 2
        if (
            code != 0 or len(fields) != expected_fields
            or any(not field for field in fields)
        ):
            failure_detail = "replacement create rc=%s error=%s" % (
                code, stderr.strip()
            )
            if code != 0 and code != 127:
                _release_failed_precreate_claim(reservation, state)
            else:
                cleanup_detail = _cleanup_named_claude_replacement(
                    reservation, state, log, live_inventory_source,
                )
                _persist_claude_replacement_reservations(state, None)
                if cleanup_detail:
                    failure_detail += "; " + cleanup_detail
            _resume_failed(
                "claude", hit, session_id,
                failure_detail,
                state, now, log, bool(config.get("_notifyEnabled", True)), control_lock,
            )
            continue
        if bare_claude:
            new_session_id, new_window, new_pane = fields
            cleanup_target = new_session_id
        else:
            new_window, new_pane = fields
        reservation.update({
            "objectId": cleanup_target if bare_claude else new_window,
            "windowId": new_window,
            "paneId": new_pane,
            "status": "created",
        })
        reservation.pop("createIdentityUncertain", None)
        _persist_claude_replacement_reservations(state, None)
        option_command = tmux_argv_set_owner(
            cleanup_kind, str(reservation["objectId"]), owner_marker,
        )
        option_result, option_authorization = _run_authorized_claude_action(
            option_command, pane, expected_wall, "create",
            expected=original_action_identity,
            inventory_source=live_inventory_source,
        )
        option_code = option_result[0] if option_result is not None else -1
        option_error = (
            option_result[2] if option_result is not None
            else option_authorization.reason
        )
        if option_code != 0:
            reservation["ownerOptionSetFailed"] = True
            reservation["ownerOptionSetError"] = (
                option_error.strip() or "owner option command failed"
            )
            _persist_claude_replacement_reservations(state, None)
            cleanup_detail = _cleanup_claude_replacement(
                cleanup_kind, str(reservation["objectId"]), reservation,
                state, log, live_inventory_source,
            )
            _persist_claude_replacement_reservations(state, None)
            failure_detail = "replacement owner option failed: %s" % (
                reservation.get("ownerOptionSetError") or option_code
            )
            if cleanup_detail:
                failure_detail += "; " + cleanup_detail
            _resume_failed(
                "claude", hit, session_id, failure_detail,
                state, now, log, bool(config.get("_notifyEnabled", True)),
                control_lock,
            )
            continue
        reservation["ownerOptionConfirmed"] = True
        reservation["ownerOptionConfirmedAt"] = time.time()
        reservation.pop("ownerOptionSetFailed", None)
        reservation.pop("ownerOptionSetError", None)
        _persist_claude_replacement_reservations(state, None)
        if cleanup_kind == "window":
            cleanup_target = new_window
            rename_result, rename_authorization = _run_authorized_claude_action(
                tmux_argv_rename_window(new_window, window),
                pane, expected_wall, "create",
                expected=original_action_identity,
                inventory_source=live_inventory_source,
            )
            if rename_result is None or rename_result[0] != 0:
                rename_detail = (
                    rename_authorization.reason
                    if rename_result is None else rename_result[2].strip()
                )
                log.write(
                    "Claude replacement window rename failed: %s"
                    % (rename_detail or "unknown"),
                    "ERROR",
                )
                _cleanup_claude_replacement(
                    cleanup_kind, cleanup_target, reservation, state, log,
                    live_inventory_source,
                )
                _persist_claude_replacement_reservations(state, None)
                _resume_failed(
                    "claude", hit, session_id,
                    "replacement window rename failed",
                    state, now, log, bool(config.get("_notifyEnabled", True)),
                    control_lock,
                )
                continue
        verified, verify_reason = _verify_claude_replacement(
            new_pane, session_id, target_home,
            live_inventory_source, log,
            timeout_seconds=_resume_ready_timeout(watcher),
            reservation=reservation,
        )
        _persist_claude_replacement_reservations(state, None)
        if not verified:
            _cleanup_claude_replacement(
                cleanup_kind, cleanup_target, reservation, state, log,
                live_inventory_source,
            )
            _persist_claude_replacement_reservations(state, None)
            _resume_failed(
                "claude", hit, session_id, verify_reason,
                state, now, log, bool(config.get("_notifyEnabled", True)), control_lock,
            )
            continue

        durable_claim = _reload_claude_replacement_claim(state, reservation)
        landed_still_current = bool(
            not config.get("_requireLandedPointerRecheck")
            or target_home is None
            or strict_claude_pointer(config) == str(Path(target_home).resolve())
        )
        replacement_still_owned = (
            _resolve_claude_replacement(
                reservation, live_inventory_source,
            ).state == "found"
        )
        if not (
            durable_claim and landed_still_current and replacement_still_owned
        ):
            _cleanup_claude_replacement(
                cleanup_kind, cleanup_target, reservation, state, log,
                live_inventory_source,
            )
            _persist_claude_replacement_reservations(state, None)
            failed = []
            if not durable_claim:
                failed.append("reservation")
            if not landed_still_current:
                failed.append("landed-target")
            if not replacement_still_owned:
                failed.append("replacement-owner")
            _resume_failed(
                "claude", hit, session_id,
                "pre-cutover predicate failed: %s" % ",".join(failed),
                state, now, log, bool(config.get("_notifyEnabled", True)),
                control_lock,
            )
            continue

        original_proof = _reverify_original_claude_pane(
            reservation, hit, session_id, live_inventory_source, log,
            include_identity=True,
        )
        original_status, original_reason = original_proof[:2]
        original_identity = (
            original_proof[2] if len(original_proof) > 2 else {
                "paneId": str(reservation.get("originalPaneId") or pane),
                "windowId": str(reservation.get("originalWindowId") or ""),
                "sessionId": str(reservation.get("originalSessionId") or ""),
            }
        )
        if original_status in ("changed", "unreadable", "wall-gone"):
            cleanup_detail = _cleanup_claude_replacement(
                cleanup_kind, cleanup_target, reservation, state, log,
                live_inventory_source,
            )
            _persist_claude_replacement_reservations(state, None)
            if original_status == "wall-gone":
                _increment_operational_counter(
                    state, "resume_aborted_wall_gone"
                )
            original_failure = {
                "wall-gone": "old pane recovered after replacement verification",
                "unreadable": "old pane unreadable after replacement verification",
                "changed": "old pane changed after replacement verification",
            }[original_status]
            if cleanup_detail:
                original_reason = "%s; %s" % (original_reason, cleanup_detail)
            _resume_failed(
                "claude", hit, session_id,
                "%s: %s" % (original_failure, original_reason),
                state, now, log, bool(config.get("_notifyEnabled", True)),
                control_lock,
            )
            continue

        completion_notes = []
        if original_status == "gone":
            completion_notes.append(original_reason)
        reservation.update({
            "status": "cutover",
            "cutoverAt": time.time(),
            # The pane is the only destructive unit that was identity-proved.
            # Do not broaden this to its old window/session: it may have moved
            # and a container can hold unrelated sibling panes.
            "originalObjectId": str(original_identity.get("paneId") or pane),
            "originalPaneId": str(original_identity.get("paneId") or pane),
            "originalCurrentWindowId": str(original_identity.get("windowId") or ""),
            "originalCurrentSessionId": str(original_identity.get("sessionId") or ""),
            "replacementId": str(reservation.get("objectId") or cleanup_target),
            "uuid": session_id,
            "handoffPending": bool(bare_claude),
        })
        # This write is the handoff boundary. A restart after it owns the
        # replacement on the user's behalf and may never reap that transcript.
        _persist_claude_replacement_reservations(state, None)

        # Re-read after the durable handoff boundary. A movement, PID reuse, a
        # historical wall, or an observation fault cannot become a stale kill.
        if original_status != "gone":
            original_proof = _reverify_original_claude_pane(
                reservation, hit, session_id, live_inventory_source, log,
                include_identity=True,
            )
            original_status, original_reason = original_proof[:2]
            original_identity = (
                original_proof[2] if len(original_proof) > 2 else {
                    "paneId": str(reservation.get("originalPaneId") or pane),
                    "windowId": str(reservation.get("originalWindowId") or ""),
                    "sessionId": str(reservation.get("originalSessionId") or ""),
                }
            )
            if original_status in ("changed", "unreadable", "wall-gone"):
                failure_detail = "old pane changed before cutover: %s" % original_reason
                if original_status == "wall-gone":
                    _increment_operational_counter(
                        state, "resume_aborted_wall_gone"
                    )
                reservation.update({
                    "status": "created",
                    "rollbackPending": True,
                    "completionNote": failure_detail,
                })
                cleanup_detail = _cleanup_claude_replacement(
                    cleanup_kind, cleanup_target, reservation, state, log,
                    live_inventory_source,
                )
                if cleanup_detail:
                    failure_detail += "; " + cleanup_detail
                    reservation["completionNote"] = failure_detail
                _persist_claude_replacement_reservations(state, None)
                _resume_failed(
                    "claude", hit, session_id, failure_detail,
                    state, now, log, bool(config.get("_notifyEnabled", True)),
                    control_lock,
                )
                continue
            if original_status == "gone":
                completion_notes.append(original_reason)

        original_target = str(
            original_identity.get("paneId")
            or reservation.get("originalPaneId") or ""
        )
        kill_result: Tuple[int, str, str] = (0, "", "")
        if original_status != "gone":
            kill_identity = dict(
                original_action_identity, paneId=original_target,
            )
            dispatched_kill, kill_authorization = _run_authorized_claude_action(
                tmux_argv_kill_pane(original_target),
                original_target, expected_wall, "original-kill",
                expected=kill_identity,
                inventory_source=live_inventory_source,
            )
            if dispatched_kill is None:
                _increment_operational_counter(
                    state, "original_kill_aborted_stale"
                )
                if (
                    expected_wall
                    and not kill_authorization.readiness.expected_wall_current
                ):
                    _increment_operational_counter(
                        state, "resume_aborted_wall_gone"
                    )
                failure_detail = (
                    "original kill authorization refused after cutover: %s"
                    % kill_authorization.reason
                )
                reservation.update({
                    "status": "created",
                    "rollbackPending": True,
                    "completionNote": failure_detail,
                })
                cleanup_detail = _cleanup_claude_replacement(
                    cleanup_kind, cleanup_target, reservation, state, log,
                    live_inventory_source,
                )
                if cleanup_detail:
                    failure_detail += "; " + cleanup_detail
                    reservation["completionNote"] = failure_detail
                _persist_claude_replacement_reservations(state, None)
                _resume_failed(
                    "claude", hit, session_id, failure_detail,
                    state, now, log, bool(config.get("_notifyEnabled", True)),
                    control_lock,
                )
                continue
            kill_result = dispatched_kill
            if kill_result[0] != 0:
                log.write(
                    "Claude auto-resume stop verified old pane failed: %s"
                    % kill_result[2].strip(),
                    "ERROR",
                )
            # A command success is not absence proof; a failure can still mean
            # the exact pane disappeared. Always use the global+exact probes.
            post_kill_status, post_kill_reason = _reverify_original_claude_pane(
                reservation, hit, session_id, live_inventory_source, log,
            )
            if post_kill_status == "unreadable":
                failure_detail = (
                    "original removal result unproved after cutover; "
                    "original state unreadable: %s"
                    % (post_kill_reason or post_kill_status)
                )
                reservation["rollbackPending"] = True
                reservation["originalUnreadable"] = (
                    post_kill_reason or post_kill_status
                )
                reservation["completionNote"] = failure_detail
                _persist_claude_replacement_reservations(state, None)
                _resume_failed(
                    "claude", hit, session_id, failure_detail,
                    state, now, log, bool(config.get("_notifyEnabled", True)),
                    control_lock,
                )
                continue
            if post_kill_status != "gone":
                failure_detail = (
                    "original removal command did not prove absence after cutover; "
                    "original remains alive or changed: %s"
                    % (post_kill_reason or post_kill_status)
                )
                if post_kill_status == "wall-gone":
                    _increment_operational_counter(
                        state, "resume_aborted_wall_gone"
                    )
                reservation.update({
                    "status": "created",
                    "rollbackPending": True,
                    "completionNote": failure_detail,
                })
                cleanup_detail = _cleanup_claude_replacement(
                    cleanup_kind, cleanup_target, reservation, state, log,
                    live_inventory_source,
                )
                if cleanup_detail:
                    failure_detail += "; " + cleanup_detail
                    reservation["completionNote"] = failure_detail
                _persist_claude_replacement_reservations(state, None)
                _resume_failed(
                    "claude", hit, session_id, failure_detail,
                    state, now, log, bool(config.get("_notifyEnabled", True)),
                    control_lock,
                )
                continue
            if kill_result[0] != 0:
                completion_notes.append(
                    "original removal command failed but the pinned original is gone"
                )

        if bare_claude:
            replacement_identity = {
                "paneId": new_pane,
                "panePid": str(reservation.get("replacementPanePid") or ""),
                "agentPid": str(reservation.get("replacementAgentPid") or ""),
                "agentStartedAt": reservation.get("replacementAgentStartedAt"),
                "home": str(
                    reservation.get("replacementHome")
                    or reservation.get("targetHome") or reservation.get("home") or ""
                ),
                "sessionId": session_id,
            }
            rename_result, rename_authorization = _run_authorized_claude_action(
                tmux_argv_rename_session(cleanup_target, session),
                new_pane, None, "rename", expected=replacement_identity,
                inventory_source=live_inventory_source,
            )
            if rename_result is None or rename_result[0] != 0:
                rename_detail = (
                    rename_authorization.reason
                    if rename_result is None else rename_result[2].strip()
                )
                reservation.update({
                    "reclaimFailedAt": time.time(),
                    "completionNote": (
                        "verified replacement could not reclaim session name: %s"
                        % (rename_detail or "unknown")
                    ),
                })
                _persist_claude_replacement_reservations(state, None)
                _resume_failed(
                    "claude", hit, session_id,
                    "replacement session name reclaim failed after cutover",
                    state, now, log, bool(config.get("_notifyEnabled", True)),
                    control_lock,
                )
                log.write(
                    "Claude AUTO-RESUME cutover will retry replacement session=%s "
                    "name reclaim" % replacement_session,
                    "ERROR",
                )
                continue
            _increment_operational_counter(state, "panes_recreated_wrapper")

        replacement_state = panes.setdefault(new_pane, {})
        replacement_state.update({
            "lastResumeAt": now,
            "target": target_home or "active-global",
            "sessionId": session_id,
        })
        if not _claude_prompt_and_message(
            new_pane, log, reservation=reservation, state=state,
            inventory_source=live_inventory_source,
        ):
            completion_notes.append("handoff message failed after cutover")
            _release_claude_resume_attempt(reservation, state)
            log.write(
                "Claude AUTO-RESUME cutover completed without handoff message "
                "pane=%s; transcript remains alive" % new_pane,
                "ERROR",
            )
        # `_claim_claude_resume` rebinds this pane's record, so the loop's
        # `pane_state` alias is stale from the claim onwards.
        claimed_pane_state = state.setdefault("claudePanes", {}).setdefault(
            pane, {}
        )
        claimed_pane_state.update({
            "lastResumeAt": now,
            "fingerprint": hit.get("fingerprint", ""),
            "target": target_home or "active-global",
            "sessionId": session_id,
        })
        reservation["status"] = (
            "completed-with-note" if completion_notes else "completed"
        )
        reservation["completedAt"] = time.time()
        reservation.pop("handoffPending", None)
        if completion_notes:
            reservation["completionNote"] = "; ".join(completion_notes)
        _persist_claude_replacement_reservations(state, None)
        state["claudeAutoResumes"] = int(state.get("claudeAutoResumes", 0)) + 1
        _increment_operational_counter(state, "panes_resumed")
        moved.append("%s->%s@%s" % (
            pane, new_pane, target_home or "active-global"
        ))
        resolve_incident(
            state, "claude", pane, "resume-failed", now, log,
            bool(config.get("_notifyEnabled", True)), control_lock=control_lock,
            detail="resume succeeded",
        )
        log.write("Claude AUTO-RESUME completed pane=%s replacement=%s source=%s" % (pane, new_pane, source))
    if config.get("_persistResumeOutcome"):
        _persist_claude_resume_outcome(
            state, counter_before, incidents_before, auto_resumes_before
        )
    return moved


def apply_result_state(state: Dict[str, Any], provider: str, next_state: PolicyState) -> None:
    provider_state = dataclasses.asdict(next_state)
    if provider == "codex":
        prior_exhausted = (
            ((state.get("providers") or {}).get("codex") or {})
            .get("exhausted", {})
        )
        _merge_codex_generations(state)
        exhausted = provider_state.get("exhausted") or {}
        if isinstance(exhausted, dict):
            for home, latch in exhausted.items():
                generation = latch.get("generation") if isinstance(latch, dict) else None
                prior_latch = (
                    prior_exhausted.get(home)
                    if isinstance(prior_exhausted, dict) else None
                )
                new_latch_event = (
                    not isinstance(prior_latch, dict)
                    or not isinstance(generation, int)
                    or isinstance(generation, bool)
                    or generation < 0
                    or generation > codex_latch_generation(prior_latch)
                )
                if isinstance(latch, dict):
                    generation = (
                        _advance_codex_generation(state, home)
                        if new_latch_event
                        else max(
                            _codex_generation_high_water(state, home),
                            codex_latch_generation(latch),
                        )
                    )
                    latch["generation"] = generation
                    ledger = _probe_ledger(state, "codex")
                    entry = ledger.get(home) if isinstance(home, str) else None
                    if new_latch_event and isinstance(entry, dict):
                        preserved_exhausted_observation = (
                            _codex_latch_observation_is_exhausted(entry)
                        )
                        if not preserved_exhausted_observation:
                            for field in _LATCH_INVALIDATION_FIELDS:
                                entry.pop(field, None)
                        # This value belongs to the already-admitted request.
                        # A concurrent latch may invalidate its cached evidence,
                        # but must never relabel the request as post-latch.
                        if "direct_admission_generation" not in entry:
                            entry["direct_admission_generation"] = (
                                max(0, generation - 1)
                                if preserved_exhausted_observation
                                and isinstance(prior_latch, dict)
                                and "generation" not in prior_latch
                                else generation
                            )
    state["providers"][provider] = provider_state


def update_claude_wall_gauge(
    state: Dict[str, Any], next_state: PolicyState, now: float,
) -> None:
    """Publish the number of distinct Claude homes still in a wall window."""

    state.setdefault("operationalCounters", {})[
        "claude_walled_accounts_now"
    ] = sum(
        1
        for latch in next_state.walled.values()
        if isinstance(latch, dict)
        and (
            not isinstance(latch.get("resetAt"), (int, float))
            or now < float(latch["resetAt"])
        )
    )


def prune_tombstoned_claude_hits(
    state: Dict[str, Any], pane_hits: Sequence[Dict[str, Any]],
    now: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """Drop every pane hit whose identity the merged state already consumed.

    Pane hits are collected before the tick takes the control lock, so a
    clearance landing during collection is newer than the evidence in hand.
    This is the single owner of that judgment: the tick prunes its list once
    under the lock and every consumer -- the policy overlay, the incident
    input, `resume_claude_panes`, and the notification's wall ownership --
    reads the pruned list, so no surface can act on a cleared wall.
    """

    moment = time.time() if now is None else float(now)
    return [
        hit for hit in pane_hits
        if not _claude_wall_hit_is_tombstoned_hit(state, hit, moment)
    ]


def rebuild_claude_wall_overlay(
    snapshot: ProviderSnapshot, state: Dict[str, Any],
    pre_wall_snapshot: Optional[ProviderSnapshot] = None,
) -> ProviderSnapshot:
    """Restate the wall overlay from the merged latches alone.

    The pre-lock overlay bakes each pane hit into the snapshot, and the locked
    re-apply only ADDS walls. Without this pass an account whose latch the
    merger just dropped keeps `limit_observed` from the older evidence, so
    policy still rotates off a wall the operator has cleared.

    That overlay also CLEARS `probe_error`, because a wall owns the diagnosis
    while it stands. Undoing the wall must therefore undo that too: the
    collector's own reading is carried over from `pre_wall_snapshot`, the
    snapshot as it was before any wall was applied, so an account whose wall
    was cleared reports the real reason it could not be read instead of a
    silent `None` inherited from a wall that no longer exists. Only an error
    the wall overlay itself erased is restored -- anything a later overlay
    (auth hits, keepalive refresh failures) wrote is newer evidence and stands.
    """

    live_walls = (
        state.setdefault("providers", {}).setdefault("claude", {})
        .setdefault("walled", {})
    )
    walled_accounts = {
        str(latch.get("accountId") or "")
        for latch in live_walls.values()
        if isinstance(latch, dict) and latch.get("accountId")
    }
    pre_wall_errors = {
        account.account_id: account.probe_error
        for account in (
            pre_wall_snapshot.accounts if pre_wall_snapshot is not None else ()
        )
    }
    accounts = tuple(
        account if account.account_id in walled_accounts
        else dataclasses.replace(
            account,
            limit_observed=False,
            limit_resets_at=None,
            limit_observed_at=None,
            limit_kind=None,
            limit_last_resort_confirmed=False,
            probe_error=(
                account.probe_error if account.probe_error is not None
                else pre_wall_errors.get(account.account_id)
            ),
        )
        for account in snapshot.accounts
    )
    return dataclasses.replace(
        snapshot, accounts=accounts,
        hard_limit_observed=snapshot.active_account_id in walled_accounts,
    )


def claude_wall_incident_hits(
    state: Dict[str, Any], pane_hits: Sequence[Dict[str, Any]],
    now: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """Combine current pane evidence with every durable physical wall latch.

    The prune is idempotent, so a caller handing over the tick's already
    pruned list and a caller handing over raw hits get the same answer -- but
    only while both prune against the same clock. The tick threads its own
    `now`, so a hit and its tombstone are compared on the instant the tick is
    reasoning about rather than on whatever the wall clock says by the time
    incident evaluation runs.
    """

    hits = prune_tombstoned_claude_hits(state, pane_hits, now)
    incident_homes = {
        str(hit.get("home") or "") for hit in hits if hit.get("home")
    }
    waiting_homes = {
        str(home) for home in (state.get("claudeDialogWaitingHomes") or {})
        if str(home)
    }
    pane_store = state.get("claudePanes") or {}
    for home, latch in (
        state.setdefault("providers", {}).setdefault("claude", {})
        .setdefault("walled", {}).items()
    ):
        if (
            not isinstance(latch, dict)
            or str(home) in incident_homes
            or str(home) in waiting_homes
        ):
            continue
        pane = str(latch.get("pane") or "")
        session = str(latch.get("session") or "")
        pane_state = pane_store.get(pane) if isinstance(pane_store, dict) else None
        if not session and isinstance(pane_state, dict):
            remedy = str(pane_state.get("shadowManualRemedy") or "")
            try:
                remedy_parts = shlex.split(remedy)
            except ValueError:
                remedy_parts = []
            if (
                len(remedy_parts) == 2
                and Path(remedy_parts[0]).name == "forge-resume"
            ):
                session = remedy_parts[1]
        hits.append({
            "home": str(home),
            "accountId": str(latch.get("accountId") or ""),
            "accountDigest": str(latch.get("accountDigest") or ""),
            "fingerprint": str(latch.get("fingerprint") or ""),
            "resetsAt": number(latch.get("resetAt")),
            "scannedAt": number(latch.get("observedAt")),
            "wallKind": str(latch.get("wallKind") or "usage"),
            "wallStatus": str(latch.get("wallStatus") or ""),
            "source": str(latch.get("source") or "persisted"),
            "session": session,
            "sessions": list(latch.get("sessions") or []),
            "pane": pane,
        })
    return hits


def evaluate_fable_reserve_incident(
    state: Dict[str, Any],
    result: PolicyResult,
    config: PolicyConfig,
    now: float,
    log: Log,
    notifications_enabled: bool,
    hostname: Optional[str] = None,
    control_lock: Optional["ControlLock"] = None,
) -> None:
    """Maintain one fleet incident while usable Fable reserve is below floor."""

    floor = float(config.fable_reserve_floor_pct)
    headroom, admissible = fable_reserve(result)
    no_handoff_target = any(
        isinstance(decision, NoneDecision)
        and "no Fable-headroom target" in decision.reason
        for decision in result.decisions
    )
    if no_handoff_target:
        open_incident(
            state,
            "claude",
            "fleet",
            "fable-reserve",
            "availability",
            "threshold-pressure lane has no Fable-headroom handoff target; "
            "keeping the current lane",
            "subswitchctl status --json; free a Claude account or wait for the "
            "soonest scoped:Fable reset",
            None,
            now,
            log,
            notifications_enabled,
            hostname,
            control_lock=control_lock,
        )
        return
    if not admissible:
        return
    if floor <= 0.0 or headroom >= floor:
        resolve_incident(
            state,
            "claude",
            "fleet",
            "fable-reserve",
            now,
            log,
            notifications_enabled,
            hostname,
            control_lock=control_lock,
            detail="fleet Fable headroom %.0f%% is at or above the floor %.0f%%"
            % (headroom, floor),
        )
        return
    open_incident(
        state,
        "claude",
        "fleet",
        "fable-reserve",
        "availability",
        "fleet Fable headroom %.0f%% across %d admissible account(s) (%s) is "
        "below the reserve floor %.0f%%"
        % (headroom, len(admissible), ", ".join(admissible), floor),
        "subswitchctl status --json; free a Claude account or wait for the "
        "soonest scoped:Fable reset",
        None,
        now,
        log,
        notifications_enabled,
        hostname,
        control_lock=control_lock,
    )


def _reset_alert_budget() -> None:
    _ALERT_BUDGET["remaining"] = MAX_ALERTS_PER_TICK


def tick(
    config: Dict[str, Any],
    state: Dict[str, Any],
    force_dry_run: bool,
    log: Log,
    force_probes: bool = False,
    clock: Optional[Clock] = None,
    inventory_source: Callable[[], Dict[str, Dict[str, Any]]] = _system_claude_inventory_source,
    notifications_enabled: Optional[bool] = None,
    bootstrap_probes: Optional[bool] = None,
) -> Dict[str, Any]:
    global _DAEMON_PROCESS_TICKED
    resume_subject = _resume_subject(config)
    _CODEX_AUTH_EPISODE.clear()
    if not resume_subject:
        state["identityCollisions"] = {}
        state["wallClearedSubjects"] = []
    scheduler_clock = clock or SYSTEM_CLOCK
    runtime = state.setdefault("daemonRuntime", {})
    # Direct tick callers retain the in-memory one-shot contract. The daemon
    # loop passes the capability returned by the locked, durable reload above,
    # so a tick that fails during collection cannot re-bootstrap next loop.
    pending_bootstrap = False if resume_subject else (
        bool(runtime.get("probeBootstrapPending", False))
        if bootstrap_probes is None else bool(bootstrap_probes)
    )
    if not resume_subject and runtime.get("probeBootstrapPending", False):
        runtime["probeBootstrapPending"] = False
    bootstrap_providers = False if resume_subject else (
        pending_bootstrap or not _DAEMON_PROCESS_TICKED
    )
    _DAEMON_PROCESS_TICKED = True
    now = scheduler_clock.now_wall()
    _reset_alert_budget()
    # Do this before collection and every policy decision.  cSwap's roster is
    # display/cache data; credential files and store records are ownership.
    reconcile_claude_lane_registry(
        config.get("claude") or {}, state, now, log,
        runtime_config=config, clock=scheduler_clock,
        online=bool((config.get("claude") or {}).get("enabled", True)
                    and (config.get("claude") or {}).get("directFallback", True)),
    )
    enforce = bool(config.get("enforce", False)) and not force_dry_run
    delivery_enabled = (
        bool(config.get("notify", True))
        if notifications_enabled is None else bool(notifications_enabled)
    )
    root_watcher = config.get("watcher") if isinstance(config.get("watcher"), dict) else {}
    resume_mode = str(root_watcher.get("resumeMode") or "shadow").lower()
    if resume_mode not in ("shadow", "enforce"):
        resume_mode = "shadow"
    _prepare_resume_mode_tick(state, resume_mode, log)
    for provider_name in ("claude", "codex"):
        provider_config = config.get(provider_name)
        if isinstance(provider_config, dict):
            provider_config["_resumeMode"] = resume_mode
            provider_config["_notifyEnabled"] = bool(config.get("notify", True))
            if resume_subject:
                provider_config["_resumeSubject"] = resume_subject
            if provider_name == "claude":
                provider_config["_requireLandedPointerRecheck"] = True
                provider_config["_persistResumeOutcome"] = True
                provider_watcher = provider_config.setdefault("watcher", {})
                if isinstance(provider_watcher, dict):
                    provider_watcher["resumeReadyTimeoutSeconds"] = \
                        _resume_ready_timeout(root_watcher)
                    provider_watcher["resumeOwnedElsewhereMinutes"] = _cfg_num(
                        root_watcher, "resumeOwnedElsewhereMinutes",
                        RESUME_OWNED_ELSEWHERE_MINUTES,
                    )
                    provider_watcher["claudeWallSignatures"] = list(
                        _configured_signatures(
                            config,
                            "claudeWallSignatures",
                            DEFAULT_CLAUDE_WALL_SIGNATURES,
                        )
                    )
    snapshots: Dict[str, ProviderSnapshot] = {}
    pane_hits: List[Dict[str, str]] = []
    claude_pane_hits: List[Dict[str, Any]] = []
    # The Claude snapshot as the collector left it, before the pre-lock wall
    # overlay erased any `probe_error` a wall took ownership of.
    claude_pre_wall_snapshot: Optional[ProviderSnapshot] = None
    # The scanners populate these complete inventories independently of which
    # panes have a status signature.  Auth-dead recovery must move every pane
    # on the failed home, and tests inject this seam rather than touching /proc.
    claude_pane_inventory: List[Dict[str, Any]] = []
    codex_pane_inventory: List[Dict[str, Any]] = []
    claude_process_inventory: Dict[str, Dict[str, Any]] = {}
    metrics: Dict[str, Any] = {
        "raw_claude_processes": 0,
        "unregistered_claude_panes": 0,
        "raw_sessions": [],
        "raw_panes": [],
        "hygiene_scan_ms": 0,
    }
    lane_feature_enabled = False
    alert_settings = config.get("alerts") if isinstance(config.get("alerts"), dict) else {}
    if config.get("claude", {}).get("enabled", True):
        lane_feature_enabled = bool(
            _claude_lane_homes(config.get("claude") or {})
        )
        if lane_feature_enabled:
            claude_process_inventory = inventory_source() or {}
            claude_scan_inventory = lambda: claude_process_inventory
        else:
            # Preserve the pre-lanes/linux-port call graph byte-for-byte when
            # `lanes` is empty: the scanner owns whether inventory is needed.
            claude_scan_inventory = inventory_source
        # This watcher has its own state and lifecycle; a Codex scan or pointer
        # rotation cannot suppress a Claude session handoff.
        # A dry run is the explicit production seeding path: it records current
        # banners without killing or moving any of the existing panes.
        claude_pane_hits = scan_claude_panes(
            state, now, log,
            inventory_source=claude_scan_inventory,
            config=config.get("claude") or {},
            pane_inventory=claude_pane_inventory,
        )
        claude_config = dict(config.get("claude") or {})
        claude_config["_notifyEnabled"] = bool(config.get("notify", True))
        if resume_subject:
            claude_homes = resolve_claude_homes(claude_config)
            active_home = strict_claude_pointer(claude_config)
            active_slot = (
                str(claude_homes.index(active_home) + 1)
                if active_home in claude_homes else ""
            )
            collection_mode, probe_slots = "scoped-cache", tuple()
            snapshots["claude"] = _persisted_provider_snapshot(
                state, "claude", active_slot,
            )
        else:
            collection_mode, probe_slots = claude_collection_mode(
                config, state, now, force_probes, scheduler_clock,
                bootstrap_stale_cache=bootstrap_providers,
            )
            snapshots["claude"] = collect_claude(
                claude_config,
                now,
                log,
                state,
                telemetry=(collection_mode == "telemetry"),
                runtime_config=config,
                force_probes=force_probes,
                probe_slots=probe_slots,
                clock=scheduler_clock,
                lane_inventory_source=inventory_source,
            )
            # A cache-empty restart first needs the local, provider-I/O-free
            # roster to discover Claude slots. Bootstrap them in the same
            # policy tick once the roster exists; every direct call still
            # crosses I15/I16.
            if (
                bootstrap_providers
                and collection_mode == "telemetry"
                and claude_config.get("directFallback", True)
            ):
                bootstrap_mode, bootstrap_slots = claude_collection_mode(
                    config, state, now, force_probes, scheduler_clock,
                    bootstrap_stale_cache=True,
                )
                if bootstrap_mode == "direct":
                    collection_mode, probe_slots = bootstrap_mode, bootstrap_slots
                    snapshots["claude"] = collect_claude(
                        claude_config,
                        now,
                        log,
                        state,
                        telemetry=False,
                        runtime_config=config,
                        force_probes=force_probes,
                        probe_slots=probe_slots,
                        clock=scheduler_clock,
                        lane_inventory_source=inventory_source,
                    )
        if not resume_subject:
            snapshots["claude"] = apply_claude_keepalive_refresh_failures(
                snapshots["claude"], claude_config, state,
            )
        # The collector's own diagnosis, before any wall overlay clears it. A
        # wall that the locked merge drops must give this reading back.
        claude_pre_wall_snapshot = snapshots["claude"]
        snapshots["claude"] = apply_claude_wall_hits(
            snapshots["claude"], claude_pane_hits, claude_config, state, now,
            clear_expired=False,
        )
        snapshots["claude"] = apply_claude_auth_hits(
            snapshots["claude"], claude_pane_inventory, claude_config, state
        )
        if not resume_subject:
            claude_mode_exclusions = switch_target_mode_exclusions(
                "claude", claude_config, state, snapshots["claude"], log
            )
            snapshots["claude"] = _apply_target_exclusions(
                snapshots["claude"], claude_mode_exclusions
            )
        log.write(
            "Claude collection mode=%s slots=%s"
            % (collection_mode, ",".join(probe_slots) or "none")
        )
    if config.get("codex", {}).get("enabled", True):
        pane_hits = scan_codex_panes(
            state, now, log, inventory_source=inventory_source,
            config=config.get("codex") or {},
            pane_inventory=codex_pane_inventory,
        )
        codex_homes = resolve_codex_homes(config["codex"])
        codex_active = codex_active_home(codex_homes) if codex_homes else ""
        codex_config = dict(config.get("codex") or {})
        codex_config["_notifyEnabled"] = bool(config.get("notify", True))
        if resume_subject:
            codex = _persisted_codex_snapshot(state, codex_active)
        else:
            duplicate_homes = guard_codex_identities(
                config["codex"], state, now, log,
                bool(config.get("notify", True)),
            )
            duplicate_homes.update(switch_target_mode_exclusions(
                "codex", config["codex"], state,
                ProviderSnapshot("codex", codex_active, tuple()), log,
            ))
            codex = collect_codex(
                codex_config,
                state,
                now,
                log,
                duplicate_homes,
                runtime_config=config,
                force_probes=force_probes,
                phase_ready=(force_probes or _probe_phase_ready(config, now)),
                bootstrap_empty_cache=bootstrap_providers,
                clock=scheduler_clock,
            )
            # A 401 can be an expired access token, not a dead login. Give a
            # home with a local refresh token one bounded, per-episode repair
            # before policy or incident code is allowed to latch auth-dead.
            codex = refresh_codex_401_accounts(codex, state, now, log)
            # Keep verdicts only for accounts that still exist this tick.
            prune_plan_verdicts(state, [
                key for key in list((state.get("planVerdicts") or {}))
                if any(
                    key.startswith("claude|%s|" % account.account_id)
                    for account in (
                        snapshots["claude"].accounts
                        if "claude" in snapshots else ()
                    )
                ) or any(
                    key == "codex|%s" % account.account_id
                    for account in codex.accounts
                )
            ])
        # A usage-limit message only forces the ACTIVE account to switch when the
        # walled pane runs under the active home. A hit on another home is that
        # account's session (still resumed below) and must not force-switch a
        # healthy current account. Hits with no attributable home fall back to
        # the historical behavior (treated as authoritative).
        active_home = codex.active_account_id
        # Only a walled pane KNOWN to be on the active home forces the active
        # account to switch. An unattributable hit (no resolvable home) is NOT
        # evidence the active account is the one walled — treating it as such
        # would force a healthy active off for another account's stale message.
        if pane_hits and any(hit.get("home") == active_home for hit in pane_hits):
            codex = dataclasses.replace(codex, hard_limit_observed=True)
        snapshots["codex"] = codex

    if resume_subject:
        matching_panes = {
            str(hit.get("pane") or "")
            for hit in (
                claude_pane_inventory + codex_pane_inventory
                + claude_pane_hits + pane_hits
            )
            if _resume_subject_matches(hit, resume_subject)
            and str(hit.get("pane") or "")
        }
        config["_resumeSubjectMatchCount"] = len(matching_panes)
        config["_resumeSubjectValid"] = len(matching_panes) == 1

    # Probes and desktop/process inspection stay outside the coordination lock.
    # From this point through the final state write, daemon evaluation and
    # pointer movement serialize with consumer-confirmed rotations.
    summary = _tick_under_control_lock(
        config, state, now, enforce, snapshots, pane_hits, claude_pane_hits,
        claude_pane_inventory, codex_pane_inventory,
        metrics, alert_settings, scheduler_clock, force_probes, log,
        inventory_source, delivery_enabled, claude_pre_wall_snapshot,
    )
    # The reset-refresh child can call `subswitchctl wall-hit`, so it runs
    # only after the locked phase has released `control.lock`.
    if not resume_subject:
        lane_recovery_pending = (
            lane_feature_enabled
            and (CONFIG_ROOT / "claude-lane-journal.json").exists()
        )
        lane_recovery_blocks_refresh = (
            lane_recovery_pending
            and lane_mode(config.get("claude") or {}) != "shadow"
        )
        if lane_recovery_blocks_refresh:
            log.write(
                "Claude keepalives refused: lane recovery pending", "WARN"
            )
        else:
            execute_pending_claude_keepalive_refreshes(state, log)
        if lane_recovery_pending:
            if not lane_recovery_blocks_refresh:
                log.write(
                    "Claude stored-account keepalive refused: lane recovery pending",
                    "WARN",
                )
        else:
            execute_inactive_claude_store_keepalives(config, state, log, now)
    return summary


def _tick_under_control_lock(
    config: Dict[str, Any], state: Dict[str, Any], now: float, enforce: bool,
    snapshots: Dict[str, ProviderSnapshot], pane_hits: List[Dict[str, str]],
    claude_pane_hits: List[Dict[str, Any]],
    claude_pane_inventory: List[Dict[str, Any]],
    codex_pane_inventory: List[Dict[str, Any]],
    metrics: Dict[str, Any],
    alert_settings: Dict[str, Any], scheduler_clock: Clock,
    force_probes: bool, log: Log,
    inventory_source: Callable[[], Dict[str, Dict[str, Any]]],
    notifications_enabled: bool,
    claude_pre_wall_snapshot: Optional[ProviderSnapshot] = None,
) -> Dict[str, Any]:
    """Own the capability for every exit from post-collection tick work."""

    post_lock_nudges: List[Dict[str, Any]] = []
    post_lock_resumes: List[Dict[str, Any]] = []
    control_handle = acquire_control_lock()
    try:
        summary = _tick_post_acquisition(
            config, state, now, enforce, snapshots, pane_hits,
            claude_pane_hits, claude_pane_inventory, codex_pane_inventory,
            metrics, alert_settings, scheduler_clock,
            force_probes, log, inventory_source, notifications_enabled,
            control_handle, claude_pre_wall_snapshot, post_lock_nudges,
            post_lock_resumes,
        )
    finally:
        control_handle.release()
    for intent in post_lock_resumes:
        if intent.get("provider") == "codex":
            moved = resume_panes(
                intent["hits"], intent["target"], intent["config"], state,
                intent["now"], intent["enforce"],
                intent["pointerWasSwitched"], log,
                inventory_source=inventory_source,
            )
        else:
            moved = resume_claude_panes(
                intent["hits"], intent["result"], intent["config"], state,
                intent["now"], intent["enforce"], log,
                landed_account=intent["landedAccount"],
                inventory_source=inventory_source,
                selection_snapshot=intent.get("selectionSnapshot"),
            )
        summary.setdefault("resumeMoved", []).extend(moved)
    nudged = execute_reserved_claude_nudges(
        post_lock_nudges, state, now, log,
        inventory_source=inventory_source,
    )
    summary["nudgeActed"] = nudged
    return summary


def _tick_post_acquisition(
    config: Dict[str, Any], state: Dict[str, Any], now: float, enforce: bool,
    snapshots: Dict[str, ProviderSnapshot], pane_hits: List[Dict[str, str]],
    claude_pane_hits: List[Dict[str, Any]],
    claude_pane_inventory: List[Dict[str, Any]],
    codex_pane_inventory: List[Dict[str, Any]], metrics: Dict[str, Any],
    alert_settings: Dict[str, Any], scheduler_clock: Clock,
    force_probes: bool, log: Log,
    inventory_source: Callable[[], Dict[str, Dict[str, Any]]],
    notifications_enabled: bool,
    control_handle: ControlLock,
    claude_pre_wall_snapshot: Optional[ProviderSnapshot] = None,
    post_lock_nudges: Optional[List[Dict[str, Any]]] = None,
    post_lock_resumes: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Run only while ``control_handle`` remains registered and live."""

    resume_dispositions: List[str] = []
    scoped_subject = _resume_subject(config)
    scoped_subject_valid = bool(config.get("_resumeSubjectValid", True))

    # Control clients and lane operations may complete while collection runs
    # unlocked. Merge control-owned fields before pruning or policy, then fold
    # lane state under this exact acquisition before lane persistence can use it.
    persisted = merge_state(load_json(STATE_PATH, {}))
    merge_control_owned_state(state, persisted)
    _merge_late_control_state(state, control_handle, persisted)
    if not _claude_lane_homes(config.get("claude") or {}):
        _purge_claude_lane_state(state)
        _purge_claude_lane_state(persisted)
    _prune_unknown_codex_home_state(config, state, log)
    _prune_claude_replacement_reservations(state, now)
    if "claude" in snapshots:
        # A keepalive control write may have landed while provider collection
        # ran unlocked. Reconcile and overlay that durable wall now, while the
        # control lock is held, before policy or unusable-incident evaluation.
        snapshots["claude"] = apply_claude_wall_hits(
            snapshots["claude"], [], config.get("claude") or {}, state, now,
            log, include_persisted=True,
        )
        # One owner for cleared evidence. Prune the pre-lock pane hits against
        # the merged tombstones once, then restate the wall overlay from the
        # surviving latches, so a clearance that landed during collection
        # reaches the policy decision, the resume path, the incident input and
        # the notification's wall ownership as the single truth it is.
        claude_pane_hits = prune_tombstoned_claude_hits(
            state, claude_pane_hits, now,
        )
        snapshots["claude"] = rebuild_claude_wall_overlay(
            snapshots["claude"], state, claude_pre_wall_snapshot,
        )
    if "codex" in snapshots:
        locked_homes = resolve_codex_homes(config["codex"])
        locked_active = (
            codex_active_home(locked_homes)
            if locked_homes else snapshots["codex"].active_account_id
        )
        snapshots["codex"] = dataclasses.replace(
            snapshots["codex"],
            active_account_id=locked_active,
            hard_limit_observed=any(
                hit.get("home") == locked_active for hit in pane_hits
            ),
        )
    if (
        _claude_lane_homes(config.get("claude") or {})
        and lane_mode(config.get("claude") or {}) == "enforce"
    ):
        # Historical context removed
        # was unlocked. Reconcile again under the decision lock before policy.
        reconcile_claude_lane_registry(
            config.get("claude") or {}, state, now, log,
            runtime_config=config, clock=scheduler_clock, control_lock=control_handle,
            online=False,
        )
        _validate_drained_claude_lane_homes(
            config.get("claude") or {}, state, now, log, inventory_source,
            control_lock=control_handle,
        )
    if (
        "claude" in snapshots
        and _claude_lane_homes(config.get("claude") or {})
        and lane_mode(config.get("claude") or {}) == "enforce"
    ):
        # Collection can clear a stored slot's old latch before this point,
        # but the late control merge directly above can restore its disk copy.
        _clear_stored_claude_auth_dead_latches(config["claude"], state)
        snapshots["claude"] = _pin_claude_pointer_to_lane_a(
            config["claude"], state, snapshots["claude"]
        )

    # A removed destination is not an unlanded failure. Clear it before policy
    # can carry the stale target into another retry decision.
    if not scoped_subject:
        drop_ineligible_pending_switches(
            config, state, snapshots, now, log, control_lock=control_handle
        )

    tick_decisions: List[Dict[str, Any]] = []
    codex_switched = False
    codex_wall_landed = False
    codex_switch_target: Optional[str] = None
    claude_landed_account: Optional[str] = None
    auth_dead_moves: Dict[str, Dict[str, List[str]]] = {
        "claude": {}, "codex": {},
    }
    results: Dict[str, PolicyResult] = {}
    for provider, snapshot in snapshots.items():
        if provider == "claude":
            # Collection is a cache-only roster read-back. It is a valid landed
            # target until this tick attempts a different switch.
            claude_landed_account = str(snapshot.active_account_id or "") or None
        current_state = policy_state(state["providers"].get(provider, {}))
        # A direct observation stays policy-current for exactly the same span
        # that keeps its physical provider slot off the direct due list.
        provider_config = policy_config(config[provider], config, provider)

        if provider == "claude":
            snapshot = _exclude_duplicate_claude_accounts(snapshot, config["claude"], state)
            snapshots[provider] = snapshot
        result = evaluate(snapshot, current_state, provider_config, now)
        results[provider] = result
        if scoped_subject:
            # A control resume borrows the daemon's executor and guard chain,
            # not its global account-rotation or notification authority.
            apply_result_state(state, provider, current_state)
            continue
        next_state = result.next_state
        switch_failed = False
        for decision in result.decisions:
            entry = decision_json(decision, now, not enforce)
            tick_decisions.append(entry)
            prefix = "DRY-RUN " if not enforce else ""
            if isinstance(decision, SwitchDecision):
                if enforce and provider == "codex":
                    # Persist quota latches before moving the process-boundary
                    # pointer. A crash between these writes then fails closed:
                    # codex-home rejects the old exhausted account.
                    apply_result_state(state, provider, next_state)
                    state["updatedAt"] = now
                    atomic_write(
                        STATE_PATH, json.dumps(state, indent=2, sort_keys=True) + "\n"
                    )
                switched = (
                    execute_codex_switch(
                        decision,
                        snapshot,
                        result,
                        provider_config,
                        now,
                        enforce,
                        log,
                    )
                    if provider == "codex"
                    else (
                        execute_claude_lane_switch(
                            decision, snapshot, enforce, log, state, now,
                            config, force_probes, scheduler_clock, control_handle,
                        )
                        if _claude_lane_homes(config.get("claude") or {})
                        else execute_switch(
                            decision,
                            enforce,
                            log,
                            state,
                            now,
                            config,
                            force_probes,
                            control_handle,
                            scheduler_clock,
                        )
                    )
                )
                lane_handoff = (
                    provider == "claude"
                    and bool(_claude_lane_homes(config.get("claude") or {}))
                    and lane_mode(config.get("claude") or {}) == "enforce"
                )
                if enforce and not lane_handoff:
                    # Recorded on the ATTEMPT, not on success. `execute_switch`
                    # reports the executor's exit code, and both of its outcomes
                    # can leave the fleet where it was: exit 0 without moving, or
                    # an honest refusal. Landing is the only thing that matters,
                    # so both are judged the same way next tick.
                    target = str(decision_attr(decision, "to_account_id"))
                    record_pending_switch(
                        state, provider, target, now, str(decision.reason), log,
                        bool(config.get("notify", True)), control_handle,
                    )
                    _persist_pending_switch(
                        state, provider, now, control_lock=control_handle
                    )
                codex_switched = codex_switched or (provider == "codex" and switched)
                if provider == "codex":
                    codex_switch_target = decision.to_account_id
                switch_failed = switch_failed or not switched
                if switched:
                    target = (
                        str(snapshot.active_account_id)
                        if lane_handoff else str(decision_attr(decision, "to_account_id"))
                    )
                    # Unknown-observation streaks are evidence state. A policy
                    # decision is not a pointer movement; clear them only once
                    # the executor has proved that the different target landed.
                    landed_ticks = dict(next_state.unknown_active_ticks)
                    landed_ticks[provider] = 0
                    for key in tuple(landed_ticks):
                        if key.startswith(provider + "|"):
                            landed_ticks[key] = 0
                    landed_baselines = dict(next_state.unknown_active_baselines)
                    landed_baselines[provider] = 0
                    landed_owners = dict(next_state.unknown_active_accounts)
                    landed_owners[provider] = target
                    next_state = dataclasses.replace(
                        next_state,
                        unknown_active_ticks=landed_ticks,
                        unknown_active_baselines=landed_baselines,
                        unknown_active_accounts=landed_owners,
                    )
                    state.setdefault("pendingSwitch", {}).pop(provider, None)
                    record_operational_event(
                        state, "switch", now, provider,
                        "%s->%s %s" % (
                            decision_attr(decision, "from_account_id"),
                            target,
                            decision.reason,
                        ),
                    )
                    if provider == "claude":
                        claude_landed_account = target
            elif isinstance(decision, NotifyDecision):
                message = "%s%s" % (prefix, decision.message)
                log.write("%snotify provider=%s reason=%s" % (prefix, provider, decision.reason))
                # A NotifyDecision describes the switch it accompanies, so
                # announcing it after a failed switch tells the owner the exact
                # opposite of what happened — the "success messages are wrong"
                # case this alarm exists to expose.
                if not switch_failed:
                    deliver_policy_notification(
                        decision, provider, state, now, log, message,
                        notifications_enabled=bool(config.get("notify", True)),
                        wall_incident_owned=bool(
                            claude_pane_hits if provider == "claude" else pane_hits
                        ),
                    )
            elif isinstance(decision, NoneDecision):
                detail = ""
                if provider == "codex" and decision.reason == "no-fresh-healthy-home":
                    detail = " " + _format_codex_home_reasons(
                        _codex_home_admissibility_reasons(
                            config["codex"], state, snapshot, now, config,
                        )
                    )
                log.write(
                    "%snone provider=%s reason=%s%s"
                    % (prefix, provider, decision.reason, detail)
                )
        if switch_failed:
            # Preserve transition flags/counters, but do not consume switch,
            # ladder rotation, or harvest timing until an executor actually acts.
            next_state = dataclasses.replace(
                next_state,
                last_switch_at=current_state.last_switch_at,
                last_ladder_rotation_at=current_state.last_ladder_rotation_at,
                last_harvest_at=current_state.last_harvest_at,
                harvested_resets=current_state.harvested_resets,
                # A dry run did not invoke a switch command. A real executor
                # failure did, so only that outcome keeps the retry throttle.
                unlanded_switch_attempts=(
                    next_state.unlanded_switch_attempts
                    if enforce
                    else current_state.unlanded_switch_attempts
                ),
            )
        apply_result_state(state, provider, next_state)
        if provider == "claude":
            update_claude_wall_gauge(state, next_state, now)

    if "claude" in results and not scoped_subject:
        evaluate_fable_reserve_incident(
            state,
            results["claude"],
            policy_config(config.get("claude") or {}, config, "claude"),
            now,
            log,
            notifications_enabled,
            control_lock=control_handle,
        )

    codex_resume_hits: List[Dict[str, Any]] = list(pane_hits)
    if "codex" in results:
        dead_homes = set(
            results["codex"].next_state.auth_dead_accounts.get("codex", {})
        )
        seen_codex_panes = {
            str(hit.get("pane") or "") for hit in codex_resume_hits
        }
        for hit in codex_pane_inventory:
            home = str(hit.get("home") or "")
            pane = str(hit.get("pane") or "")
            if home not in dead_homes or pane in seen_codex_panes:
                continue
            fingerprint = "auth-dead:%s:%s" % (home, pane or "unknown")
            pane_state = (state.get("panes", {}).get(pane) or {})
            if pane_state.get("resumeAttemptFingerprint") == fingerprint:
                continue
            codex_resume_hits.append({
                **hit, "fingerprint": fingerprint, "authDead": True,
            })
            seen_codex_panes.add(pane)

    if scoped_subject:
        codex_resume_hits = [
            hit for hit in codex_resume_hits
            if scoped_subject_valid
            and _resume_subject_matches(hit, scoped_subject)
        ]

    if codex_resume_hits and "codex" in snapshots:
        target = healthy_codex_target(
            snapshots["codex"],
            results["codex"],
            policy_config(config["codex"], config, "codex"),
            now,
            codex_switch_target,
        )
        pointer_switched = codex_switched
        current = snapshots["codex"].active_account_id
        if target is not None and target != current and not pointer_switched:
            prefix = "DRY-RUN " if not enforce else ""
            log.write("%swatcher pointer rotation target=%s" % (prefix, target))
            if enforce:
                state["updatedAt"] = now
                atomic_write(
                    STATE_PATH, json.dumps(state, indent=2, sort_keys=True) + "\n"
                )
                atomic_pointer(target)
                pointer_switched = strict_codex_pointer() == target
                if not pointer_switched:
                    log.write(
                        "watcher pointer rotation did not land target=%s" % target,
                        "WARN",
                    )
        elif target is not None and target == current:
            pointer_switched = strict_codex_pointer() == target
        codex_wall_landed = pointer_switched
        if scoped_subject and post_lock_resumes is not None:
            post_lock_resumes.append({
                "provider": "codex",
                "hits": list(codex_resume_hits),
                "target": target,
                "config": dict(config["codex"]),
                "now": now,
                "enforce": enforce,
                "pointerWasSwitched": pointer_switched,
            })
            moved = []
        else:
            moved = resume_panes(
                codex_resume_hits,
                target,
                config["codex"],
                state,
                now,
                enforce,
                pointer_switched,
                log,
                control_lock=control_handle,
                inventory_source=inventory_source,
            ) or []
        resume_dispositions.extend(moved)
        codex_hits_by_pane = {
            str(hit.get("pane") or ""): hit for hit in codex_resume_hits
        }
        for disposition in moved:
            pane = disposition.split("->", 1)[0]
            home = str((codex_hits_by_pane.get(pane) or {}).get("home") or "")
            if home in results["codex"].next_state.auth_dead_accounts.get("codex", {}):
                auth_dead_moves["codex"].setdefault(home, []).append(disposition)
        if _resume_mode(config["codex"]) == "shadow":
            for hit in codex_resume_hits:
                pane = str(hit.get("pane") or "")
                home = str(hit.get("home") or "")
                if home not in results["codex"].next_state.auth_dead_accounts.get("codex", {}):
                    continue
                dispositions = auth_dead_moves["codex"].setdefault(home, [])
                if not any(item.startswith("%s " % pane) for item in dispositions):
                    dispositions.append(_auth_dead_disposition(
                        "codex", hit, state.get("panes", {}).get(pane) or {},
                    ))

    claude_resume_hits: List[Dict[str, Any]] = [
        hit for hit in claude_pane_hits if not hit.get("authDead")
    ]
    if "claude" in results:
        dead_slots = set(
            results["claude"].next_state.auth_dead_accounts.get("claude", {})
        )
        seen_claude_panes = {
            str(hit.get("pane") or "") for hit in claude_resume_hits
        }
        for hit in claude_pane_inventory:
            slot = _claude_hit_account_id(
                str(hit.get("home") or ""), snapshots["claude"], config["claude"]
            )
            pane = str(hit.get("pane") or "")
            if slot not in dead_slots or pane in seen_claude_panes:
                continue
            fingerprint = "auth-dead:%s:%s" % (slot, pane or "unknown")
            pane_state = (state.get("claudePanes", {}).get(pane) or {})
            if pane_state.get("resumeAttemptFingerprint") == fingerprint:
                continue
            claude_resume_hits.append({
                **hit, "accountId": slot, "fingerprint": fingerprint,
                "authDead": True,
            })
            seen_claude_panes.add(pane)

    if scoped_subject:
        claude_resume_hits = [
            hit for hit in claude_resume_hits
            if scoped_subject_valid
            and _resume_subject_matches(hit, scoped_subject)
        ]

    if _claude_resume_executor_needed(
        claude_resume_hits, state,
    ) and "claude" in snapshots:
        if post_lock_resumes is not None:
            post_lock_resumes.append({
                "provider": "claude",
                "hits": list(claude_resume_hits),
                "result": results["claude"],
                "config": {
                    **config["claude"],
                    "_observationFreshnessSeconds": observation_freshness_seconds(
                        config, "claude",
                    ),
                },
                "now": now,
                "enforce": enforce,
                "landedAccount": claude_landed_account,
                "selectionSnapshot": snapshots["claude"],
            })
        # The Claude resume executor runs after this lock is released, so the
        # tick has no dispositions of its own to feed here: the executor books
        # its own outcome and the shadow arm below is the only auth-dead feed.
        for hit in claude_resume_hits:
            pane = str(hit.get("pane") or "")
            account = str(hit.get("accountId") or "")
            if (
                account in results["claude"].next_state.auth_dead_accounts.get("claude", {})
                and _resume_mode(config["claude"]) == "shadow"
            ):
                dispositions = auth_dead_moves["claude"].setdefault(account, [])
                if not any(item.startswith("%s " % pane) for item in dispositions):
                    dispositions.append(
                        _auth_dead_disposition(
                            "claude", hit,
                            state.get("claudePanes", {}).get(pane) or {},
                        )
                    )

    if "claude" in snapshots:
        reserved_nudges = _reserve_expired_claude_nudges(
            [
                hit for hit in claude_pane_inventory
                if (
                    hit.get("postResetNudge")
                    or str(hit.get("wallKind") or "")
                    == CLAUDE_USAGE_LIMIT_DIALOG_KIND
                )
                and (
                    not scoped_subject
                    or (
                        scoped_subject_valid
                        and _resume_subject_matches(hit, scoped_subject)
                    )
                )
            ],
            config,
            state,
            now,
            enforce,
            log,
            control_lock=control_handle,
            resume_panes=[
                str(hit.get("pane") or "") for hit in claude_resume_hits
            ],
            inventory_source=inventory_source,
        )
        if post_lock_nudges is not None:
            post_lock_nudges.extend(reserved_nudges)

    if scoped_subject:
        # The manual controller borrows only the matching resume/nudge
        # executor. Do not let its real tick reconcile, notify, refresh, or
        # otherwise mutate unrelated operational surfaces after selection.
        state["updatedAt"] = now
        atomic_write(STATE_PATH, json.dumps(state, indent=2, sort_keys=True) + "\n")
        return {
            "at": utc_stamp(now), "enforce": enforce,
            "decisions": tick_decisions,
            "resumeMoved": resume_dispositions,
            "resumeSubjectMatchCount": int(
                config.get("_resumeSubjectMatchCount", 0)
            ),
        }

    # Incidents are deliberately last among operational work. Watcher evidence
    # feeds collection and policy/execute first, so every alarm sees the real
    # landed/pending outcome rather than a stale pre-switch view.
    if "claude" in snapshots:
        goal_cleared_slots = {
            str(hit.get("accountId") or "")
            for hit in claude_pane_hits
            if hit.get("goalCleared") and hit.get("accountId")
        }
        sync_auth_dead_incidents(
            "claude", config["claude"], state, snapshots["claude"],
            results["claude"].next_state, auth_dead_moves["claude"],
            goal_cleared_slots, now, log, bool(config.get("notify", True)),
            control_lock=control_handle,
        )
        if config["claude"].get("identityGuard", True):
            guard_claude_identities(
                state, now, log, bool(config.get("notify", True)), scheduler_clock,
                config=config.get("claude") or {},
            )
    reconcile_plan_incidents(
        state, now, log, bool(config.get("notify", True)), control_lock=control_handle,
    )
    reconcile_identity_collision_incidents(
        state, now, log, bool(config.get("notify", True)), control_lock=control_handle,
    )
    if "claude" in snapshots:
        # Reserve the token-expiry refresh BEFORE any unusable classification:
        # the invisible clock must never start on a home the daemon is about
        # to repair itself.
        claude_refresh_pending = request_claude_expiry_refreshes(
            config["claude"], state, now, log,
        )
        scan_invisible_claude_accounts(
            config["claude"], state, snapshots["claude"], now, log,
            bool(config.get("notify", True)),
            control_lock=control_handle,
            runtime_config=config,
            refresh_pending_slots=claude_refresh_pending,
        )
        scan_unusable_claude_fleet(
            config["claude"], state, snapshots["claude"], now, log,
            bool(config.get("notify", True)),
            control_lock=control_handle,
            runtime_config=config,
        )
    if "codex" in snapshots:
        sync_auth_dead_incidents(
            "codex", config["codex"], state, snapshots["codex"],
            results["codex"].next_state, auth_dead_moves["codex"], set(),
            now, log, bool(config.get("notify", True)),
            control_lock=control_handle,
        )
        scan_dead_codex_auth(
            config["codex"], state, snapshots["codex"], now, log,
            bool(config.get("notify", True)),
            control_lock=control_handle,
        )
        scan_unusable_codex_fleet(
            config["codex"], state, snapshots["codex"], now, log,
            bool(config.get("notify", True)),
            control_lock=control_handle,
            runtime_config=config,
        )
        scan_walled_codex_processes(
            config["codex"], state, snapshots["codex"], results["codex"], now,
            log, notifications_enabled=bool(config.get("notify", True)),
            control_lock=control_handle,
            inventory_source=inventory_source,
        )
    # Evaluate a previous tick's unlanded request only after this tick has
    # collected and executed. Same-tick requests remain pending for next tick.
    scan_unlanded_switches(
        config, state, snapshots, now, log, bool(config.get("notify", True)),
        control_lock=control_handle,
    )
    if alert_settings.get("rawClaudeProcesses", False):
        hygiene_started = time.perf_counter()
        metrics = measure_claude_session_hygiene(inventory_source=inventory_source)
        metrics["hygiene_scan_ms"] = int(
            round((time.perf_counter() - hygiene_started) * 1000)
        )
        metrics["at"] = now
        state["sessionHygiene"] = metrics
        alert_raw_claude_processes(
            state, metrics, now, log, bool(config.get("notify", True)),
            control_lock=control_handle,
        )
    claude_incident_hits = claude_wall_incident_hits(
        state, claude_pane_hits, now,
    )
    if "claude" in results:
        mark_claude_fable_cap_peers(
            claude_incident_hits, results["claude"], config["claude"], state,
        )
    evaluate_wall_incidents(
        state, claude_incident_hits,
        pane_hits, now, log,
        bool(config.get("notify", True)),
        claude_landed=bool(claude_landed_account),
        codex_landed=codex_wall_landed,
        raw_sessions=metrics.get("raw_sessions") or [],
        control_lock=control_handle,
    )
    if "claude" in snapshots and "claude" in results:
        evaluate_visibility_guards(
            state, config["claude"], snapshots["claude"], results["claude"],
            claude_incident_hits,
            bool(claude_landed_account and claude_landed_account != snapshots["claude"].active_account_id),
            now, log, notifications_enabled, control_lock=control_handle,
        )

    evaluate_stuck_panes(
        config,
        state,
        [
            *({**pane, "provider": "claude"} for pane in claude_pane_inventory),
            *({**pane, "provider": "codex"} for pane in codex_pane_inventory),
        ],
        now,
        log,
        notifications_enabled,
        control_lock=control_handle,
    )

    maybe_send_daily_proof(
        config, state, snapshots, metrics, now, log, control_lock=control_handle
    )
    state["snapshots"] = {name: snapshot_json(value) for name, value in snapshots.items()}
    state["updatedAt"] = now
    state["lastDecisions"] = (state["lastDecisions"] + tick_decisions)[-50:]
    atomic_write(STATE_PATH, json.dumps(state, indent=2, sort_keys=True) + "\n")
    return {
        "at": utc_stamp(now), "enforce": enforce,
        "decisions": tick_decisions,
        "resumeMoved": resume_dispositions,
        "resumeSubjectMatchCount": int(
            config.get("_resumeSubjectMatchCount", 0)
        ) if scoped_subject else None,
    }


def handle_signal(signum: int, frame: Any) -> None:
    del signum, frame
    global STOP_REQUESTED
    STOP_REQUESTED = True


def record_tick_failure(
    state: Dict[str, Any], error: BaseException, consecutive: int, log: Log,
) -> None:
    """Make a surviving daemon-boundary exception actionable on its first tick."""

    counters = state.setdefault("operationalCounters", {})
    by_type = counters.setdefault("tick_failures", {})
    if not isinstance(by_type, dict):
        by_type = {}
        counters["tick_failures"] = by_type
    name = type(error).__name__
    by_type[name] = int(by_type.get(name, 0)) + 1
    frames = traceback.extract_tb(error.__traceback__)[-6:]
    rendered = " | ".join(
        "%s:%s in %s" % (frame.filename, frame.lineno, frame.name)
        for frame in frames
    ) or "<no traceback>"
    log.write(
        "tick failed (%d in a row): %s: %s traceback=%s"
        % (consecutive, name, error, rendered),
        "ERROR",
    )


def parse_args(arguments: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="run one collection and policy tick")
    parser.add_argument("--dry-run", action="store_true", help="force enforcement off")
    parser.add_argument(
        "--force",
        action="store_true",
        help="with --once, explicitly bypass direct-probe budgets",
    )
    parser.add_argument("--status", action="store_true", help="pretty-print persisted state and exit")
    return parser.parse_args(arguments)


def control_main(arguments: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(prog="subswitchctl")
    commands = parser.add_subparsers(dest="command", required=True)
    codex_home = commands.add_parser("codex-home")
    codex_home_group = codex_home.add_mutually_exclusive_group()
    codex_home_group.add_argument("--check", metavar="HOME")
    codex_home_group.add_argument("--record-stale-redirect", action="store_true")
    homes = commands.add_parser("codex-homes")
    homes.add_argument("--json", action="store_true")
    commands.add_parser("claude-home")
    stuck = commands.add_parser("stuck")
    stuck.add_argument("--json", action="store_true")
    resume = commands.add_parser("resume")
    resume.add_argument("target", help="tmux session name or pane id")
    rotate = commands.add_parser("codex-rotate")
    rotate.add_argument("--exhausted", required=True)
    admit = commands.add_parser("probe-admit")
    admit.add_argument("--provider", required=True, choices=("claude", "codex"))
    admit.add_argument("--slot", required=True)
    admit.add_argument("--kind", required=True, choices=("usage", "identity", "plan", "telemetry"))
    admit.add_argument("--episode")
    admit.add_argument("--identity")
    admit.add_argument("--explain", action="store_true")
    record = commands.add_parser("probe-record")
    record.add_argument("--provider", required=True, choices=("claude", "codex"))
    record.add_argument("--slot", required=True)
    record.add_argument("--kind", required=True, choices=("usage", "identity", "plan", "telemetry"))
    record.add_argument("--status", required=True, choices=("ok", "429", "error"))
    record.add_argument("--resets-at")
    record.add_argument("--episode")
    record.add_argument("--identity")
    record.add_argument("--usage-json")
    record.add_argument("--identity-json")
    wall_hit = commands.add_parser("wall-hit")
    wall_hit.add_argument("--provider", required=True, choices=("claude",))
    wall_hit.add_argument("--home", required=True)
    wall_hit.add_argument("--banner", required=True)
    wall_hit.add_argument(
        "--source", default="external", choices=("keepalive", "external")
    )
    wall_clear = commands.add_parser("wall-clear")
    wall_clear.add_argument("--provider", required=True, choices=("claude",))
    wall_clear.add_argument("--home", required=True)
    wall_clear.add_argument("--reason", required=True)
    args = parser.parse_args(arguments)
    if args.command == "codex-home":
        if args.check is not None:
            return control_codex_home_check(args.check)
        return control_codex_home(args.record_stale_redirect)
    if args.command == "codex-homes":
        return control_codex_homes(args.json)
    if args.command == "claude-home":
        return control_claude_home()
    if args.command == "codex-rotate":
        return control_codex_rotate(args.exhausted)
    if args.command == "stuck":
        return control_stuck(args.json)
    if args.command == "resume":
        return control_resume(args.target)
    if args.command == "wall-hit":
        return control_wall_hit(
            args.provider, args.home, args.banner, args.source
        )
    if args.command == "wall-clear":
        return control_wall_clear(args.provider, args.home, args.reason)
    if args.command == "probe-record":
        return control_probe_record(
            args.provider, args.slot, args.kind, args.status, args.resets_at,
            episode=args.episode, identity=args.identity,
            usage_json=args.usage_json, identity_json=args.identity_json,
        )
    return control_probe_admit(
        args.provider, args.slot, args.kind, episode=args.episode,
        explain=args.explain, identity=args.identity,
    )


def main(
    arguments: Sequence[str], clock: Optional[Clock] = None,
    inventory_source: Optional[Callable[[], Dict[str, Dict[str, Any]]]] = None,
) -> int:
    _CODEX_AUTH_EPISODE.clear()
    if arguments and arguments[0] in (
        "codex-home", "codex-homes", "claude-home", "codex-rotate", "probe-admit", "probe-record",
        "stuck", "resume", "wall-hit", "wall-clear",
    ):
        try:
            return control_main(arguments)
        except Exception as error:  # control boundary: fail closed, no stdout
            print("subswitchctl: %s" % error, file=sys.stderr)
            return 2
    args = parse_args(arguments)
    if args.force and not args.once:
        print("subswitchd: --force is allowed only with --once", file=sys.stderr)
        return 2
    if args.status:
        print(json.dumps(merge_state(load_json(STATE_PATH, {})), indent=2, sort_keys=True))
        return 0
    state = merge_state(load_json(STATE_PATH, {}))
    log = Log(LOG_PATH)
    try:
        config = ensure_config(state=state, log=log)
    except (OSError, ValueError, RuntimeError) as error:
        print("subswitchd: %s" % error, file=sys.stderr)
        return 2
    scheduler_clock = clock or SYSTEM_CLOCK
    try:
        recover_claude_lane_handoff(
            config, state, log, scheduler_clock, force=bool(args.force),
            inventory_source=inventory_source or _system_claude_inventory_source,
        )
    except (LaneError, OSError, ValueError) as error:
        # Historical context removed
        # Historical context removed
        log.write("Claude lane startup recovery deferred safely: %s" % error, "WARN")
    if not args.once:
        startup_lock = acquire_control_lock()
        try:
            startup_state = merge_state(load_json(STATE_PATH, {}))
            _merge_control_operational_counters(startup_state, state)
            state = startup_state
            runtime = state.setdefault("daemonRuntime", {})
            starts = int(runtime.get("starts", 0)) + 1
            runtime.update({
                "startedAt": scheduler_clock.now_wall(),
                "starts": starts,
                "restarts": max(0, starts - 1),
                "probeBootstrapPending": True,
            })
            if (
                _claude_lane_homes(config.get("claude") or {})
                and lane_mode(config.get("claude") or {}) == "enforce"
            ):
                reconcile_claude_drained_entries(
                    config.get("claude") or {}, state,
                    scheduler_clock.now_wall(),
                )
            warn_configured_freshness_below_interval(config, log)
            _write_control_state(state)
        finally:
            release_control_lock(startup_lock)
        # A previous daemon may have exited after creating its marked temporary
        # tmux object. Reconcile only after releasing control.lock; ownership is
        # re-proved immediately before cleanup and operator objects are untouched.
        reconcile_claude_replacement_reservations(state, log)
    else:
        warn_configured_freshness_below_interval(config, log)
    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)
    log.write(
        "daemon starting once=%s forceDryRun=%s forceProbes=%s"
        % (args.once, args.dry_run, args.force)
    )

    initial_poll = normalized_poll_seconds(config, log)
    if not args.once:
        initial_delay = next_poll_delay(
            scheduler_clock.now_wall(), initial_poll,
            probe_phase_seconds(config, initial_poll),
        )
        deadline = scheduler_clock.now_mono() + initial_delay
        while not STOP_REQUESTED and scheduler_clock.now_mono() < deadline:
            time.sleep(
                max(0.0, min(1.0, deadline - scheduler_clock.now_mono()))
            )
    consecutive_tick_failures = 0
    while not STOP_REQUESTED:
        try:
            bootstrap_probes = _reload_tick_state(state)
            summary = tick(
                config, state, args.dry_run, log, args.force,
                clock=scheduler_clock,
                inventory_source=inventory_source or _system_claude_inventory_source,
                notifications_enabled=bool(config.get("notify", True))
                and not args.dry_run and not args.once,
                bootstrap_probes=bootstrap_probes,
            )
            consecutive_tick_failures = 0
            resolved_tick_failure = resolve_incident(
                state, "daemon", "tick", "tick-failure",
                scheduler_clock.now_wall(), log, bool(config.get("notify", True)),
            )
            if resolved_tick_failure is not None:
                _persist_delivery_state(state)
            if args.once:
                print(json.dumps(summary, indent=2, sort_keys=True))
                break
        except Exception as error:  # daemon boundary: preserve next tick
            # COUNTED, not just logged. `tick failed` had no consumer anywhere:
            # a bad number in config, an unwritable state file, or a disabled
            # provider raised every 60s forever while the daemon stayed alive and
            # the watchdog — which greps for DECISION lines written before the
            # work — read it as healthy. Nothing switched, nobody was told.
            consecutive_tick_failures += 1
            try:
                record_tick_failure(state, error, consecutive_tick_failures, log)
                if consecutive_tick_failures >= 3:
                    failure_now = scheduler_clock.now_wall()
                    open_incident(
                        state, "daemon", "tick", "tick-failure",
                        type(error).__name__,
                        "%d failures; nothing switching; %s"
                        % (consecutive_tick_failures, str(error)[:100]),
                        "tail -n 100 ~/.config/subswitch/logs/subswitchd.log",
                        None, failure_now, log, bool(config.get("notify", True)),
                    )
                    _persist_delivery_state(state)
            except Exception:  # noqa: BLE001
                # A full/unwritable volume must not turn a survivable tick
                # failure into a dead daemon — losing the log is survivable,
                # losing all switching is not.
                pass
            if args.once:
                print("subswitchd: tick failed: %s" % error, file=sys.stderr)
                return 1
        # pollSeconds is operator-supplied. A non-numeric value used to raise
        # OUTSIDE the tick boundary and kill the daemon outright; an absurd one
        # ("1e309" -> inf) parked polling forever. Both mean no switching at all,
        # which is the worst possible failure, so clamp to a sane range.
        poll_seconds = normalized_poll_seconds(config, log)
        delay = next_poll_delay(
            scheduler_clock.now_wall(), poll_seconds,
            probe_phase_seconds(config, poll_seconds),
        )
        # If the tick completed exactly on a boundary, the next poll is one
        # period later, not another immediate tick.
        if delay < 0.001:
            delay = poll_seconds
        deadline = scheduler_clock.now_mono() + delay
        while not STOP_REQUESTED and scheduler_clock.now_mono() < deadline:
            # The deadline can pass between the loop test and this call, making
            # the duration negative — time.sleep() raises on that.
            time.sleep(
                max(0.0, min(1.0, deadline - scheduler_clock.now_mono()))
            )
        try:
            config = ensure_config(state=state, log=log)
            warn_configured_freshness_below_interval(config, log)
            reload_lock = acquire_control_lock()
            try:
                persisted = merge_state(load_json(STATE_PATH, {}))
                merge_control_owned_state(state, persisted)
                _write_control_state(state)
            finally:
                release_control_lock(reload_lock)
        except (OSError, ValueError, RuntimeError) as error:
            log.write("config reload failed; retaining prior config: %s" % error, "WARN")
    log.write("daemon stopped cleanly")
    return 0


def _increment_operational_counter(
    state: Dict[str, Any], name: str, amount: int = 1,
) -> None:
    defaults = default_state()["operationalCounters"]
    counters = state.setdefault("operationalCounters", {})
    if not isinstance(counters, dict):
        counters = {}
        state["operationalCounters"] = counters
    for key, value in defaults.items():
        counters.setdefault(key, value)
    counters[name] = int(counters.get(name, 0)) + amount


def _switch_target_mode_issue(provider: str, home: str) -> Optional[str]:
    try:
        path = Path(home) if provider == "codex" else Path(home) / ".credentials.json"
        stat = path.stat()
    except OSError:
        return None
    mode = stat.st_mode & 0o777
    if provider == "codex":
        return "mode-not-0700" if stat.st_uid != os.getuid() or mode != 0o700 else None
    return "credentials-mode-not-0600" if mode != 0o600 else None


def switch_target_mode_exclusions(
    provider: str, config: Dict[str, Any], state: Dict[str, Any],
    snapshot: ProviderSnapshot, log: Log,
) -> Dict[str, str]:
    """Exclude unsafe candidate homes once, without throwing out of a tick."""

    homes = (
        resolve_codex_homes(config)
        if provider == "codex" else resolve_claude_homes(config)
    )
    active = str(snapshot.active_account_id or "")
    warnings = state.setdefault("switchTargetModeWarnings", {})
    exclusions: Dict[str, str] = {}
    live_keys = set()
    for index, home in enumerate(homes, 1):
        account_id = home if provider == "codex" else str(index)
        if account_id == active and provider != "codex":
            continue
        issue = _switch_target_mode_issue(provider, home)
        key = "%s:%s" % (provider, home)
        if issue is None:
            warnings.pop(key, None)
            continue
        live_keys.add(key)
        exclusions[account_id] = issue
        if key in warnings:
            continue
        fix = (
            "chmod 700 %s" % home
            if provider == "codex" else
            "chmod 600 %s" % (Path(home) / ".credentials.json")
        )
        warnings[key] = {"reason": issue, "fix": fix}
        _increment_operational_counter(state, "switch_target_excluded_mode")
        if provider == "codex" and account_id == active:
            log.write(
                "Codex active home excluded: %s, fix=%s" % (issue, fix),
                "WARN",
            )
        else:
            log.write(
                "%s switch target excluded home=%s reason=%s fix=%s"
                % (provider.title(), home, issue, fix),
                "WARN",
            )
    for key in list(warnings):
        if key.startswith(provider + ":") and key not in live_keys:
            warnings.pop(key, None)
    return exclusions


def _apply_target_exclusions(
    snapshot: ProviderSnapshot, exclusions: Dict[str, str],
) -> ProviderSnapshot:
    if not exclusions:
        return snapshot
    return dataclasses.replace(
        snapshot,
        accounts=tuple(
            dataclasses.replace(
                account,
                windows=tuple(),
                error=exclusions[account.account_id],
                probe_error=exclusions[account.account_id],
                valid_observation=False,
                credential_usable=False,
            ) if account.account_id in exclusions else account
            for account in snapshot.accounts
        ),
    )


def _acquire_persistence_lock(
    control_lock: Optional[ControlLock],
) -> Optional[ControlLock]:
    """Borrow a live owner, acquire only when absent, reject invalid borrowers."""

    if control_lock is None:
        return acquire_control_lock()
    if not _has_control_lock(control_lock):
        raise RuntimeError("persistence requires a live ControlLock capability")
    return None


def _pane_agent_pid(
    pane_pid: str, provider: str,
    inventory: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Optional[str]:
    """Return the provider TUI PID, excluding its wrapper-shell ancestor."""

    for pid in _pane_process_tree(pane_pid, inventory):
        if inventory is not None:
            row = inventory.get(pid) or inventory.get(str(pid))
            if not isinstance(row, dict):
                continue
            argv = [str(item) for item in row.get("argv") or []]
            executable = str(row.get("executable") or (argv[0] if argv else ""))
            name = Path(executable).name.lower()
        else:
            code, output, _ = run_command(["ps", "-o", "comm=", "-p", pid], timeout=5)
            if code != 0:
                continue
            name = Path(output.strip()).name.lower()
        if name.startswith(provider):
            return pid
    return None



def sync_auth_dead_incidents(
    provider: str,
    config: Dict[str, Any],
    state: Dict[str, Any],
    snapshot: ProviderSnapshot,
    provider_state: PolicyState,
    moved: Dict[str, List[str]],
    goal_cleared: "set[str]",
    now: float,
    log: Log,
    notifications_enabled: bool = True,
    control_lock: Optional["ControlLock"] = None,
) -> None:
    """Expose policy auth-death latches with the exact recovery and move proof."""

    dead = dict(provider_state.auth_dead_accounts.get(provider, {}))
    if provider == "claude":
        # Defensive scanner boundary for callers outside a full tick.
        for subject in _clear_stored_claude_auth_dead_latches(config, state):
            dead.pop(subject, None)
        # While the wall is live, its own incident is the exact diagnosis.
        for subject in _claude_walled_slots(config, state, now):
            dead.pop(subject, None)
    accounts = {account.account_id: account for account in snapshot.accounts}
    for subject in dead:
        account = accounts.get(subject)
        evidence = " ".join(filter(None, (
            account.error if account else None,
            account.probe_error if account else None,
        ))).lower()
        if "credentials-empty" in evidence:
            reason = "credentials-empty"
        elif "invalid_grant" in evidence or re.search(r"\b401\b", evidence):
            reason = "auth-401"
        else:
            existing = (state.get("incidents") or {}).get(
                incident_id(provider, subject, "account-unusable")
            ) or {}
            match = re.search(r"\breason=([^\s;]+)", str(existing.get("detail") or ""))
            reason = match.group(1) if match else "auth-dead"
        remedy = (
            "~/Code/subswitch/bin/claude-relogin.sh %s" % subject
            if provider == "claude" else
            "~/Code/subswitch/bin/codex-relogin.sh %s" % subject
        )
        moved_items = moved.get(subject) or []
        detail = "reason=%s moved=%s" % (
            reason,
            ",".join(moved_items) if moved_items else "none",
        )
        if subject in goal_cleared:
            detail += "; /goal was cleared; cannot re-arm /goal programmatically"
        open_incident(
            state, provider, subject, "account-unusable", "auth-dead",
            detail, remedy, _account_reset(snapshot, subject), now, log,
            notifications_enabled, control_lock=control_lock,
        )
    for entry in list((state.get("incidents") or {}).values()):
        if not isinstance(entry, dict):
            continue
        if (
            entry.get("provider") != provider
            or entry.get("kind") != "account-unusable"
            or entry.get("class") != "auth-dead"
            or entry.get("status") != "open"
        ):
            continue
        subject = str(entry.get("subject") or "")
        if subject in dead:
            continue
        resolve_incident(
            state, provider, subject, "account-unusable", now, log,
            notifications_enabled, control_lock=control_lock,
        )


def _inventory_claude_process_argv(
    pid: str, inventory: Dict[str, Dict[str, Any]],
) -> Optional[Tuple[List[str], str]]:
    """Read Claude argv/environment solely from an injected process inventory."""

    row = inventory.get(pid) or inventory.get(str(pid))
    if not isinstance(row, dict):
        return None
    argv = [str(item) for item in row.get("argv") or []]
    if not _claude_identity(argv):
        return None
    environment = [str(item) for item in row.get("environment") or []]
    config_dir = next(
        (
            entry.split("=", 1)[1] for entry in environment
            if entry.startswith("CLAUDE_CONFIG_DIR=")
        ),
        None,
    )
    if not config_dir:
        config_dir, ambiguous = _config_dir_from_open_credentials(
            _claude_open_paths(pid, inventory)
        )
        if ambiguous:
            return None
    config_dir = config_dir or "~/.claude"
    return argv, str(Path(config_dir).expanduser().resolve())


def _configured_signatures(
    config: Optional[Dict[str, Any]], key: str, defaults: Sequence[str]
) -> Tuple[str, ...]:
    watcher = (config or {}).get("watcher")
    watcher = watcher if isinstance(watcher, dict) else {}
    raw = watcher.get(key)
    if not isinstance(raw, list):
        return tuple(defaults)
    values = tuple(str(value) for value in raw if isinstance(value, str) and value)
    return values or tuple(defaults)


def _final_status_line_above_idle_prompt(
    capture: str, tail_lines: int,
) -> Optional[str]:
    """Return current status content only when the shared walker saw a prompt."""

    lines = capture.splitlines()[-tail_lines:]
    walked = _claude_tui_status_walk(lines)
    if walked.prompt_index is None or walked.content_index is None:
        return None
    return lines[walked.content_index].strip()


def _stuck_status_match(
    capture: str, signatures: Sequence[str]
) -> Optional[str]:
    """Return an exact terminal product failure from the STATUS position."""

    status = _final_status_line_above_idle_prompt(capture, 40)
    return status if status in signatures else None


def _stuck_fingerprint(
    pane: str, status: str, process_pid: str, process_started_at: Any,
) -> str:
    """Bind a pane status to the provider process that produced it."""

    material = "%s:%s:%s:%s" % (
        pane, status, process_pid or "unknown", process_started_at or "unknown"
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _stuck_cause(status: str) -> str:
    return re.sub(r"^(?:●\s+|ERROR:\s*)", "", status).strip()


def _latest_resume_attempt_at(pane_state: Dict[str, Any]) -> Optional[float]:
    values: List[float] = []
    attempts = pane_state.get("resumeAttempts")
    attempts = attempts if isinstance(attempts, dict) else {}
    for entry in attempts.values():
        if not isinstance(entry, dict):
            continue
        last = entry.get("lastAttemptAt")
        if isinstance(last, (int, float)) and not isinstance(last, bool):
            values.append(float(last))
        values.extend(
            float(value) for value in (entry.get("timestamps") or [])
            if isinstance(value, (int, float)) and not isinstance(value, bool)
        )
    last_resume = pane_state.get("lastResumeAt")
    if isinstance(last_resume, (int, float)) and not isinstance(last_resume, bool):
        values.append(float(last_resume))
    return max(values) if values else None


def _stuck_attempted_since(
    pane_state: Dict[str, Any], fingerprint: str, since: float
) -> bool:
    if pane_state.get("resumeAttemptFingerprint") != fingerprint:
        last_resume = pane_state.get("lastResumeAt")
        return bool(
            isinstance(last_resume, (int, float))
            and not isinstance(last_resume, bool)
            and float(last_resume) >= since
        )
    attempted_at = _latest_resume_attempt_at(pane_state)
    return attempted_at is not None and attempted_at >= since


def _stuck_tried(config: Dict[str, Any], pane_state: Dict[str, Any]) -> str:
    watcher = config.get("watcher") if isinstance(config.get("watcher"), dict) else {}
    if str(watcher.get("resumeMode") or "shadow").lower() != "enforce":
        return "shadow: would resume"
    if pane_state.get("pendingBusy"):
        return "enforce: deferred busy"
    return "enforce: no attempt"


def _heartbeat_text(hostname: str, stuck: Sequence[Dict[str, Any]]) -> str:
    safe_host = re.sub(r"\s+", "_", hostname.strip())[:64] or "unknown"
    prefix = "host=%s stuck=%d: " % (safe_host, len(stuck))
    parts = []
    for entry in stuck:
        session = re.sub(r"\s+", "_", str(entry.get("session") or entry.get("pane") or "unknown"))[:64]
        cause = re.sub(r"\s+", " ", str(entry.get("cause") or "unknown"))[:120]
        tried = re.sub(r"\s+", " ", str(entry.get("tried") or "resume pending"))[:100]
        parts.append("%s(%s, %dm, tried=%s)" % (
            session, cause, int(entry.get("ageMinutes", 0)), tried,
        ))
    for count in range(len(parts), 0, -1):
        omitted = len(parts) - count
        suffix = " +%d more" % omitted if omitted else ""
        line = prefix + " … ".join(parts[:count]) + suffix
        if len(line) <= STUCK_HEARTBEAT_MAX_CHARS:
            return line
    return (prefix + parts[0])[:STUCK_HEARTBEAT_MAX_CHARS]


def evaluate_stuck_panes(
    config: Dict[str, Any], state: Dict[str, Any], pane_inventory: Sequence[Dict[str, Any]],
    now: float, log: Log, notifications_enabled: bool,
    hostname: Optional[str] = None, control_lock: Optional["ControlLock"] = None,
) -> List[Dict[str, Any]]:
    """Track terminal failures and deliver one host heartbeat per hour."""

    signatures = _configured_signatures(
        config, "stuckSignatures", DEFAULT_STUCK_SIGNATURES
    )
    claude_wall_signatures = _configured_signatures(
        config, "claudeWallSignatures", DEFAULT_CLAUDE_WALL_SIGNATURES
    )
    tracked = state.setdefault("stuckPanes", {})
    if not isinstance(tracked, dict):
        tracked = {}
        state["stuckPanes"] = tracked
    seen = set()
    for pane_info in pane_inventory:
        if not isinstance(pane_info, dict):
            continue
        pane = str(pane_info.get("pane") or "")
        provider = str(pane_info.get("provider") or "")
        if not pane or provider not in ("claude", "codex"):
            continue
        key = "%s:%s" % (provider, pane)
        capture = str(pane_info.get("screenCapture") or "")
        wall_match = (
            _claude_wall_match(capture, claude_wall_signatures)
            if provider == "claude" else None
        )
        status = (
            wall_match.banner if wall_match is not None
            else _stuck_status_match(capture, signatures)
        )
        previous = tracked.get(key)
        if status is None:
            if isinstance(previous, dict) and previous.get("stuckEver"):
                _increment_operational_counter(state, "stuck_resolved")
            tracked.pop(key, None)
            continue
        seen.add(key)
        fingerprint = _stuck_fingerprint(
            pane,
            status,
            str(pane_info.get("agentPid") or ""),
            pane_info.get("agentStartedAt"),
        )
        if not isinstance(previous, dict) or previous.get("fingerprint") != fingerprint:
            if isinstance(previous, dict) and previous.get("stuckEver"):
                _increment_operational_counter(state, "stuck_resolved")
            previous = {"fingerprint": fingerprint, "stuckSince": float(now)}
        since = float(previous.get("stuckSince", now))
        pane_state = state.setdefault(
            "claudePanes" if provider == "claude" else "panes", {}
        ).setdefault(pane, {})
        attempted = _stuck_attempted_since(pane_state, fingerprint, since)
        is_stuck = now - since >= STUCK_AFTER_SECONDS and not attempted
        record = {
            **previous,
            "provider": provider,
            "pane": pane,
            "session": str(
                pane_info.get("session") or pane_info.get("surface") or pane
            ),
            "cause": _stuck_cause(status),
            "stuck": is_stuck,
            "stuckEver": bool(previous.get("stuckEver") or is_stuck),
            "tried": _stuck_tried(config, pane_state),
        }
        tracked[key] = record
    for key in list(tracked):
        if key in seen:
            continue
        previous = tracked.pop(key)
        if isinstance(previous, dict) and previous.get("stuckEver"):
            _increment_operational_counter(state, "stuck_resolved")

    current = []
    for record in tracked.values():
        if not isinstance(record, dict) or not record.get("stuck"):
            continue
        item = dict(record)
        item["ageMinutes"] = max(
            0, int((now - float(item.get("stuckSince", now))) // 60)
        )
        current.append(item)
    current.sort(key=lambda item: (
        str(item.get("session") or ""), str(item.get("provider") or ""),
        str(item.get("pane") or ""),
    ))
    counters = state.setdefault("operationalCounters", {})
    counters["stuck_panes_now"] = len(current)
    if not current:
        return current
    last_sent = state.get("lastStuckHeartbeatAt")
    last_sent = float(last_sent) if isinstance(last_sent, (int, float)) else 0.0
    if last_sent > 0.0 and now - last_sent < STUCK_HEARTBEAT_SECONDS:
        return current
    host = hostname or _host_name()
    line = _heartbeat_text(host, current)
    if not notifications_enabled:
        log.write("STUCK HEARTBEAT LOG-ONLY panes=%d %s" % (len(current), line))
        return current
    # Reserve the hourly host latch before delivery so a crash or retry cannot
    # duplicate the heartbeat.
    state["lastStuckHeartbeatAt"] = float(now)
    _persist_delivery_state(state, control_lock)
    if notify(
        line, "stuck-heartbeat:%s" % host, state, now, log,
        rotation=True, whatsapp=True, budgeted=False,
    ):
        _increment_operational_counter(state, "stuck_heartbeats_sent")
        _persist_delivery_state(state, control_lock)
        log.write("STUCK HEARTBEAT SENT panes=%d" % len(current))
    return current


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
