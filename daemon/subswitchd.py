#!/usr/bin/python3
"""subswitch usage poller, policy runner, and Codex session watcher."""

import argparse
import base64
import dataclasses
import fcntl
import glob
import hashlib
import http.client
import json
import os
import re
import signal
import shlex
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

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
    codex_home_is_fresh_healthy,
    evaluate,
    select_codex_target,
)


REPO_DIR = Path(__file__).resolve().parent.parent
CONFIG_ROOT = Path(
    os.environ.get("SUBSWITCH_CONFIG_HOME", "~/.config/subswitch")
).expanduser()
CONFIG_PATH = CONFIG_ROOT / "config.json"
STATE_PATH = CONFIG_ROOT / "state.json"
CONTROL_LOCK_PATH = CONFIG_ROOT / "control.lock"
LOG_PATH = CONFIG_ROOT / "logs" / "subswitchd.log"
EXAMPLE_CONFIG = REPO_DIR / "config.example.json"
LOG_LIMIT_BYTES = 5 * 1024 * 1024
USAGE_LIMIT_TEXT = "You've hit your usage limit"
# Historical context removed
USAGE_LIMIT_RE = re.compile(r"You've (?:hit|reached) your (?:usage|session|weekly|[A-Za-z0-9 .-]+?) limit")


def is_usage_limit_line(text: str) -> bool:
    return bool(USAGE_LIMIT_RE.search(text))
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
CLAUDE_LIMIT_RE = re.compile(
    r"hit\s+your\s+(?:(?:session|usage|weekly)\s+)?limit"
    r"|^\s*(?:error\s*[:=-]?\s*)?usage\s+limit\b"
    r"|\b(?:status\s*[:=]?\s*)?429\b",
    re.IGNORECASE,
)
CLAUDE_ASSISTANT_LINE_RE = re.compile(r"^[●⏺]")
CLAUDE_CAPTURE_HISTORY_LINES = 80
STOP_REQUESTED = False
DEFAULT_CODEX_HOME_GLOB = "~/.codex*"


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
        "codexBackoff": {},
        "claudePanes": {},
        "claudeAutoResumes": 0,
        "codexIdentities": {},
        "claudeIdentities": {},
        "claudeInvisible": {},
        "claudeUnreachable": {},
        "claudeFleetUnusable": {},
        "codexUnusable": {},
        "pendingSwitch": {},
        "planVerdicts": {},
        "deadAuth": {},
        "panes": {},
        "walledPids": {},
        "lastDecisions": [],
    }


def load_json(path: Path, fallback: Any) -> Any:
    try:
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return fallback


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
        "codexBackoff",
        "claudePanes",
        "codexIdentities",
        "claudeIdentities",
        "claudeInvisible",
        "deadAuth",
        "panes",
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
    ):
        if key in loaded and isinstance(loaded[key], type(state[key])):
            state[key] = loaded[key]
    # This is a counter rather than watcher metadata; keep it distinct from the
    # per-pane debounce records and accept only ordinary non-negative integers.
    resumes = loaded.get("claudeAutoResumes")
    if isinstance(resumes, int) and not isinstance(resumes, bool) and resumes >= 0:
        state["claudeAutoResumes"] = resumes
    providers = loaded.get("providers")
    if isinstance(providers, dict):
        for provider in ("claude", "codex"):
            value = providers.get(provider)
            if isinstance(value, dict):
                state["providers"][provider].update(value)
    return state


def ensure_config() -> Dict[str, Any]:
    if not CONFIG_PATH.exists():
        with EXAMPLE_CONFIG.open("r", encoding="utf-8") as handle:
            content = handle.read()
        atomic_write(CONFIG_PATH, content)
    config = load_json(CONFIG_PATH, None)
    if not isinstance(config, dict):
        raise RuntimeError("config is not a JSON object: %s" % CONFIG_PATH)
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


def guard_claude_identities(
    payload: Dict[str, Any], state: Dict[str, Any], now: float, log: Log,
    notifications_enabled: bool = True,
) -> None:
    """Reject duplicate Claude identities from the already-collected payload."""
    registry = state["claudeIdentities"]
    accounts = payload.get("accounts")
    if not isinstance(accounts, list) or not accounts:
        return  # empty/partial response — never erase the baseline from it
    active = payload.get("activeAccountNumber")
    active_slot = str(active) if active is not None else None
    by_org: Dict[str, List[str]] = {}
    seen_slots = set()
    for raw in accounts:
        number = raw.get("number") if isinstance(raw, dict) else None
        if not isinstance(number, int):
            continue  # a missing/non-numeric slot must not become the "None" slot
        slot = str(number)
        org = raw.get("organizationUuid")
        email = raw.get("email") or raw.get("emailAddress")
        if not org:
            continue
        seen_slots.add(slot)
        by_org.setdefault(str(org), []).append(email or slot)
        previous = registry.get(slot)
        if isinstance(previous, dict) and previous.get("org") and previous["org"] != org:
            message = "Claude slot %s changed account: %s -> %s (a cswap add/login overwrote it)" % (
                slot, previous.get("email") or previous["org"], email or org,
            )
            log.write(message, "WARN")
            if notifications_enabled:
                notify(message, "claude-identity:%s:%s" % (slot, org), state, now, log)
        registry[slot] = {"org": org, "email": email or ""}
    for slot in list(registry):
        # `cswap list` can omit the active record while preserving its pointer.
        # Keep its last verified identity so the synthesized record can still
        # authenticate and reach the direct usage probe.
        if slot not in seen_slots and slot != active_slot:
            registry.pop(slot, None)
    for org, holders in by_org.items():
        if len(holders) > 1:
            message = "Claude DUPLICATE account across slots %s (org %s) — one is redundant." % (
                ", ".join(holders), org[:8],
            )
            log.write(message, "WARN")
            if notifications_enabled:
                notify(message, "claude-duplicate:%s" % org, state, now, log)


# Historical context removed
# a prolonged cswap glitch can't make the daemon hammer the rate-limited usage
# endpoint every 60s tick. {slot: {"at": epoch, "windows": (...), "backoff_until": epoch}}
_CLAUDE_DIRECT_CACHE: Dict[str, Dict[str, Any]] = {}


def _http_probe_error(status: int) -> str:
    """Return explicit policy evidence only for provider-confirmed auth errors."""
    if status in (401, 403):
        return "auth:http_status=%s" % status
    return "HTTP %s" % status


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
# after `staleMaxSeconds` so a flag can never be stuck on forever.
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
# absent: it is handled earlier and a 401/403/429 IS a statement about the
# account. ValueError is absent too — malformed JSON means we were answered.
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


_CLAUDE_TOKEN_EMAIL_CACHE: Dict[str, Tuple[float, str]] = {}


def _claude_token_email(token: str, now: float = 0.0) -> Optional[str]:
    """Which account a token actually belongs to.

    The live credential store entry carries no email, and `activeAccountNumber` can go
    stale (a known ~/.claude.json drift). Attributing one account's usage to
    another slot would be worse than having no reading at all, so the live
    token is only trusted once the provider confirms whose it is.
    """
    # Cached by token: /oauth/profile is a SECOND network call on every refresh,
    # and a transient 429 there used to make the identity check fail, drop the
    # live credential, and blind the active account — which then triggered the
    # fail-safe. A verified token's owner cannot change, so caching it removes
    # Historical context removed
    cached = _CLAUDE_TOKEN_EMAIL_CACHE.get(token)
    if cached and now - cached[0] <= 3600.0:
        return cached[1]
    request = urllib.request.Request(
        "https://api.anthropic.com/api/oauth/profile",
        headers={
            "Authorization": "Bearer %s" % token,
            "anthropic-beta": CLAUDE_OAUTH_BETA,
            "User-Agent": "subswitch/1.0",
        },
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        data = json.loads(response.read().decode())
    if not isinstance(data, dict):
        return None
    account = data.get("account")
    if not isinstance(account, dict):
        return None
    email = account.get("email")
    if not email:
        return None
    _CLAUDE_TOKEN_EMAIL_CACHE[token] = (now, str(email))
    return str(email)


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


def _claude_plan_verdict(token: str) -> Tuple[str, Dict[str, Any]]:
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
    with urllib.request.urlopen(request, timeout=10) as response:
        data = json.loads(response.read().decode())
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


def _codex_plan_verdict(home: str, now: float) -> Tuple[str, Dict[str, Any]]:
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
    auth_path = Path(home) / "auth.json"
    try:
        payload = load_private_json(auth_path)
        tokens = (payload.get("tokens") or {}) if isinstance(payload, dict) else {}
    except (OSError, ValueError, TypeError):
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

    def _alert(message: str, key: str, rotation: bool = False, whatsapp: bool = True) -> None:
        # Honour the global notify switch; the collectors previously called
        # notify() unconditionally.
        if not notifications_enabled:
            return
        try:
            notify(message, key, state, now, log, rotation=rotation, whatsapp=whatsapp)
        except Exception:  # noqa: BLE001 - an alert must never break a tick
            log.write("plan alert failed for %s" % label, "WARN")
    entry = store.setdefault(cache_key, {})
    # Stagger per account: every verdict was written in the same tick, so all
    # TTLs expired in the same tick too — up to 6 sequential 10s profile calls
    # landing on one tick that also makes switching decisions. This repo already
    # removed retired provider from the hot path for exactly that reason.
    spread = _PLAN_TTL_SECONDS * (
        int(hashlib.sha256(cache_key.encode()).hexdigest()[:8], 16) % 1000
    ) / 1000.0
    if entry.get("verdict") and now - float(entry.get("at", 0.0)) < _PLAN_TTL_SECONDS + spread:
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
        entry.setdefault("unreadable_since", now)
        entry["retry_after"] = now + _PLAN_RETRY_SECONDS
        since = float(entry["unreadable_since"])
        # Own dedupe clock: _PLAN_RETRY_SECONDS (1800) equals notify()'s
        # non-rotation window, so tick granularity made every retry land just
        # outside it — 289 notifications per week per account.
        last_alert = float(entry.get("unreadable_alert_at", 0.0))
        if now - since >= _PLAN_UNREADABLE_ALERT and now - last_alert >= _PLAN_UNREADABLE_ALERT:
            entry["unreadable_alert_at"] = now
            _alert(
                "%s plan tier unreadable for %.0fh — the downgrade guard is not "
                "protecting it." % (label, (now - since) / 3600.0),
                "plan-unreadable:%s" % cache_key,
            )
        log.write("plan check failed for %s: %s" % (label, error), "WARN")
        previous = str(entry.get("verdict") or PLAN_USABLE)
        # An exclusion nobody can re-verify must not become permanent: repeated
        # failures would otherwise renew the backoff forever while holding a
        # possibly-obsolete downgrade, locking a paid account out for good.
        if previous == PLAN_DOWNGRADED and now - since >= _PLAN_STALE_EXCLUSION:
            _alert(
                "%s was excluded as downgraded but has been unverifiable for a "
                "day — releasing it back into rotation." % label,
                "plan-exclusion-released:%s" % cache_key, rotation=True,
            )
            log.write("plan exclusion RELEASED for %s (unverifiable %.0fh)"
                      % (label, (now - since) / 3600.0), "WARN")
            entry["verdict"] = PLAN_USABLE
            return PLAN_USABLE
        return previous   # fail OPEN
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
            _alert("%s exclusion was never re-confirmed in 24h — releasing it "
                   "back into rotation." % label,
                   "plan-exclusion-released:%s" % cache_key, rotation=True)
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
        _alert(
            "%s is no longer on a paid plan — excluded from rotation." % label,
            "plan-downgraded:%s" % cache_key, rotation=True,
        )
        log.write("PLAN DOWNGRADED %s — excluding from rotation %s"
                  % (label, json.dumps(fields, default=str)), "WARN")
    elif verdict == PLAN_USABLE and previous == PLAN_DOWNGRADED:
        _alert("%s is on a paid plan again — back in rotation." % label,
               "plan-restored:%s" % cache_key, rotation=True)
    return verdict


def _claude_direct_windows(token: str) -> Tuple[Window, ...]:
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
    with urllib.request.urlopen(request, timeout=10) as response:
        data = json.loads(response.read().decode())
    if not isinstance(data, dict):
        return tuple()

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

    # Reject an incomplete read: without the session window we cannot tell a
    # session-blocked account from a healthy one.
    if five is None:
        return tuple()
    windows = [five]
    if weekly is not None:
        windows.append(weekly)
    windows.extend(scoped)
    return tuple(windows)


def scan_invisible_claude_accounts(
    config: Dict[str, Any], state: Dict[str, Any], snapshot: ProviderSnapshot,
    now: float, log: Log, notifications_enabled: bool = True,
) -> None:
    """Alert when a Claude account stays unusable despite the direct fallback.

    The fallback recovers the observed cswap-cache glitch, but if some FUTURE
    failure mode ever escapes it (endpoint down, token expired past refresh,
    credential store locked), a good account must never sit invisible to rotation
    SILENTLY. This surfaces any account that is unavailable for longer than a
    threshold, and clears the moment it recovers.
    """
    if not config.get("invisibleAccountNotify", True):
        return
    tracked = state["claudeInvisible"]
    threshold = float(config.get("invisibleThresholdSeconds", 300))
    # A transport outage gets a LONGER fuse than a broken account. Most blips
    # clear on their own — the 2026-08-14 outage ran 18 minutes and shorter ones
    # are the norm — and an alert whose only honest instruction is "wait" costs
    # more attention than it saves.
    network_threshold = float(config.get("networkIncidentThresholdSeconds", 600))
    stale_max = _cfg_num(config, "staleMaxSeconds", 900)
    identities = state.get("claudeIdentities", {})
    present = set()
    invisible_slots = []
    for account in snapshot.accounts:
        slot = account.account_id
        present.add(slot)
        # "Invisible" mirrors the policy's UNKNOWN test — an account is unusable
        # for rotation if it errored, has no windows, OR its data is stale — not
        # only when cswap set an explicit error.
        invisible = (
            account.error is not None
            or not account.windows
            or account.observed_at is None
            or (now - account.observed_at) > stale_max
        )
        if invisible:
            invisible_slots.append(slot)
            if not isinstance(tracked.get(slot), dict):
                tracked[slot] = {"since": now}
        else:
            tracked.pop(slot, None)  # recovered → allow a future alert
    # Prune only against a snapshot that actually listed accounts. `collect_claude`
    # returns an EMPTY snapshot when cswap exits non-zero or emits invalid JSON, and
    # treating that as "every account is gone" silently reset every fuse — a dead
    # account could then never reach its threshold as long as cswap hiccupped
    # occasionally. Absence of evidence is not evidence of absence.
    if snapshot.accounts:
        for slot in list(tracked):
            if slot not in present:
                tracked.pop(slot, None)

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
            last_network_alert = state["notifications"].get("claude-network-unreachable")
            last_network_try = state["notifications"].get("claude-network-unreachable:tried")
            if (
                notifications_enabled
                and (last_network_alert is None
                     or now - float(last_network_alert) >= ALERT_REALERT_SECONDS)
                and (last_network_try is None
                     or now - float(last_network_try) >= UNDELIVERED_RETRY_SECONDS)
            ):
                state["notifications"]["claude-network-unreachable:tried"] = now
                notify(message, "claude-network-unreachable", state, now, log,
                       whatsapp=True)

    for slot in invisible_slots:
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
        # RE-ALERT, do not latch. A dead login needs a human, and one message
        # that scrolls away is not a reminder — three separate losses this month
        # were all "detected, announced once, then forgotten".
        if record.get("notified") and not record.get("notifiedAt"):
            record["notifiedAt"] = now   # migrate the old boolean latch
            continue
        last_alert = record.get("notifiedAt")
        if last_alert is not None and now - float(last_alert) < ALERT_REALERT_SECONDS:
            continue
        last_try = record.get("attemptedAt")
        if last_try is not None and now - float(last_try) < UNDELIVERED_RETRY_SECONDS:
            continue
        email = (identities.get(slot) or {}).get("email") or slot
        minutes = int((now - float(record["since"])) / 60)
        message = (
            "Claude account %s (%s) has been unavailable for %d min despite the "
            "direct fallback — it cannot be used for rotation. Check it." % (slot, email, minutes)
        )
        log.write("INVISIBLE CLAUDE ACCOUNT: %s" % message, "WARN")
        record["attemptedAt"] = now
        if not notifications_enabled or notify(
            message, "claude-invisible:%s" % slot, state, now, log, whatsapp=True
        ):
            record["notifiedAt"] = now


def collect_claude(
    config: Dict[str, Any],
    now: float,
    log: Log,
    state: Optional[Dict[str, Any]] = None,
) -> ProviderSnapshot:
    # Expire only: entries are cleared by positive evidence (see below), not by
    # the passage of one tick. This bound stops a flag surviving indefinitely for
    # an account that is never fetched again.
    if state is not None and not _CLAUDE_UNREACHABLE:
        _load_unreachable(state)
    _expire_unreachable(now, _cfg_num(config, "staleMaxSeconds", 900))
    code, stdout, stderr = run_command(["cswap", "list", "--json"])
    if code != 0:
        log.write("Claude collection failed rc=%s error=%s" % (code, stderr.strip()), "WARN")
        return ProviderSnapshot(provider="claude", active_account_id="", accounts=tuple())
    try:
        payload = json.loads(stdout)
    except ValueError as error:
        log.write("Claude collection returned invalid JSON: %s" % error, "WARN")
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
    if state is not None:
        guard_claude_identities(
            payload, state, now, log, bool(config.get("_notifyEnabled", True))
        )
    for raw in raw_accounts:
        if not isinstance(raw, dict):
            continue
        identifier = str(raw.get("number"))
        status = raw.get("usageStatus")
        age = number(raw.get("usageAgeSeconds"))
        error = None if status == "ok" else "usageStatus=%s" % status
        probe_error = error
        probe_succeeded_at = None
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
        stale_max = _cfg_num(config, "staleMaxSeconds", 900)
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
        if (error is not None or stale) and config.get("directFallback", True):
            email = raw.get("email") or raw.get("emailAddress") or ""
            reason = status if error is not None else "stale %.0fs" % (age or 0.0)
            if probe_error is None:
                probe_error = reason
            # Cache is keyed by (slot, email): a slot reassigned to a different
            # account never serves the prior account's cached usage.
            cache_key = "%s|%s" % (identifier, email)
            cached = _CLAUDE_DIRECT_CACHE.get(cache_key) or {}
            min_interval = _cfg_num(config, "directMinIntervalSeconds", 180)
            cache_windows = cached.get("windows")
            cache_at = float(cached.get("at", 0.0))
            cache_valid = cache_windows and (
                (now - cache_at) <= stale_max
                or _policy_actionable_windows(cache_windows, config)
            )
            if now < float(cached.get("backoff_until", 0.0)):
                probe_error = cached.get("last_probe_error") or probe_error
            fetched = False
            # Fetch only when the cache is not recent AND we're not backed off.
            if (now - cache_at) >= min_interval and now >= float(cached.get("backoff_until", 0.0)):
                try:
                    token = _claude_home_access_token(config, identifier, now)
                    # On Linux the slot's live credential is the access token in
                    # that slot's private .credentials.json.  Before attributing
                    # usage to the active slot, confirm that the provider says
                    # the token belongs to the account cswap listed there.  A
                    # 401/403 from this ownership probe is actionable credential
                    # evidence and must reach policy as probe_error.
                    if token and identifier == active_id:
                        try:
                            owner = _claude_token_email(token, now)
                        except urllib.error.HTTPError as identity_http_error:
                            owner = None
                            token = None
                            probe_error = _http_probe_error(identity_http_error.code)
                            cache = _CLAUDE_DIRECT_CACHE.setdefault(cache_key, {})
                            backoff = 600.0 if identity_http_error.code == 429 else 120.0
                            cache["backoff_until"] = now + backoff
                            cache["last_probe_error"] = probe_error
                            _clear_unreachable(identifier)
                            log.write(
                                "Claude credential identity check HTTP %s for account %s"
                                % (identity_http_error.code, identifier), "WARN"
                            )
                        except Exception as identity_error:  # noqa: BLE001 - probe must never be fatal
                            owner = None
                            token = None
                            probe_error = "transport: %s" % identity_error
                            cache = _CLAUDE_DIRECT_CACHE.setdefault(cache_key, {})
                            cache["backoff_until"] = now + 120.0
                            cache["last_probe_error"] = probe_error
                            _mark_unreachable(identifier, identity_error, now)
                            log.write(
                                "Claude credential identity check failed for account %s: %s"
                                % (identifier, identity_error), "WARN"
                            )
                        else:
                            if owner and email and owner.lower() == str(email).lower():
                                _clear_unreachable(identifier)
                            else:
                                token = None
                                if owner:
                                    log.write(
                                        "Claude credential belongs to %s, not slot %s (%s) — "
                                        "refusing to attribute usage"
                                        % (owner, identifier, email), "WARN"
                                    )
                    if not token:
                        # Previously a SILENT dead end: no token meant no fetch,
                        # no log, no backoff — the account simply went stale
                        # forever. Never let that be quiet again.
                        cache = _CLAUDE_DIRECT_CACHE.setdefault(cache_key, {})
                        cache["backoff_until"] = max(
                            float(cache.get("backoff_until", 0.0)), now + 120.0
                        )
                        cache["last_probe_error"] = probe_error or "no usable token"
                        probe_error = probe_error or "no usable token"
                        log.write(
                            "Claude direct fallback has NO usable token for account %s (%s) — "
                            "cannot refresh; account will go stale" % (identifier, email), "WARN"
                        )
                    if token:
                        fallback = _claude_direct_windows(token)
                        if fallback:
                            windows = list(fallback)
                            error = None
                            probe_error = None
                            observed_at = now
                            probe_succeeded_at = now
                            _CLAUDE_DIRECT_CACHE[cache_key] = {"at": now, "windows": fallback}
                            fetched = True
                            _clear_unreachable(identifier)
                            log.write(
                                "Claude direct fallback refreshed account %s (%s) from '%s'"
                                % (identifier, email, reason), "WARN"
                            )
                        else:
                            # Valid JSON but incomplete (e.g. missing 5h) — back
                            # off rather than hammer the endpoint every tick.
                            cache = _CLAUDE_DIRECT_CACHE.setdefault(cache_key, {})
                            cache["backoff_until"] = now + 300.0
                            cache["last_probe_error"] = "incomplete response"
                            probe_error = "incomplete response"
                            log.write("Claude direct fallback incomplete for account %s — backing off"
                                      % identifier, "WARN")
                except urllib.error.HTTPError as http_error:
                    backoff = 600.0 if http_error.code == 429 else 120.0
                    probe_error = _http_probe_error(http_error.code)
                    cache = _CLAUDE_DIRECT_CACHE.setdefault(cache_key, {})
                    cache["backoff_until"] = now + backoff
                    cache["last_probe_error"] = probe_error
                    # We were ANSWERED — whatever else is wrong, the network works.
                    _clear_unreachable(identifier)
                    log.write("Claude direct fallback HTTP %s for account %s — backing off %ss"
                              % (http_error.code, identifier, int(backoff)), "WARN")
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
                    probe_error = "transport: %s" % fallback_error
                    cache = _CLAUDE_DIRECT_CACHE.setdefault(cache_key, {})
                    cache["backoff_until"] = now + 120.0
                    cache["last_probe_error"] = probe_error
                    _mark_unreachable(identifier, fallback_error, now)
                    log.write("Claude direct fallback failed for account %s: %s"
                              % (identifier, fallback_error), "WARN")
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
        # cswap itself produced fresh, usable data for this account, so the
        # network demonstrably works for it — retire any stale transport flag
        # even when the fallback never ran this pass.
        if error is None and windows and now - observed_at <= stale_max:
            _clear_unreachable(identifier)
        # PLAN GATE — a lapsed subscription becomes FREE tier with a fresh, tiny
        # window, so "0% used" would make it the most attractive target in the
        # fleet. Only a CONFIRMED capability loss acts; a cancellation that has
        # not yet lapsed is still paid-for capacity and must keep working.
        if windows and config.get("planGuard", True):
            plan_state = state if state is not None else {"notifications": {}}
            # `email` is scoped to the fallback block above; read it from the
            # account record so the gate works on every path.
            plan_email = str(raw.get("email") or raw.get("emailAddress") or "")

            def _read_plan(slot=identifier, mail=plan_email):
                token = _claude_home_access_token(config, slot, now)
                if not token:
                    raise RuntimeError("no usable token for plan check")
                return _claude_plan_verdict(token)

            if _plan_gate(
                "claude|%s|%s" % (identifier, plan_email), "Claude %s (%s)" % (identifier, plan_email),
                _read_plan, plan_state, now, log, bool(config.get("planGuard", True)),
                bool(config.get("_notifyEnabled", True)),
            ) == PLAN_DOWNGRADED:
                # Universal (NOT scoped:) so `fully_blocked` fires: never chosen
                # as a target, and force-evicted if it is the active account.
                windows = list(windows) + [Window("plan-downgraded", 100.0, WindowKind.WEEKLY, None)]

        accounts.append(
            AccountSnapshot(
                account_id=identifier,
                windows=tuple(windows),
                observed_at=observed_at,
                error=error,
                probe_error=probe_error,
                probe_succeeded_at=probe_succeeded_at,
            )
        )
    return ProviderSnapshot(provider="claude", active_account_id=active_id or "", accounts=tuple(accounts))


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


def codex_home_identity(home: str) -> Optional[Dict[str, str]]:
    """Read the account identity a codex home is logged into (no network).

    Returns None when the home has no parseable auth.json.
    """
    try:
        data = load_private_json(Path(home) / "auth.json")
    except (OSError, ValueError):
        return None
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
            if notifications_enabled:
                notify(message, "codex-identity:%s:%s" % (home, identity["accountId"]), state, now, log)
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
        if notifications_enabled:
            notify(
                "codex homes %s and %s are the SAME account (%s) — %s excluded from rotation. "
                "This is the token-revoking case: stop processes on %s and re-login it "
                "explicitly with bin/codex-relogin.sh." % (keep, drop, email, drop, drop),
                "codex-duplicate:%s:%s" % (drop, account_id),
                state,
                now,
                log,
            )

    return excluded


def _codex_direct_observation(home: str) -> Tuple[Tuple[Window, ...], Optional[bool]]:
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
    auth_path = Path(home) / "auth.json"
    try:
        payload = load_private_json(auth_path)
        tokens = (payload.get("tokens") or {}) if isinstance(payload, dict) else {}
    except (OSError, ValueError, TypeError):
        return tuple(), None
    token = tokens.get("access_token")
    if not token:
        return tuple(), None
    request = urllib.request.Request(
        CODEX_USAGE_URL,
        headers={
            "Authorization": "Bearer %s" % token,
            "ChatGPT-Account-ID": tokens.get("account_id") or "",
            "User-Agent": "subswitch/1.0",
        },
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        data = json.loads(response.read().decode())
    if not isinstance(data, dict):
        return tuple(), None
    rate_limit = data.get("rate_limit")
    if not isinstance(rate_limit, dict):
        return tuple(), None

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
        return tuple(), allowed
    # Codex's meaningful window is the weekly one. A response carrying only a
    # short window would otherwise present as a known, healthy account with
    # weekly=None — an incomplete reading dressed up as good news. Unknown is
    # the honest answer; the daemon never treats unknown as spare capacity.
    if not any(w.kind is WindowKind.WEEKLY for w in windows):
        return tuple(), allowed
    return tuple(windows), allowed


def _codex_direct_windows(home: str) -> Tuple[Window, ...]:
    """Compatibility wrapper for callers/tests that need only usage windows."""
    return _codex_direct_observation(home)[0]


def collect_codex(
    config: Dict[str, Any],
    state: Dict[str, Any],
    now: float,
    log: Log,
    excluded: Optional[Dict[str, str]] = None,
) -> ProviderSnapshot:
    expanded_homes = resolve_codex_homes(config)  # deduped: never poll an alias twice
    active_id = codex_active_home(expanded_homes) if expanded_homes else None
    accounts: List[AccountSnapshot] = []
    backoffs = state["codexBackoff"]
    for home in expanded_homes:
        auth_path = Path(home) / "auth.json"
        if not auth_path.is_file():
            backoffs.pop(home, None)
            continue
        if excluded and home in excluded:
            backoffs.pop(home, None)
            accounts.append(
                AccountSnapshot(home, tuple(), None, excluded[home])
            )
            continue
        backoff = backoffs.get(home, {})
        if float(backoff.get("nextAttemptAt", 0)) > now:
            last_error = str(backoff.get("lastError") or "collector backoff active")
            accounts.append(
                AccountSnapshot(home, tuple(), None, last_error, probe_error=last_error)
            )
            continue
        windows: List[Window] = []
        error = None

        # The direct per-home adapter is the only quota source. It reads an
        # access token only and never invokes a credential-owning CLI.
        direct_windows: Tuple[Window, ...] = tuple()
        direct_allowed: Optional[bool] = None
        direct_attempted = True
        direct_failure: Optional[str] = None
        direct_auth_failure = False
        try:
            direct_windows, direct_allowed = _codex_direct_observation(home)
        except Exception as direct_error:  # noqa: BLE001 - never fatal
            if isinstance(direct_error, urllib.error.HTTPError):
                direct_failure = _http_probe_error(direct_error.code)
                direct_auth_failure = direct_error.code in (401, 403)
            else:
                direct_failure = str(direct_error)
            log.write(
                "Codex direct usage failed home=%s error=%s" % (home, direct_error),
                "WARN",
            )

        # The per-home token read wins outright: retired provider's numbers are not
        # per-account and must never override it (nor mark it failed).
        if direct_windows:
            windows = list(direct_windows)
            error = None
        elif direct_attempted:
            # Historical context removed
            # from a different process or credential home.
            windows = []
            # Keep the REAL cause on the account. Collapsing every direct-read
            # failure into one generic sentence is why the dead-auth matcher
            # never fired for .codex-3: it looks for provider phrasing that only
            # ever appears in the underlying error, and that error was thrown
            # away here. 851 log lines, zero alerts, 11 days dead.
            error = error or (
                direct_failure if direct_auth_failure else
                "direct per-account usage unavailable: %s" % direct_failure
                if direct_failure else "direct per-account usage unavailable"
            )

        if error or not windows:
            failures = int(backoff.get("failures", 0)) + 1
            delay = min(900, 60 * (2 ** min(failures - 1, 4)))
            backoffs[home] = {
                "failures": failures,
                "nextAttemptAt": now + delay,
                "lastError": error or "no known policy windows",
            }
            log.write("Codex collection failed home=%s retry=%ss error=%s" % (home, delay, error), "WARN")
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
                    lambda h=home: _codex_plan_verdict(h, now),
                    plan_state, now, log, bool(config.get("planGuard", True)),
                    bool(config.get("_notifyEnabled", True)),
                ) == PLAN_DOWNGRADED:
                    windows = list(windows) + [
                        Window("plan-downgraded", 100.0, WindowKind.WEEKLY, None)
                    ]
            accounts.append(
                AccountSnapshot(
                    home, tuple(windows), now, None, probe_succeeded_at=now,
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


def policy_config(raw: Any) -> PolicyConfig:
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
        stale_max_seconds=_cfg_num(raw, "staleMaxSeconds", 900),
        rideable_five_hour_pct=_cfg_num(raw, "rideableFiveHourPct", 75),
        require_five_hour=bool(raw.get("requireFiveHour", True)),
        session_pressure_switch=bool(raw.get("sessionPressureSwitch", True)),
        session_pressure_margin=_cfg_num(raw, "sessionPressureMargin", 20),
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


def notify(
    message: str,
    key: str,
    state: Dict[str, Any],
    now: float,
    log: Log,
    rotation: bool = False,
    whatsapp: bool = False,
) -> bool:
    """Log an alert and optionally hand it to one configured Linux command.

    ``SUBSWITCH_ALERT_COMMAND`` is deliberately opt-in; journald/file logging
    is the portable default. ``whatsapp`` remains a compatibility argument but
    has no provider-specific side effect.
    """
    previous = float(state["notifications"].get(key, 0))
    if not rotation and now - previous < 1800:
        return False
    if _ALERT_BUDGET["remaining"] <= 0:
        # Budget spent this tick. Reported as NOT delivered so the caller's clock
        # does not advance and the alert simply goes out next tick.
        log.write("alert budget spent this tick; deferring %s" % key, "WARN")
        return False
    _ALERT_BUDGET["remaining"] -= 1
    del whatsapp
    command = os.environ.get("SUBSWITCH_ALERT_COMMAND", "").strip()
    delivered = True
    if command:
        try:
            code, _, stderr = run_command(shlex.split(command) + [message], timeout=30)
            delivered = code == 0
            if not delivered:
                log.write("notification command failed key=%s error=%s" % (key, stderr.strip()), "WARN")
        except ValueError as error:
            delivered = False
            log.write("notification command invalid key=%s error=%s" % (key, error), "WARN")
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


def acquire_control_lock():
    """Take the machine-local lock shared by the daemon and control clients."""
    CONTROL_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    handle = CONTROL_LOCK_PATH.open("a+", encoding="utf-8")
    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
    return handle


def release_control_lock(handle: Any) -> None:
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()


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


def _persisted_codex_snapshot(state: Dict[str, Any], active: str) -> ProviderSnapshot:
    raw = (state.get("snapshots") or {}).get("codex") or {}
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
                        WindowKind(str(item["kind"])),
                        float(item["resets_at"])
                        if isinstance(item.get("resets_at"), (int, float)) else None,
                    )
                )
            except (KeyError, TypeError, ValueError):
                continue
        observed_at = entry.get("observed_at")
        succeeded_at = entry.get("probe_succeeded_at")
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
                probe_allowed=entry.get("probe_allowed")
                if isinstance(entry.get("probe_allowed"), bool) else None,
            )
        )
    return ProviderSnapshot("codex", active, tuple(accounts))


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


def _valid_codex_control_home(
    home: Optional[str],
    config: Dict[str, Any],
    state: Dict[str, Any],
    exclusions: Dict[str, str],
) -> bool:
    homes = resolve_codex_homes(config)
    if home is None or home not in homes or home in exclusions:
        return False
    try:
        info = os.stat(home, follow_symlinks=False)
    except OSError:
        return False
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != 0o700
    ):
        return False
    if codex_home_identity(home) is None:
        return False
    exhausted = policy_state(state["providers"].get("codex", {})).exhausted
    return home not in exhausted


def _write_control_state(state: Dict[str, Any]) -> None:
    atomic_write(STATE_PATH, json.dumps(state, indent=2, sort_keys=True) + "\n")


def _control_result(status: str, reason: str, code: int) -> int:
    print(json.dumps({"status": status, "reason": reason}, separators=(",", ":")))
    return code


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
        config_value = policy_config(codex_config)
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


def control_codex_home() -> int:
    handle = acquire_control_lock()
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
        if not _valid_codex_control_home(home, codex_config, state, exclusions):
            return _control_result("refused", "invalid-active-home", 1)
        snapshot = _persisted_codex_snapshot(state, home or "")
        config_value = policy_config(codex_config)
        provider_state = policy_state(state["providers"].get("codex", {}))
        result = evaluate(snapshot, provider_state, config_value, now)
        selected = select_codex_target(
            snapshot,
            result.accounts,
            result.next_state,
            config_value,
            now,
            preferred=home,
            include_active=True,
        )
        if selected is None or selected.account_id != home:
            return _control_result("refused", "no-fresh-healthy-home", 1)
        print(home)
        return 0
    finally:
        release_control_lock(handle)


def _latch_reset_at(snapshot: ProviderSnapshot, home: str) -> Optional[float]:
    resets = [
        float(window.resets_at)
        for account in snapshot.accounts if account.account_id == home
        for window in account.windows
        if window.resets_at is not None and not window.name.startswith("scoped:")
    ]
    return min(resets) if resets else None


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
        latch: Dict[str, Any] = {"observedAt": now, "reason": "usage-limit"}
        reset_at = _latch_reset_at(snapshot, reported)
        if reset_at is not None:
            latch["resetAt"] = reset_at
        provider_state = policy_state(state["providers"].get("codex", {}))
        provider_state = dataclasses.replace(
            provider_state,
            exhausted={**provider_state.exhausted, reported: latch},
        )
        apply_result_state(state, "codex", provider_state)

        exclusions = _codex_control_exclusions(codex_config, state, homes, now)
        if current != reported:
            _write_control_state(state)
            if not _valid_codex_control_home(
                current, codex_config, state, exclusions
            ):
                return _control_result("refused", "invalid-active-home", 1)
            print(current)
            return 0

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
            active_account_id=current or "",
            accounts=filtered,
            hard_limit_observed=True,
        )
        result = evaluate(snapshot, provider_state, policy_config(codex_config), now)
        apply_result_state(state, "codex", result.next_state)
        selected = select_codex_target(
            snapshot,
            result.accounts,
            result.next_state,
            policy_config(codex_config),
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


def execute_switch(decision: Decision, enforce: bool, log: Log) -> bool:
    provider = decision_attr(decision, "provider")
    target = str(decision_attr(decision, "to_account_id"))
    prefix = "" if enforce else "DRY-RUN "
    log.write("%sswitch provider=%s target=%s reason=%s" % (prefix, provider, target, decision.reason))
    if not enforce:
        return False
    if provider == "claude":
        code, stdout, stderr = run_command(["cswap", "switch", target, "--json"])
        if code != 0:
            log.write("Claude switch deferred until next tick rc=%s error=%s" % (code, stderr.strip()), "WARN")
            return False
        log.write("Claude switch completed payload=%s" % stdout.strip())
        return True
    if provider == "codex":
        log.write(
            "Codex switch refused outside select_codex_target target=%s" % target,
            "ERROR",
        )
        return False
    log.write("unknown switch provider=%s" % provider, "ERROR")
    return False


def pane_message_offset(capture: str, history_size: int) -> Optional[str]:
    lines = capture.splitlines()
    matching = [index for index, line in enumerate(lines) if is_usage_limit_line(line)]
    if not matching:
        return None
    # -S -40 begins at roughly history_size-40. Combining that origin with
    # the captured line index stays stable as the same history line scrolls.
    absolute_line = max(0, history_size - 40) + matching[-1]
    return hashlib.sha256(str(absolute_line).encode("ascii")).hexdigest()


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
    # Only phrases that specifically mean the refresh token is permanently dead.
    # A bare 401/"unauthorized"/"revoked" can be a transient or endpoint-scope
    # error, so those are left to the collector's backoff, not flagged as dead.
    r"token[_ ]?invalidated|has been invalidated|refresh token was revoked"
    r"|refresh token .*revoked|sign(?:ing)? in again|log out and sign in",
    re.IGNORECASE,
)

# Errors that COULD be a dead login but are individually ambiguous — any one of
# them may be a transient blip, so they only count once they persist.
AUTH_SHAPED_RE = re.compile(
    r"\b401\b|unauthorized|invalid[_ ]grant|revoked|forbidden|\b403\b",
    re.IGNORECASE,
)
DEAD_AUTH_MIN_FAILURES = 4


def scan_unlanded_switches(
    config: Dict[str, Any],
    state: Dict[str, Any],
    snapshots: Dict[str, ProviderSnapshot],
    now: float,
    log: Log,
    notifications_enabled: bool = True,
) -> None:
    """Alert when a decided switch never actually lands.

    `execute_switch` reports the EXECUTOR's exit code, not the outcome. `cswap
    switch` can exit 0 without moving — a busy slot, a credential store refusal, an error
    carried in the JSON payload nobody parses — and the only signal is a log line
    and a banner both reading "switched 1 -> 2". Measured over 12 simulated
    hours: 720 attempts, 720 success notices, zero warnings, and the active
    account never moved. Rotation dead, every indicator claiming the opposite.

    So the check is the obvious one nobody was doing: compare the account the
    fleet is ON against the one we asked for, on the following tick. Three
    consecutive misses is a real failure, not a race — the pointer and cswap both
    apply well inside one poll.
    """
    if not config.get("unlandedSwitchNotify", True):
        return
    pending = state.setdefault("pendingSwitch", {})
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
            continue
        # B-3: expire a request nobody can judge any more — a provider disabled
        # mid-flight left an entry that later judged an ancient target against
        # today's active account and fired a false alert.
        if now - float(entry.get("at") or now) > _cfg_num(config, "staleMaxSeconds", 900):
            pending.pop(provider, None)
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
        last_try = entry.get("attemptedAt")
        if last_try is not None and now - float(last_try) < UNDELIVERED_RETRY_SECONDS:
            continue
        last_alert = entry.get("notifiedAt")
        if last_alert is not None and now - float(last_alert) < ALERT_REALERT_SECONDS:
            continue
        message = (
            "%s SWITCH IS NOT LANDING — asked for %s %d times, still on %s. "
            "Rotation has stopped; the success messages are wrong."
            % (provider, target, misses, snapshot.active_account_id)
        )
        log.write("UNLANDED SWITCH: %s" % message, "ERROR")
        entry["attemptedAt"] = now
        if not notifications_enabled or notify(
            message, "unlanded-switch:%s" % provider, state, now, log, whatsapp=True
        ):
            entry["notifiedAt"] = now


def scan_unusable_claude_fleet(
    config: Dict[str, Any],
    state: Dict[str, Any],
    snapshot: ProviderSnapshot,
    now: float,
    log: Log,
    notifications_enabled: bool = True,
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
    stale_max = _cfg_num(config, "staleMaxSeconds", 900)
    tracked = state.setdefault("claudeFleetUnusable", {})

    usable = [
        account for account in snapshot.accounts
        if account.error is None
        and account.windows
        and account.observed_at is not None
        and now - account.observed_at <= stale_max
    ]
    if usable:
        tracked.clear()
        return

    since = float(tracked.get("since") or now)
    tracked["since"] = since
    if now - since < threshold:
        return
    last_alert, last_try = tracked.get("notifiedAt"), tracked.get("attemptedAt")
    if last_alert is not None and now - float(last_alert) < ALERT_REALERT_SECONDS:
        return
    if last_try is not None and now - float(last_try) < UNDELIVERED_RETRY_SECONDS:
        return

    if not snapshot.accounts:
        detail = "cswap returned no accounts at all — check `cswap list`"
    else:
        detail = "; ".join(sorted({(a.error or "no usage reading") for a in snapshot.accounts}))
    message = (
        "NO USABLE CLAUDE ACCOUNT for %d min — rotation has stopped. %s"
        % (int((now - since) / 60), detail[:160])
    )
    log.write("UNUSABLE CLAUDE FLEET: %s" % message, "WARN")
    tracked["attemptedAt"] = now
    if not notifications_enabled or notify(
        message, "claude-fleet-unusable", state, now, log, whatsapp=True
    ):
        tracked["notifiedAt"] = now


def scan_unusable_codex_fleet(
    config: Dict[str, Any],
    state: Dict[str, Any],
    snapshot: ProviderSnapshot,
    now: float,
    log: Log,
    notifications_enabled: bool = True,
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
    if not config.get("unusableFleetNotify", True):
        return
    threshold = _cfg_num(config, "invisibleThresholdSeconds", 300)
    stale_max = _cfg_num(config, "staleMaxSeconds", 900)
    tracked = state.setdefault("codexUnusable", {})

    usable = [
        account for account in snapshot.accounts
        if account.error is None
        and account.windows
        and account.observed_at is not None
        and now - account.observed_at <= stale_max
    ]
    configured = len(resolve_codex_homes(config))
    if usable or (not snapshot.accounts and not configured):
        tracked.clear()          # recovered, or nothing configured to judge
        return

    since = float(tracked.get("since") or now)
    tracked["since"] = since
    if now - since < threshold:
        return
    last_alert, last_try = tracked.get("notifiedAt"), tracked.get("attemptedAt")
    if last_alert is not None and now - float(last_alert) < ALERT_REALERT_SECONDS:
        return
    if last_try is not None and now - float(last_try) < UNDELIVERED_RETRY_SECONDS:
        return

    reasons = sorted({(a.error or "no usage reading") for a in snapshot.accounts}) or [
        "no home produced a reading — check `codex.homeGlob`/`codex.homes`"
    ]
    message = (
        "NO USABLE CODEX ACCOUNT for %d min — rotation has stopped. %s"
        % (int((now - since) / 60), "; ".join(reasons)[:160])
    )
    log.write("UNUSABLE CODEX FLEET: %s" % message, "WARN")
    tracked["attemptedAt"] = now
    if not notifications_enabled or notify(
        message, "codex-fleet-unusable", state, now, log, whatsapp=True
    ):
        tracked["notifiedAt"] = now


def scan_dead_codex_auth(
    config: Dict[str, Any],
    state: Dict[str, Any],
    snapshot: ProviderSnapshot,
    now: float,
    log: Log,
    notifications_enabled: bool = True,
) -> None:
    """Notify the moment a codex home's login is dead, with the exact fix.

    A revoked/invalidated token never recovers on its own, so the collector's
    silent backoff would hide it for days (this is exactly how .codex and
    .codex-2 sat dead unnoticed). We re-notify every ALERT_REALERT_SECONDS
    until it is fixed and clear the marker when the home comes back. Transient
    network/timeout errors are ignored — only unambiguous auth failures fire.
    """
    if not config.get("deadAuthNotify", True):
        return
    tracked = state["deadAuth"]
    relogin = str(REPO_DIR / "bin" / "codex-relogin.sh")
    live_homes = set(resolve_codex_homes(config))
    backoffs = state.get("codexBackoff") or {}
    for account in snapshot.accounts:
        home = account.account_id
        error_text = account.error or ""
        dead = bool(account.error) and bool(DEAD_AUTH_RE.search(error_text))
        # PERSISTENCE, not phrasing. The phrase matcher above only ever sees the
        # provider's own wording, which this code path does not produce — the
        # usage read yields a bare `HTTP Error 401`, deliberately excluded as
        # possibly transient. So a permanently dead login produced no alert at
        # all for 11 days. An auth-shaped error that SURVIVES the exponential
        # backoff is not transient by definition: with delays of 60/120/240s,
        # Historical context removed
        # roughly seven minutes of real time.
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
            last_alert = tracked.get(home)
            if isinstance(last_alert, dict):
                sent, tried = last_alert.get("at"), last_alert.get("tried")
            else:
                sent, tried = last_alert, None      # legacy: a bare timestamp
            if sent is not None and now - float(sent) < ALERT_REALERT_SECONDS:
                continue
            if tried is not None and now - float(tried) < UNDELIVERED_RETRY_SECONDS:
                continue
            message = (
                "codex %s login is DEAD (%s). Fix: %s %s"
                % (os.path.basename(home), (account.error or "")[:60], relogin, home)
            )
            log.write("DEAD CODEX AUTH: %s" % message, "WARN")
            if not notifications_enabled or notify(
                message, "dead-auth:%s" % home, state, now, log, whatsapp=True
            ):
                tracked[home] = {"at": now, "tried": now}
            else:
                tracked[home] = {"at": sent, "tried": now}
        elif account.error is None and account.windows:
            # Home is healthy again — allow a future death to re-notify.
            tracked.pop(home, None)
    # Forget homes that no longer exist in config.
    for home in list(tracked):
        if home not in live_homes:
            tracked.pop(home, None)


ROLLOUT_ID_RE = re.compile(
    r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{12})\.jsonl$"
)


def _pane_process_tree(pane_pid: str) -> List[str]:
    """Read a bounded process tree through Linux's procfs."""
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


def pane_codex_session(pane_pid: str, now: float) -> Optional[str]:
    """Find a unique rollout using open files, then first-event timestamps."""
    for pid in _pane_process_tree(pane_pid):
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
    starts = [epoch for epoch in (_proc_start_epoch(pid, now) for pid in _pane_process_tree(pane_pid)) if epoch]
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


def scan_codex_panes(state: Dict[str, Any], now: float, log: Log) -> List[Dict[str, str]]:
    """Inspect tmux only; graphical surface integrations are intentionally absent."""
    code, stdout, stderr = run_command(
        ["tmux", "list-panes", "-a", "-F", "#{pane_id}\t#{pane_current_command}\t#{pane_pid}\t#{history_size}"], timeout=10
    )
    if code != 0:
        if any(item in stderr.lower() for item in ("no server running", "failed to connect", "error connecting")):
            state["panes"].clear()
        else:
            log.write("tmux pane scan skipped: %s" % stderr.strip(), "WARN")
        return []
    hits: List[Dict[str, str]] = []
    seen = set()
    for line in stdout.splitlines():
        pane, command, pid, _, = (line.split("\t", 3) + [""] * 4)[:4]
        if not pane or not command.startswith("codex"):
            continue
        seen.add(pane)
        capture_code, capture, _ = run_command(["tmux", "capture-pane", "-p", "-S", "-40", "-t", pane], timeout=10)
        if capture_code != 0 or not is_usage_limit_line(capture):
            continue
        fingerprint = hashlib.sha256(capture.encode()).hexdigest()
        pane_state = state["panes"].setdefault(pane, {})
        if pane_state.get("messageFingerprint") == fingerprint:
            continue
        pane_state["messageFingerprint"] = fingerprint
        hits.append({"pane": pane, "fingerprint": fingerprint, "sessionId": pane_codex_session(pid, now) or "", "home": _pane_codex_home(pid) or ""})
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


def _pane_codex_home(pane_pid: str) -> Optional[str]:
    """The CODEX_HOME the codex process inside a pane runs under (its account).

    A walled session's usage-limit message is that account's — not the current
    pointer's. Attributing the hit to its own home lets the tick avoid
    force-switching an unrelated, healthy active account.

    The actual codex CHILD is identified from ``/proc/<pid>/comm`` and only
    then is its NUL-delimited environment inspected. This avoids platform-
    specific ``ps`` parsing and avoids matching a shell ancestor merely because
    it inherited ``CODEX_HOME``.
    """
    for pid in _pane_process_tree(pane_pid):
        home = _proc_codex_home(pid)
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
    notifications_enabled: bool = True,
) -> None:
    """Warn once for each long-running TUI whose account is hard-walled."""

    tracked = state["walledPids"]
    live_pids = set()
    try:
        proc_entries = list(Path("/proc").iterdir())
    except OSError as error:
        log.write("Codex process scan skipped: %s" % error, "WARN")
        return
    for entry in proc_entries:
        if not entry.name.isdigit():
            continue
        if _proc_codex_home(entry.name) is not None:
            live_pids.add(entry.name)
    for pid in list(tracked):
        if pid not in live_pids:
            del tracked[pid]

    if not config.get("walledProcessNotify", True):
        return

    evaluations = {account.account_id: account for account in result.accounts}
    for pid in sorted(live_pids, key=int):
        if pid in tracked:
            continue
        try:
            command = (Path("/proc") / pid / "cmdline").read_bytes().replace(b"\0", b" ").decode(
                "utf-8", "replace"
            )
        except OSError as command_error:
            log.write(
                "Codex process inspect failed pid=%s error=%s"
                % (pid, command_error),
                "WARN",
            )
            continue
        if CODEX_EXEC_RE.search(command):
            continue
        home = _proc_codex_home(pid)
        if home is None:
            continue
        evaluation = evaluations.get(home)
        observed_hard_limit = snapshot.hard_limit_observed and home == snapshot.active_account_id
        if evaluation is None or not (evaluation.hard_limit or observed_hard_limit):
            continue
        start_epoch = _proc_start_epoch(pid, now)
        if start_epoch is None or now - start_epoch <= 300.0:
            continue
        message = (
            "codex session pid %s (home %s) is on a walled account — "
            "restart it on a fresh account"
        ) % (pid, home)
        tracked[pid] = now
        log.write("WALLED CODEX PROCESS: %s" % message, "WARN")
        if notifications_enabled:
            notify(message, "walled-process:%s" % pid, state, now, log)


def resume_panes(
    hits: Sequence[Dict[str, str]],
    target: Optional[str],
    config: Dict[str, Any],
    state: Dict[str, Any],
    now: float,
    enforce: bool,
    pointer_was_switched: bool,
    log: Log,
) -> None:
    watcher = config.get("watcher", {})
    if not watcher.get("autoResume", True) or target is None:
        if hits:
            log.write("Codex usage-limit pane hit but no healthy auto-resume target")
        return
    debounce = float(watcher.get("debounceSeconds", 600))
    for hit in hits:
        pane = hit["pane"]
        transport = "tmux"
        subject = pane
        fingerprint = hit["fingerprint"]
        pane_state = state["panes"].setdefault(pane, {})
        too_recent = now - float(pane_state.get("lastResumeAt", 0)) < debounce
        if too_recent:
            continue
        session_id = hit.get("sessionId") or ""
        if not session_id:
            # Never resume blind: `resume --last` picks the machine's most
            # recent session GLOBALLY and can hijack a live goal-runner
            # (observed in the 2026-07-16 drill). Leave the pane untouched.
            log.write(
                "AUTO-RESUME refused %s=%s: no pinned session id"
                % ("pane", subject),
                "ERROR",
            )
            notify(
                "Codex %s %s hit its usage limit; could not pin its session — resume it manually."
                % ("pane", subject),
                "auto-resume-unpinned:%s" % pane,
                state,
                now,
                log,
            )
            continue
        prefix = "" if enforce else "DRY-RUN "
        log.write(
            "%sAUTO-RESUME transport=%s target=%s destination=%s pointerSwitched=%s "
            "command=codex resume <pinned-session>"
            % (prefix, transport, target, subject, pointer_was_switched)
        )
        if not enforce:
            continue
        # Goal-runner panes run codex as their ONLY process: when codex exits,
        # the pane (and session) dies before keys can be typed into it.
        # remain-on-exit keeps the dead pane, respawn-pane relaunches it with
        # the resume command through the shim (fresh process → new pointer).
        shim = str(Path.home() / ".local" / "bin" / "codex")
        steps = [
            (["tmux", "set-option", "-p", "-t", pane, "remain-on-exit", "on"], 0.5),
            (["tmux", "send-keys", "-t", pane, "C-c"], 1.0),
            (["tmux", "send-keys", "-t", pane, "C-c"], 2.0),
            (["tmux", "respawn-pane", "-k", "-t", pane, "%s resume %s" % (shim, session_id)], 1.0),
            (["tmux", "set-option", "-p", "-t", pane, "remain-on-exit", "off"], 0.0),
        ]
        completed = True
        step_env = None
        for arguments, pause in steps:
            code, _, stderr = run_command(arguments, timeout=10, env=step_env)
            if code != 0:
                log.write(
                    "AUTO-RESUME failed transport=%s destination=%s error=%s"
                    % (transport, subject, stderr.strip()),
                    "ERROR",
                )
                notify(
                    "Codex auto-resume failed for %s %s; session needs manual resume."
                    % ("pane", subject),
                    "auto-resume-failed:%s" % pane,
                    state,
                    now,
                    log,
                )
                completed = False
                break
            if pause:
                time.sleep(pause)
        if completed:
            pane_state["lastResumeAt"] = now
            pane_state["target"] = target


def claude_limit_fingerprint(capture: str, history_size: int) -> Optional[str]:
    """Return the last unanswered Claude limit banner's stable identity."""
    lines = capture.splitlines()
    for index in range(len(lines) - 1, -1, -1):
        line = lines[index]
        if CLAUDE_LIMIT_RE.search(line):
            if any(CLAUDE_ASSISTANT_LINE_RE.match(later) for later in lines[index + 1:]):
                return None
            # tmux's -S -80 capture starts at approximately history_size - 80.
            # Pairing that offset with the actual matching content keeps an old
            # limit banner from becoming a new event merely because it scrolls.
            absolute_line = max(0, history_size - CLAUDE_CAPTURE_HISTORY_LINES) + index
            material = "%d:%s" % (absolute_line, line.strip().lower())
            return hashlib.sha256(material.encode("utf-8")).hexdigest()
    return None


def _proc_claude_info(pid: str) -> Optional[Tuple[str, Optional[str]]]:
    """Return (CLAUDE_CONFIG_DIR, pinned UUID) for an actual Claude argv.

    In particular, do not infer a session from terminal text or shell argv: a
    bare ``--last`` is global state and is unsafe to resume automatically.
    """
    try:
        argv = [part.decode("utf-8", "surrogateescape") for part in
                (Path("/proc") / pid / "cmdline").read_bytes().split(b"\0") if part]
    except OSError:
        return None
    if not argv or Path(argv[0]).name.lower() != "claude":
        return None
    session_id: Optional[str] = None
    for index, argument in enumerate(argv):
        candidate: Optional[str] = None
        if argument == "--resume" and index + 1 < len(argv):
            candidate = argv[index + 1]
        elif argument.startswith("--resume="):
            candidate = argument.split("=", 1)[1]
        if candidate and CLAUDE_UUID_RE.fullmatch(candidate):
            session_id = candidate.lower()
            break
    try:
        entries = (Path("/proc") / pid / "environ").read_bytes().split(b"\0")
    except OSError:
        return None
    for entry in entries:
        if entry.startswith(b"CLAUDE_CONFIG_DIR="):
            value = entry.split(b"=", 1)[1].decode("utf-8", "surrogateescape")
            return str(Path(value).expanduser().resolve()), session_id
    return str((Path.home() / ".claude").resolve()), session_id


def _pane_claude_info(pane_pid: str) -> Optional[Dict[str, Any]]:
    pids = _pane_process_tree(pane_pid)
    for pid in pids:
        info = _proc_claude_info(pid)
        if info is not None:
            home, session_id = info
            return {"home": home, "sessionId": session_id or "", "pids": pids}
    return None


def claude_registry_uuid(hit: Dict[str, Any], watcher: Dict[str, Any]) -> Optional[str]:
    """Read an unambiguous session/window/cwd UUID pin from Forge's registry."""
    configured = watcher.get("registryPath")
    path = Path(str(configured)).expanduser() if configured else Path.home() / ".config/forge/registry.tsv"
    try:
        rows = [line.split("\t") for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    except OSError:
        return None
    if not rows:
        return None
    header = [item.strip().lower() for item in rows[0]]
    if {"session", "window", "cwd", "uuid"}.issubset(header):
        positions = {name: header.index(name) for name in ("session", "window", "cwd", "uuid")}
        rows = rows[1:]
    else:
        positions = {"session": 0, "window": 1, "cwd": 2, "uuid": 3}
    matches: List[str] = []
    for row in rows:
        if len(row) <= max(positions.values()):
            continue
        # A missing cwd can only relax that one key. The resulting UUID must
        # still be unique; this keeps a renamed pane from hijacking a session.
        if row[positions["session"]] != hit.get("session", ""):
            continue
        if row[positions["window"]] != hit.get("window", ""):
            continue
        cwd = str(hit.get("cwd") or "")
        if cwd and row[positions["cwd"]] != cwd:
            continue
        candidate = row[positions["uuid"]].strip().lower()
        if CLAUDE_UUID_RE.fullmatch(candidate):
            matches.append(candidate)
    unique = set(matches)
    return matches[0] if len(unique) == 1 else None


def scan_claude_panes(
    state: Dict[str, Any], now: float, log: Log, baseline: bool = False,
) -> List[Dict[str, Any]]:
    """Detect panes whose latest Claude-limit banner is still unanswered."""
    del now, baseline
    panes = state.setdefault("claudePanes", {})
    code, stdout, stderr = run_command([
        "tmux", "list-panes", "-a", "-F",
        "#{pane_id}\t#{pane_pid}\t#{history_size}\t#{session_name}\t#{window_name}\t#{pane_current_path}\t#{window_id}",
    ], timeout=10)
    if code != 0:
        if any(item in stderr.lower() for item in ("no server running", "failed to connect", "error connecting")):
            panes.clear()
        else:
            log.write("Claude tmux pane scan skipped: %s" % stderr.strip(), "WARN")
        log.write("Claude tmux watcher active panes=0 limitHits=0 newHits=0")
        return []
    hits: List[Dict[str, Any]] = []
    seen = set()
    active = 0
    limits = 0
    for line in stdout.splitlines():
        fields = (line.split("\t") + [""] * 7)[:7]
        pane, pid, raw_history, session, window, cwd, window_id = fields
        if not pane or not pid:
            continue
        seen.add(pane)
        info = _pane_claude_info(pid)
        if info is None:
            continue
        active += 1
        capture_code, capture, _ = run_command(
            ["tmux", "capture-pane", "-p", "-S", "-%d" % CLAUDE_CAPTURE_HISTORY_LINES, "-t", pane],
            timeout=10,
        )
        try:
            history_size = int(raw_history)
        except ValueError:
            history_size = 0
        fingerprint = claude_limit_fingerprint(capture, history_size) if capture_code == 0 else None
        if fingerprint is None:
            continue
        limits += 1
        pane_state = panes.setdefault(pane, {})
        # This is diagnostic state only. A persisted fingerprint cannot consume
        # a banner: the pane stays actionable until assistant output appears.
        # Repeated actions are bounded later by the per-pane resume debounce.
        pane_state["messageFingerprint"] = fingerprint
        hits.append({
            "pane": pane, "pid": pid, "fingerprint": fingerprint,
            "session": session, "window": window, "cwd": cwd, "windowId": window_id,
            **info,
        })
    for pane in list(panes):
        if pane not in seen:
            del panes[pane]
    log.write("Claude tmux watcher active panes=%d limitHits=%d newHits=%d" % (active, limits, len(hits)))
    return hits


def _live_claude_processes_with_uuid(session_id: str) -> List[str]:
    """Find live Claude processes specifically pinned to this UUID."""
    live: List[str] = []
    try:
        entries = list(Path("/proc").iterdir())
    except OSError:
        return live
    for entry in entries:
        if not entry.name.isdigit():
            continue
        info = _proc_claude_info(entry.name)
        if info is not None and info[1] == session_id:
            live.append(entry.name)
    return live


def healthy_claude_target(
    result: PolicyResult, config: Dict[str, Any], current_home: str
) -> Optional[str]:
    """Map policy-ranked Claude slots to homes, excluding the walled pane's home."""
    homes = resolve_claude_homes(config)
    slot_homes = {str(index): home for index, home in enumerate(homes, 1)}
    current = str(Path(current_home).expanduser().resolve())
    def auth_dead(item: AccountEvaluation) -> bool:
        # Policy owns the latch and exposes it on its evaluated account.  A
        # cached-low usage score must not revive a credential that policy has
        # positively identified as auth-dead.
        return bool(getattr(item, "auth_dead", False))
    def has_resume_headroom(item: AccountEvaluation) -> bool:
        return all(value is None or value < 90.0 for value in (
            item.weekly_percent,
            item.fable_percent,
            item.five_hour_percent,
        ))
    for candidates in (
        [(item.score, item.account_id) for item in result.accounts
         if item.healthy and item.score is not None and not auth_dead(item)
         and has_resume_headroom(item)],
        [(item.score, item.account_id) for item in result.accounts
         if item.known and item.score is not None and not item.fully_blocked
         and not auth_dead(item) and has_resume_headroom(item)],
    ):
        ranked = sorted(candidates)
        for _, slot in ranked:
            home = slot_homes.get(str(slot))
            if home is not None and home != current:
                return home
        if ranked:
            # Healthy candidates all belonged to the current home; try the
            # serviceable ladder before giving up.
            continue
    return None


def _tmux_ok(arguments: Sequence[str], log: Log, stage: str) -> bool:
    code, _, stderr = run_command(arguments, timeout=10)
    if code != 0:
        log.write("Claude auto-resume %s failed: %s" % (stage, stderr.strip()), "ERROR")
        return False
    return True


def _claude_prompt_and_message(target: str, log: Log) -> bool:
    """Handle at most two known startup prompts, then send the fixed handoff."""
    for prompt in ("resume full session", "keep bypass permissions"):
        found = False
        # Claude's TUI routinely needs several seconds to paint after respawn.
        # Bound the daemon delay, but do not type the handoff into a half-loaded
        # prompt merely because the first couple of captures were empty.
        for attempt in range(10):
            code, capture, stderr = run_command(
                ["tmux", "capture-pane", "-p", "-S", "-40", "-t", target], timeout=10
            )
            if code != 0:
                log.write("CRITICAL Claude auto-resume after old kill: prompt capture failed: %s" % stderr.strip(), "ERROR")
                return False
            if prompt in capture.lower():
                found = True
                break
            if attempt < 9:
                time.sleep(0.5)
        if found and not _tmux_ok(["tmux", "send-keys", "-t", target, "Down", "Enter"], log, "prompt"):
            log.write("CRITICAL Claude auto-resume after old kill: startup prompt was not answered", "ERROR")
            return False
        if found:
            log.write("Claude auto-resume answered prompt=%s" % prompt)
            # The modal consumes its Enter before Claude restores the composer.
            # Without a settling pause, the handoff text appears in the input
            # box but its Enter is swallowed by the disappearing prompt.
            time.sleep(1.0)
    if not _tmux_ok(["tmux", "send-keys", "-t", target, CLAUDE_RESUME_MESSAGE], log, "message text"):
        log.write("CRITICAL Claude auto-resume after old kill: handoff text was not sent", "ERROR")
        return False
    # A long burst can still be draining inside Claude's Ink input loop when a
    # same-command Enter arrives. Split submission from typing; the real drill
    # showed the combined form leaving the complete text in the composer.
    time.sleep(0.5)
    if not _tmux_ok(["tmux", "send-keys", "-t", target, "Enter"], log, "message submit"):
        log.write("CRITICAL Claude auto-resume after old kill: handoff text was not submitted", "ERROR")
        return False
    log.write("Claude auto-resume sent handoff message")
    return True


def resume_claude_panes(
    hits: Sequence[Dict[str, Any]], result: PolicyResult, config: Dict[str, Any],
    state: Dict[str, Any], now: float, enforce: bool, log: Log,
) -> None:
    watcher = config.get("watcher", {})
    if not watcher.get("autoResume", True):
        return
    panes = state.setdefault("claudePanes", {})
    debounce = max(600.0, float(watcher.get("debounceSeconds", 600)))
    for hit in hits:
        pane = str(hit["pane"])
        pane_state = panes.setdefault(pane, {})
        if now - float(pane_state.get("lastResumeAt", 0.0)) < debounce:
            continue
        session_id = str(hit.get("sessionId") or "") or claude_registry_uuid(hit, watcher) or ""
        if not CLAUDE_UUID_RE.fullmatch(session_id):
            log.write("Claude AUTO-RESUME refused pane=%s: no validated pinned UUID" % pane, "ERROR")
            continue
        target_home = healthy_claude_target(result, config, str(hit.get("home") or ""))
        if target_home is None:
            current_home = str(Path(str(hit.get("home") or "")).expanduser().resolve())
            homes = resolve_claude_homes(config)
            candidate_slots = {
                str(index) for index, home in enumerate(homes, 1)
                if home != current_home
            }
            candidates = [
                item for item in result.accounts
                if item.account_id in candidate_slots
            ]
            reason = " (all candidates auth-dead)" if candidates and all(
                bool(getattr(item, "auth_dead", False)) for item in candidates
            ) else ""
            log.write("Claude usage-limit pane hit but no serviceable target%s" % reason, "WARN")
            continue
        prefix = "" if enforce else "DRY-RUN "
        log.write("%sCLAUDE AUTO-RESUME pane=%s target=%s command=claude --resume <pinned-uuid>"
                  % (prefix, pane, target_home))
        if not enforce:
            continue
        old_pids = set(str(pid) for pid in hit.get("pids", []))
        live = set(_live_claude_processes_with_uuid(session_id))
        if live - old_pids:
            log.write("Claude AUTO-RESUME refused pane=%s: UUID is live elsewhere (%s)"
                      % (pane, ",".join(sorted(live - old_pids))), "ERROR")
            continue
        session, window, old_window = (str(hit.get(key) or "") for key in ("session", "window", "windowId"))
        if not session or not window or not old_window:
            log.write("Claude AUTO-RESUME refused pane=%s: tmux session/window metadata missing" % pane, "ERROR")
            continue
        create = [
            "tmux", "new-window", "-d", "-P", "-F",
            "#{window_id}\t#{pane_id}", "-t", session, "-n", window,
        ]
        cwd = str(hit.get("cwd") or "")
        if cwd:
            create.extend(["-c", cwd])
        # tmux treats the final argument as a shell command. Keeping it a
        # single argument is portable across tmux versions.
        create.append("sleep 300")
        code, created, stderr = run_command(create, timeout=10)
        created_fields = created.strip().split("\t", 1)
        new_window = created_fields[0] if created_fields else ""
        new_pane = created_fields[1] if len(created_fields) == 2 else ""
        if code != 0 or not new_window or not new_pane:
            log.write("Claude AUTO-RESUME create placeholder failed: %s" % stderr.strip(), "ERROR")
            continue
        log.write("Claude auto-resume created window=%s pane=%s name=%s" % (new_window, new_pane, window))
        if not _tmux_ok(["tmux", "kill-window", "-t", old_window], log, "kill old window"):
            _tmux_ok(["tmux", "kill-window", "-t", new_window], log, "remove placeholder")
            continue
        log.write("Claude auto-resume killed old window=%s" % old_window)
        # The old window is gone. From here forward we must never delete the
        # Historical context removed
        still_live: List[str] = []
        for attempt in range(3):
            still_live = _live_claude_processes_with_uuid(session_id)
            if not still_live:
                break
            if attempt < 2:
                time.sleep(0.5)
        if still_live:
            log.write("CRITICAL Claude auto-resume after old kill: UUID %s is still live; refusing respawn" % session_id, "ERROR")
            continue
        command = shlex.join([
            "env", "CLAUDE_CONFIG_DIR=%s" % target_home,
            str(Path.home() / ".local" / "bin" / "claude"), "--resume", session_id,
        ])
        if not _tmux_ok(["tmux", "respawn-pane", "-k", "-t", new_window, command], log, "respawn"):
            log.write("CRITICAL Claude auto-resume after old kill: replacement window=%s" % new_window, "ERROR")
            continue
        log.write("Claude auto-resume respawned pane=%s target=%s" % (new_pane, target_home))
        # A resumed Claude TUI renders the prior account's limit error as part
        # of the preserved conversation. Seed the replacement pane's debounce
        # before prompt handling so that historical line cannot bounce the same
        # UUID through another account on the very next watcher tick.
        replacement_state = state["claudePanes"].setdefault(new_pane, {})
        replacement_state["lastResumeAt"] = now
        replacement_state["target"] = target_home
        replacement_state["sessionId"] = session_id
        if not _claude_prompt_and_message(new_window, log):
            continue
        pane_state["lastResumeAt"] = now
        pane_state["fingerprint"] = hit.get("fingerprint", "")
        pane_state["target"] = target_home
        state["claudeAutoResumes"] = int(state.get("claudeAutoResumes", 0)) + 1
        log.write("Claude auto-resume completed pane=%s replacement=%s total=%d"
                  % (pane, new_pane, state["claudeAutoResumes"]))


def apply_result_state(state: Dict[str, Any], provider: str, next_state: PolicyState) -> None:
    state["providers"][provider] = dataclasses.asdict(next_state)


def _reset_alert_budget() -> None:
    _ALERT_BUDGET["remaining"] = MAX_ALERTS_PER_TICK


def tick(config: Dict[str, Any], state: Dict[str, Any], force_dry_run: bool, log: Log) -> Dict[str, Any]:
    now = time.time()
    _reset_alert_budget()
    enforce = bool(config.get("enforce", False)) and not force_dry_run
    snapshots: Dict[str, ProviderSnapshot] = {}
    pane_hits: List[Dict[str, str]] = []
    claude_pane_hits: List[Dict[str, Any]] = []
    if config.get("claude", {}).get("enabled", True):
        # This watcher has its own state and lifecycle; a Codex scan or pointer
        # rotation cannot suppress a Claude session handoff.
        # A dry run is the explicit production seeding path: it records current
        # banners without killing or moving any of the existing panes.
        claude_pane_hits = scan_claude_panes(state, now, log, baseline=not enforce)
        claude_config = dict(config.get("claude") or {})
        claude_config["_notifyEnabled"] = bool(config.get("notify", True))
        snapshots["claude"] = collect_claude(claude_config, now, log, state)
        scan_invisible_claude_accounts(
            config["claude"], state, snapshots["claude"], now, log, bool(config.get("notify", True))
        )
        scan_unusable_claude_fleet(
            config["claude"], state, snapshots["claude"], now, log, bool(config.get("notify", True))
        )
    if config.get("codex", {}).get("enabled", True):
        pane_hits = scan_codex_panes(state, now, log)
        duplicate_homes = guard_codex_identities(
            config["codex"], state, now, log, bool(config.get("notify", True))
        )
        codex_config = dict(config.get("codex") or {})
        codex_config["_notifyEnabled"] = bool(config.get("notify", True))
        codex = collect_codex(codex_config, state, now, log, duplicate_homes)
        # Keep verdicts only for accounts that still exist this tick.
        prune_plan_verdicts(state, [
            key for key in list((state.get("planVerdicts") or {}))
            if any(
                key.startswith("claude|%s|" % account.account_id)
                for account in (
                    snapshots["claude"].accounts if "claude" in snapshots else ()
                )
            ) or any(key == "codex|%s" % account.account_id for account in codex.accounts)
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
        scan_dead_codex_auth(
            config["codex"], state, codex, now, log, bool(config.get("notify", True))
        )
        scan_unusable_codex_fleet(
            config["codex"], state, codex, now, log, bool(config.get("notify", True))
        )

    # Probes and desktop/process inspection stay outside the coordination lock.
    # From this point through the final state write, daemon evaluation and
    # pointer movement serialize with consumer-confirmed rotations.
    control_handle = acquire_control_lock()
    persisted = merge_state(load_json(STATE_PATH, {}))
    if "codex" in snapshots:
        in_memory = policy_state(state["providers"].get("codex", {}))
        on_disk = policy_state(persisted["providers"].get("codex", {}))
        merged_exhausted = dict(in_memory.exhausted)
        for home, latch in on_disk.exhausted.items():
            existing = merged_exhausted.get(home) or {}
            existing_at = existing.get("observedAt") if isinstance(existing, dict) else None
            disk_at = latch.get("observedAt") if isinstance(latch, dict) else None
            if not isinstance(existing_at, (int, float)) or (
                isinstance(disk_at, (int, float)) and disk_at >= existing_at
            ):
                merged_exhausted[home] = latch
        apply_result_state(
            state, "codex", dataclasses.replace(in_memory, exhausted=merged_exhausted)
        )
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

    # AFTER both snapshots exist. Called before the Codex block, `snapshots`
    # carried no "codex" key at all, so that branch was unreachable code — the
    # same P0 this alarm was written to kill, alive for the provider that
    # switches by writing a pointer.
    scan_unlanded_switches(config, state, snapshots, now, log, bool(config.get("notify", True)))

    tick_decisions: List[Dict[str, Any]] = []
    codex_switched = False
    codex_switch_target: Optional[str] = None
    results: Dict[str, PolicyResult] = {}
    for provider, snapshot in snapshots.items():
        current_state = policy_state(state["providers"].get(provider, {}))
        provider_config = policy_config(config[provider])

        result = evaluate(snapshot, current_state, provider_config, now)
        results[provider] = result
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
                    else execute_switch(decision, enforce, log)
                )
                if enforce:
                    # Recorded on the ATTEMPT, not on success. `execute_switch`
                    # reports the executor's exit code, and both of its outcomes
                    # can leave the fleet where it was: exit 0 without moving, or
                    # an honest refusal. Landing is the only thing that matters,
                    # so both are judged the same way next tick.
                    target = str(decision_attr(decision, "to_account_id"))
                    pending = state.setdefault("pendingSwitch", {})
                    entry = pending.get(provider) or {}
                    pending[provider] = {
                        "target": target,
                        "at": now,
                        # Reset when the target CHANGES: "three in a row" must
                        # mean three at the same destination, not three since the
                        # last landing spread across different ones.
                        "misses": int(entry.get("misses", 0)) if entry.get("target") == target else 0,
                    }
                codex_switched = codex_switched or (provider == "codex" and switched)
                if provider == "codex":
                    codex_switch_target = decision.to_account_id
                switch_failed = switch_failed or not switched
            elif isinstance(decision, NotifyDecision):
                message = "%s%s" % (prefix, decision.message)
                log.write("%snotify provider=%s reason=%s" % (prefix, provider, decision.reason))
                # A NotifyDecision describes the switch it accompanies, so
                # announcing it after a failed switch tells the owner the exact
                # opposite of what happened — the "success messages are wrong"
                # case this alarm exists to expose.
                if config.get("notify", True) and not switch_failed:
                    notify(
                        message,
                        "%s:%s" % (provider, decision.key),
                        state,
                        now,
                        log,
                        rotation=bool(decision.bypass_dedupe),
                        # "The whole fleet is red" is the state where rotation has
                        # nothing left to give — a desk banner nobody is sitting in
                        # Historical context removed
                        # 11-day dead account.
                        whatsapp=decision.key.endswith("ladder-entry"),
                    )
            elif isinstance(decision, NoneDecision):
                log.write("%snone provider=%s reason=%s" % (prefix, provider, decision.reason))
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

    if "codex" in snapshots:
        scan_walled_codex_processes(
            config["codex"],
            state,
            snapshots["codex"],
            results["codex"],
            now,
            log,
            notifications_enabled=bool(config.get("notify", True)),
        )

    if pane_hits and "codex" in snapshots:
        target = healthy_codex_target(
            snapshots["codex"],
            results["codex"],
            policy_config(config["codex"]),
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
                pointer_switched = True
        resume_panes(
            pane_hits,
            target,
            config["codex"],
            state,
            now,
            enforce,
            pointer_switched,
            log,
        )

    if claude_pane_hits and "claude" in snapshots:
        resume_claude_panes(
            claude_pane_hits,
            results["claude"],
            config["claude"],
            state,
            now,
            enforce,
            log,
        )

    state["snapshots"] = {name: snapshot_json(value) for name, value in snapshots.items()}
    state["updatedAt"] = now
    state["lastDecisions"] = (state["lastDecisions"] + tick_decisions)[-50:]
    atomic_write(STATE_PATH, json.dumps(state, indent=2, sort_keys=True) + "\n")
    release_control_lock(control_handle)
    return {"at": utc_stamp(now), "enforce": enforce, "decisions": tick_decisions}


def handle_signal(signum: int, frame: Any) -> None:
    del signum, frame
    global STOP_REQUESTED
    STOP_REQUESTED = True


def parse_args(arguments: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="run one collection and policy tick")
    parser.add_argument("--dry-run", action="store_true", help="force enforcement off")
    parser.add_argument("--status", action="store_true", help="pretty-print persisted state and exit")
    return parser.parse_args(arguments)


def control_main(arguments: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(prog="subswitchctl")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("codex-home")
    homes = commands.add_parser("codex-homes")
    homes.add_argument("--json", action="store_true")
    rotate = commands.add_parser("codex-rotate")
    rotate.add_argument("--exhausted", required=True)
    args = parser.parse_args(arguments)
    if args.command == "codex-home":
        return control_codex_home()
    if args.command == "codex-homes":
        return control_codex_homes(args.json)
    return control_codex_rotate(args.exhausted)


def main(arguments: Sequence[str]) -> int:
    if arguments and arguments[0] in ("codex-home", "codex-homes", "codex-rotate"):
        try:
            return control_main(arguments)
        except Exception as error:  # control boundary: fail closed, no stdout
            print("subswitchctl: %s" % error, file=sys.stderr)
            return 2
    args = parse_args(arguments)
    if args.status:
        print(json.dumps(merge_state(load_json(STATE_PATH, {})), indent=2, sort_keys=True))
        return 0
    try:
        config = ensure_config()
    except (OSError, ValueError, RuntimeError) as error:
        print("subswitchd: %s" % error, file=sys.stderr)
        return 2
    state = merge_state(load_json(STATE_PATH, {}))
    log = Log(LOG_PATH)
    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)
    log.write("daemon starting once=%s forceDryRun=%s" % (args.once, args.dry_run))
    consecutive_tick_failures = 0
    while not STOP_REQUESTED:
        try:
            summary = tick(config, state, args.dry_run, log)
            consecutive_tick_failures = 0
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
                log.write(
                    "tick failed (%d in a row): %s: %s"
                    % (consecutive_tick_failures, type(error).__name__, error), "ERROR"
                )
                # Historical context removed
                # must not become quiet just because it lasted five hours.
                if config.get("notify", True) and (
                    consecutive_tick_failures == 3
                    or (consecutive_tick_failures > 3 and consecutive_tick_failures % 30 == 0)
                ):
                    notify(
                        "subswitchd tick has failed %d times in a row — nothing is "
                        "switching. Last error: %s: %s"
                        % (consecutive_tick_failures, type(error).__name__, error),
                        "tick-failure", state, time.time(), log, whatsapp=True,
                    )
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
        try:
            poll_seconds = float(config.get("pollSeconds", 60))
        except (TypeError, ValueError):
            log.write("pollSeconds is not a number; using 60s", "WARN")
            poll_seconds = 60.0
        if not (poll_seconds == poll_seconds) or poll_seconds in (float("inf"), float("-inf")):
            log.write("pollSeconds is not finite; using 60s", "WARN")
            poll_seconds = 60.0
        poll_seconds = max(1.0, min(poll_seconds, 3600.0))
        deadline = time.monotonic() + poll_seconds
        while not STOP_REQUESTED and time.monotonic() < deadline:
            # The deadline can pass between the loop test and this call, making
            # the duration negative — time.sleep() raises on that.
            time.sleep(max(0.0, min(1.0, deadline - time.monotonic())))
        try:
            config = ensure_config()
        except (OSError, ValueError, RuntimeError) as error:
            log.write("config reload failed; retaining prior config: %s" % error, "WARN")
    log.write("daemon stopped cleanly")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
