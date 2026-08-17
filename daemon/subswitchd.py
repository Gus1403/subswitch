#!/usr/bin/python3
"""subswitch usage poller, policy runner, and Codex session watcher."""

import argparse
import base64
import dataclasses
import hashlib
import http.client
import json
import os
import re
import signal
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
    RedeemDecision,
    ResetCredit,
    SwitchDecision,
    Window,
    WindowKind,
    evaluate,
    evaluate_credits,
)


REPO_DIR = Path(__file__).resolve().parent.parent
CONFIG_ROOT = Path(
    os.environ.get("SUBSWITCH_CONFIG_HOME", "~/.config/subswitch")
).expanduser()
CONFIG_PATH = CONFIG_ROOT / "config.json"
STATE_PATH = CONFIG_ROOT / "state.json"
LOG_PATH = CONFIG_ROOT / "logs" / "subswitchd.log"
CODEX_AUTH_BACKUP_DIR = CONFIG_ROOT / "auth-backups" / "codex"
EXAMPLE_CONFIG = REPO_DIR / "config.example.json"
LOG_LIMIT_BYTES = 5 * 1024 * 1024
USAGE_LIMIT_TEXT = "You've hit your usage limit"
CMUX_APP_BIN = "/Applications/cmux.app/Contents/Resources/bin/cmux"
STOP_REQUESTED = False
MISSING_COMPUTER_USE_SECTION_LOGGED = False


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
            # `ps eww` reproduces other processes' argv/environment verbatim, which
            # is arbitrary bytes — a single non-UTF-8 byte anywhere on the machine
            # would otherwise raise UnicodeDecodeError and kill the whole tick.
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
    state: Dict[str, Any], now: float, log: Log, notifications_enabled: bool = True
) -> None:
    """Detect a cswap slot changing account, or two slots sharing one org.

    `cswap add` snapshots the ACTIVE keychain account into a slot; done at the
    wrong moment it can overwrite a slot with a different account or capture a
    duplicate (the identity registry that turned up `activeAccountNumber: None`
    while slot 5 was added). This surfaces both, mirroring the codex guard.
    """
    code, stdout, _ = run_command(["cswap", "list", "--json"])
    if code != 0:
        return
    try:
        payload = json.loads(stdout)
    except ValueError:
        return
    registry = state["claudeIdentities"]
    accounts = payload.get("accounts")
    if not isinstance(accounts, list) or not accounts:
        return  # empty/partial response — never erase the baseline from it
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
        by_org.setdefault(org, []).append(email or slot)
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
        if slot not in seen_slots:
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
# retry still has to be paced. Each attempt costs an osascript (10s timeout) plus
# a wacli send (90s) inline in the tick, so retrying every 60s poll could push a
# tick past the watchdog's silence threshold and manufacture a "DAEMON WEDGED".
UNDELIVERED_RETRY_SECONDS = 900.0  # 15m
# How many alert DELIVERIES one tick may attempt. Each costs an osascript (10s
# timeout) plus, for phone alerts, a wacli send (90s) — inline in the tick. Five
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
# Historical context removed
# `CODEX_HOME=<home> codexbar usage` IGNORES CODEX_HOME and returns one cached
# account's figures for every home. The daemon therefore saw 0% on all three
# accounts while the active one was at 100% with allowed=false — it stayed
# pointed at a hard-blocked account and never rotated. A per-home token read
# cannot be fooled that way: the response belongs to whoever the token is.
CODEX_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
CLAUDE_KEYCHAIN_SERVICE = "claude-swap"


def _claude_backup_access_token(slot: str, email: str, now: float) -> Optional[str]:
    """Read a cswap per-account backup token from the login Keychain.

    cswap stores each managed account under service ``claude-swap`` /
    ``account-<slot>-<email>``. Returns the access token only when it is present
    and not near expiry — a running/inactive account's refresh is owned by
    Claude Code / cswap, so we never refresh here, only read.
    """
    if not email:
        return None
    code, out, _ = run_command(
        ["/usr/bin/security", "find-generic-password", "-s", CLAUDE_KEYCHAIN_SERVICE,
         "-a", "account-%s-%s" % (slot, email), "-w"],
        timeout=10,
    )
    if code != 0 or not out.strip():
        return None
    try:
        oauth = json.loads(out).get("claudeAiOauth") or {}
    except (ValueError, AttributeError):
        return None
    token = oauth.get("accessToken")
    expires = oauth.get("expiresAt")  # epoch milliseconds
    if not token:
        return None
    if isinstance(expires, (int, float)) and expires / 1000.0 <= now + 60:
        return None  # expired/near-expiry; can't safely refresh from here
    return str(token)


def _claude_live_access_token(now: float) -> Optional[str]:
    """The ACTIVE account's LIVE credential, the one Claude Code keeps refreshed.

    Why this exists (measured 2026-07-27, the bug that defeated every earlier
    fix): cswap re-snapshots an account's per-account BACKUP token only when it
    switches. While an account stays active for hours, Claude Code rotates the
    live credential but that backup is never rewritten, so it EXPIRES (~8h).
    `_claude_backup_access_token` then returns None, the direct fallback
    silently did nothing, and the daemon went blind on the one account that
    matters — the active one. Observed: the active account sat unrefreshed for
    2248s while every INACTIVE account was refreshed repeatedly, so the user hit
    100% and rotation only happened via the 3-cycle "unknown" blind failover.

    Claude Code owns this entry and keeps it current, so it is the reliable
    source for the active account. Read-only: we never refresh or write it.
    """
    code, out, _ = run_command(
        ["/usr/bin/security", "find-generic-password", "-s", "Claude Code-credentials", "-w"],
        timeout=10,
    )
    if code != 0 or not out.strip():
        return None
    try:
        oauth = json.loads(out).get("claudeAiOauth") or {}
    except (ValueError, AttributeError):
        return None
    token = oauth.get("accessToken")
    expires = oauth.get("expiresAt")  # epoch milliseconds
    if not token:
        return None
    if isinstance(expires, (int, float)) and expires / 1000.0 <= now + 60:
        return None
    return str(token)


_CLAUDE_TOKEN_EMAIL_CACHE: Dict[str, Tuple[float, str]] = {}


def _claude_token_email(token: str, now: float = 0.0) -> Optional[str]:
    """Which account a token actually belongs to.

    The live keychain entry carries no email, and `activeAccountNumber` can go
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

    Without this, removing a lapsed slot (`cswap remove 2`) leaves its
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
# unreadable (stale backup tokens), so treating unreadable as "not paid" would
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
        tokens = json.loads(auth_path.read_text()).get("tokens") or {}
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
    # removed codexbar from the hot path for exactly that reason.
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
    Keychain locked), a good account must never sit invisible to rotation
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
    for raw in raw_accounts:
        if not isinstance(raw, dict):
            continue
        identifier = str(raw.get("number"))
        status = raw.get("usageStatus")
        age = number(raw.get("usageAgeSeconds"))
        error = None if status == "ok" else "usageStatus=%s" % status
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
        if error is None and not windows:
            error = "missing policy usage windows"
        # Missing age is NOT treated as fresh — undated data could be arbitrarily
        # old, so it is aged past the policy stale window unless the fallback
        # produces a genuinely current reading below.
        stale_max = _cfg_num(config, "staleMaxSeconds", 900)
        observed_at = now - (age if age is not None else stale_max + 1.0)
        # Direct fallback runs on BOTH exception paths that hide a good account
        # from failover: (a) cswap reports it "unavailable" (list-cache glitch),
        # and (b) cswap reports it ok but with STALE/undated data — which the
        # policy would drop as unknown. Either way, read usage straight from the
        # endpoint so a usable account is never invisible to rotation.
        stale = age is None or (age or 0.0) > _cfg_num(config, "staleRefreshSeconds", 600)
        if (error is not None or stale) and config.get("directFallback", True):
            email = raw.get("email") or raw.get("emailAddress") or ""
            reason = status if error is not None else "stale %.0fs" % (age or 0.0)
            # Cache is keyed by (slot, email): a slot reassigned to a different
            # account never serves the prior account's cached usage.
            cache_key = "%s|%s" % (identifier, email)
            cached = _CLAUDE_DIRECT_CACHE.get(cache_key) or {}
            min_interval = _cfg_num(config, "directMinIntervalSeconds", 180)
            cache_windows = cached.get("windows")
            cache_at = float(cached.get("at", 0.0))
            cache_valid = cache_windows and (now - cache_at) <= stale_max
            fetched = False
            # Fetch only when the cache is not recent AND we're not backed off.
            if (now - cache_at) >= min_interval and now >= float(cached.get("backoff_until", 0.0)):
                try:
                    token = _claude_backup_access_token(identifier, str(email), now)
                    # A backup token can be PRESENT-BUT-REVOKED: `expiresAt` still
                    # in the future while the token itself 401s after rotation.
                    # Probing it here means a dead backup can no longer hide the
                    # live credential (it previously did, leaving the active
                    # account unmeasured while a valid token sat unused).
                    probed: Tuple[Window, ...] = tuple()
                    if token and identifier == active_id:
                        try:
                            # KEEP the result. Discarding it and re-requesting
                            # doubled the call rate against a budget that is
                            # already shared across every running session, and a
                            # 429 on the second call left the account UNKNOWN
                            # even though the first had succeeded.
                            probed = _claude_direct_windows(token)
                        except urllib.error.HTTPError as probe_error:
                            if probe_error.code in (401, 403):
                                log.write(
                                    "Claude backup token for active account %s is revoked "
                                    "(HTTP %s) — trying the live credential"
                                    % (identifier, probe_error.code), "WARN"
                                )
                                token = None
                            else:
                                raise
                        except Exception:  # noqa: BLE001 - probe must never be fatal
                            pass
                    # The ACTIVE account's backup expires while it stays active
                    # (cswap only re-snapshots on switch), so fall through to the
                    # live credential Claude Code keeps fresh — but only after
                    # the provider confirms the token really is this account's.
                    if not token and identifier == active_id:
                        live = _claude_live_access_token(now)
                        if live:
                            try:
                                owner = _claude_token_email(live, now)
                            except Exception as identity_error:  # noqa: BLE001
                                owner = None
                                # Historical context removed
                                # means no token, which reaches the "NO usable
                                # token" branch below — wording that otherwise
                                # reads as a dead credential. Record the real
                                # cause so the alert layer can tell them apart.
                                _mark_unreachable(identifier, identity_error, now)
                                log.write(
                                    "Claude live-token identity check failed for account %s: %s"
                                    % (identifier, identity_error), "WARN"
                                )
                            if owner and email and owner.lower() == str(email).lower():
                                token = live
                                log.write(
                                    "Claude using LIVE credential for active account %s (%s) "
                                    "— backup expired" % (identifier, email), "WARN"
                                )
                            elif owner:
                                log.write(
                                    "Claude live credential belongs to %s, not slot %s (%s) — "
                                    "refusing to attribute usage" % (owner, identifier, email),
                                    "WARN",
                                )
                    if not token:
                        # Previously a SILENT dead end: no token meant no fetch,
                        # no log, no backoff — the account simply went stale
                        # forever. Never let that be quiet again.
                        _CLAUDE_DIRECT_CACHE.setdefault(cache_key, {})["backoff_until"] = now + 120.0
                        log.write(
                            "Claude direct fallback has NO usable token for account %s (%s) — "
                            "cannot refresh; account will go stale" % (identifier, email), "WARN"
                        )
                    if token:
                        fallback = probed if probed else _claude_direct_windows(token)
                        if fallback:
                            windows = list(fallback)
                            error = None
                            observed_at = now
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
                            _CLAUDE_DIRECT_CACHE.setdefault(cache_key, {})["backoff_until"] = now + 300.0
                            log.write("Claude direct fallback incomplete for account %s — backing off"
                                      % identifier, "WARN")
                except urllib.error.HTTPError as http_error:
                    backoff = 600.0 if http_error.code == 429 else 120.0
                    _CLAUDE_DIRECT_CACHE.setdefault(cache_key, {})["backoff_until"] = now + backoff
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
                    _CLAUDE_DIRECT_CACHE.setdefault(cache_key, {})["backoff_until"] = now + 120.0
                    _mark_unreachable(identifier, fallback_error, now)
                    log.write("Claude direct fallback failed for account %s: %s"
                              % (identifier, fallback_error), "WARN")
            # If we didn't fetch fresh, serve a still-valid cached observation so a
            # backoff never hides a policy-valid account.
            if not fetched and cache_valid:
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

            def _read_plan(slot=identifier, mail=plan_email, is_active=(identifier == active_id)):
                token = _claude_backup_access_token(slot, mail, now)
                if not token and is_active:
                    # The live credential is the ROUTINE path for the active
                    # slot (its backup expires ~8h). Attributing another
                    # account's plan to this slot would exclude paid capacity,
                    # so verify ownership exactly as the usage path does.
                    live = _claude_live_access_token(now)
                    if live and mail and (_claude_token_email(live, now) or "").lower() == mail.lower():
                        token = live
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
        with (Path(home) / "auth.json").open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return None
    return _codex_identity_from_auth(data)


def resolve_codex_homes(config: Dict[str, Any]) -> List[str]:
    """Deduped, resolved codex home paths (aliases/symlinks collapse to one)."""
    homes: List[str] = []
    seen: set = set()
    raw_homes = config.get("homes") if isinstance(config, dict) else None
    if not isinstance(raw_homes, list):
        # "homes": null / a string raised here every tick, outside the tick
        # boundary — switching stops while the process stays alive.
        raw_homes = []
    for item in raw_homes:
        if not isinstance(item, (str, os.PathLike)):
            continue
        try:
            resolved = str(Path(item).expanduser().resolve())
        except (OSError, ValueError, RuntimeError):
            continue
        if resolved not in seen:
            seen.add(resolved)
            homes.append(resolved)
    return homes


def backup_codex_auth_pass(
    config: Dict[str, Any], log: Log, skip_homes: "frozenset[str]" = frozenset()
) -> None:
    """Recompute homes + identities and refresh their backups.

    Runs AFTER usage collection (which can trigger a token refresh) so the
    backup captures the freshest single-use token available this tick.
    ``skip_homes`` are homes whose collection just reported an auth failure —
    their credential is not trustworthy enough to promote over a good backup.
    """
    homes = resolve_codex_homes(config)
    identities: Dict[str, Dict[str, str]] = {}
    for home in homes:
        if home in skip_homes:
            continue
        identity = codex_home_identity(home)
        if identity is not None:
            identities[home] = identity
    backup_codex_auth(homes, identities, log)


def codex_auth_backup_path(account_id: str) -> Path:
    """On-disk location of a codex account's protected auth.json backup.

    Keyed by a hash of the full account_id so distinct ids can never collide
    onto one file (e.g. after character sanitization).
    """
    digest = hashlib.sha256(account_id.encode("utf-8")).hexdigest()
    return CODEX_AUTH_BACKUP_DIR / (digest + ".json")


def _codex_auth_is_complete(data: Any) -> bool:
    """True only when the payload carries a usable, refreshable credential.

    A backup or restore candidate must have an account_id AND both a refresh
    and access token — otherwise ``{"tokens": {"account_id": "X"}}`` would pass
    as a "valid" backup and later overwrite a real login with garbage.
    """
    tokens = data.get("tokens") if isinstance(data, dict) else None
    if not isinstance(tokens, dict):
        return False
    return bool(
        tokens.get("account_id")
        and tokens.get("refresh_token")
        and tokens.get("access_token")
    )


def backup_codex_auth(homes: Sequence[str], identities: Dict[str, Dict[str, str]], log: Log) -> None:
    """Keep a fresh protected copy of every SOLE-holder home's auth.json.

    Backups are keyed by account_id and refreshed every tick. Only a complete
    credential (account_id + refresh + access token) that uniquely holds its
    account is ever snapshotted — never a duplicate, ambiguous, or token-less
    payload. NOTE: a codex refresh token is single-use, so a backup is a
    best-effort recovery aid for MANUAL restore (bin/codex-restore.sh), not an
    automatic guarantee — the daemon never writes auth.json itself.
    """
    holders: Dict[str, List[str]] = {}
    for home in homes:
        identity = identities.get(home)
        if identity is not None:
            holders.setdefault(identity["accountId"], []).append(home)
    for home in homes:
        identity = identities.get(home)
        if identity is None:
            continue
        account_id = identity["accountId"]
        if len(holders.get(account_id, ())) != 1:
            continue
        try:
            content = (Path(home) / "auth.json").read_text(encoding="utf-8")
        except OSError:
            continue
        data = load_json_str(content)
        parsed = _codex_identity_from_auth(data)
        if parsed is None or parsed["accountId"] != account_id:
            continue
        if not _codex_auth_is_complete(data):
            continue  # never back up a credential-less payload
        backup = codex_auth_backup_path(account_id)
        existed = backup.exists()
        if existed:
            # Keep one previous generation so a rolled-back/bogus (but complete)
            # credential can never destroy the last known-good backup outright.
            try:
                prev = backup.read_text(encoding="utf-8")
                if prev != content:
                    atomic_write(backup.with_suffix(".prev.json"), prev)
            except OSError:
                pass
        try:
            atomic_write(backup, content)
        except OSError as exc:
            log.write("codex auth backup for %s failed: %s" % (account_id, exc), "WARN")
            continue
        if not existed:
            log.write(
                "codex auth backup created for %s (%s)"
                % (identity.get("email") or account_id, home)
            )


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
                "This is the token-revoking case: recover the clobbered account now with "
                "bin/codex-restore.sh %s (or re-login it fresh)." % (keep, drop, email, drop, drop),
                "codex-duplicate:%s:%s" % (drop, account_id),
                state,
                now,
                log,
            )

    # THE DESKTOP APP'S ACCOUNT IS NOT THE FLEET'S TO SPEND.
    #
    # The ChatGPT app owns `appHome` (normally ~/.codex) and rewrites its
    # auth.json on every logout/login. Keeping that home out of `homes` stops the
    # app from ever clobbering a fleet credential — but the ACCOUNT it holds is
    # still shared, and a fleet home on the same account both competes for the
    # owner's quota and risks the token-revoking duplicate case.
    #
    # So whichever account the app is signed into is dropped from rotation, and
    # re-added the moment the owner switches. No list to maintain: the app's own
    # auth.json is the source of truth, re-read every tick.
    app_home = _codex_app_home(config)
    if app_home:
        app_identity = codex_home_identity(app_home)
        if app_identity is not None:
            app_account = app_identity["accountId"]
            label = app_identity["email"] or app_account
            candidates = [
                home for home in homes
                if home != app_home
                and home not in excluded
                and identities.get(home, {}).get("accountId") == app_account
            ]
            # Never strand the fleet: if dropping these would leave nothing, the
            # shared account is better than no account at all.
            # "Can something else actually SERVE?" — not merely "does another
            # home exist". A home with no login, or one whose quota is spent, is
            # not a survivor. Asking only about existence stranded the fleet the
            # first time this shipped: ~/.codex-2 was at 100%, so excluding the
            # app's account left `_escape_target()` with nothing and the daemon
            # made no decision at all, silently, for as long as it lasted.
            #
            # Health comes from the PREVIOUS tick's snapshot — this guard runs
            # before collection, and last tick's reading is the best evidence
            # available.
            # Mirror the POLICY's own definition of usable, do not re-invent it.
            # The first version asked whether EVERY window was spent while
            # `policy.evaluate_account` blocks on ANY window at/over threshold —
            # so a home reading `weekly 0% + blocked 100%` counted as a survivor
            # and the fleet's only working account got excluded. `.codex-2` will
            # Historical context removed
            # provider still refuses it.
            #
            # Erring toward "not a survivor" is the safe direction throughout: it
            # keeps the shared account in rotation and raises the alert below,
            # rather than silently leaving the fleet with nothing. So a missing,
            # stale or unreadable observation disqualifies rather than counts.
            raw_thresholds = (
                config.get("thresholds") if isinstance(config.get("thresholds"), dict) else {}
            )
            thresholds = {
                WindowKind.FIVE_HOUR.value: _cfg_num(raw_thresholds, "fiveHour", 95),
                WindowKind.WEEKLY.value: _cfg_num(raw_thresholds, "weekly", 95),
            }
            previous = (state.get("snapshots") or {}).get("codex") or {}
            stale_max = _cfg_num(config, "staleMaxSeconds", 900)
            serviceable = set()
            for entry in previous.get("accounts") or []:
                windows = entry.get("windows") or []
                observed_at = entry.get("observed_at")
                if not windows or observed_at is None:
                    continue          # no reading, or a dead login: not a survivor
                try:
                    if now - float(observed_at) > stale_max:
                        continue      # `snapshots` persists across restarts
                    over = any(
                        float(w.get("used_percent") or 0.0)
                        >= thresholds.get(w.get("kind"), 95.0)
                        for w in windows
                    )
                except (TypeError, ValueError):
                    continue
                if not over:
                    serviceable.add(entry.get("account_id"))
            usable_left = [
                h for h in homes
                if h in identities
                and h not in excluded
                and h not in candidates
                and h in serviceable
            ]
            if candidates and usable_left:
                for home in candidates:
                    excluded[home] = "in use by the desktop app (%s)" % label
                log.write(
                    "codex %s excluded: the desktop app is signed into %s"
                    % (", ".join(candidates), label),
                    "INFO",
                )
            elif candidates:
                message = (
                    "codex is running on %s — the same account the desktop app is "
                    "using. No other account can serve right now; free one up or "
                    "sign the app into a different account." % label
                )
                log.write(message, "WARN")
                shared_key = "codex-app-account-shared:%s" % app_account
                last_shared = state["notifications"].get(shared_key)
                # `notify` stamps only on delivery, so without an attempt stamp a
                # failing channel would re-enter it every 60s tick — an osascript
                # plus a 90s wacli send inline, exactly when the fleet is already
                # in trouble.
                last_try = state["notifications"].get(shared_key + ":tried")
                if (
                    notifications_enabled
                    and (last_shared is None
                         or now - float(last_shared) >= ALERT_REALERT_SECONDS)
                    and (last_try is None
                         or now - float(last_try) >= UNDELIVERED_RETRY_SECONDS)
                ):
                    state["notifications"][shared_key + ":tried"] = now
                    notify(message, shared_key, state, now, log, whatsapp=True)
    return excluded


def _parse_reset_credits(usage: Any) -> Tuple[ResetCredit, ...]:
    """Extract available reset credits from a codexbar usage record."""
    if not isinstance(usage, dict):
        return tuple()
    block = usage.get("codexResetCredits")
    if not isinstance(block, dict):
        return tuple()
    out: List[ResetCredit] = []
    for credit in block.get("credits") or []:
        if not isinstance(credit, dict):
            continue
        if str(credit.get("status")) != "available":
            continue
        cid = credit.get("id")
        if not cid:
            continue
        out.append(
            ResetCredit(
                credit_id=str(cid),
                expires_at=iso_epoch(credit.get("expires_at")),
                reset_type=str(credit.get("reset_type") or credit.get("title") or ""),
            )
        )
    return tuple(out)


def _codex_direct_windows(home: str) -> Tuple[Window, ...]:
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
        tokens = (json.loads(auth_path.read_text()).get("tokens") or {})
    except (OSError, ValueError, TypeError):
        return tuple()
    token = tokens.get("access_token")
    if not token:
        return tuple()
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
        return tuple()
    rate_limit = data.get("rate_limit")
    if not isinstance(rate_limit, dict):
        return tuple()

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
        # limit_window_seconds=604800 (weekly), the opposite of what codexbar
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
    blocked = rate_limit.get("allowed") is False
    if blocked:
        # Named WITHOUT a "scoped:" prefix so policy treats it as universal —
        # this account serves nothing, not merely one model.
        windows.append(Window("blocked", 100.0, WindowKind.WEEKLY, None))

    if not windows:
        return tuple()
    # Codex's meaningful window is the weekly one. A response carrying only a
    # short window would otherwise present as a known, healthy account with
    # weekly=None — an incomplete reading dressed up as good news. Unknown is
    # the honest answer; the daemon never treats unknown as spare capacity.
    if not any(w.kind is WindowKind.WEEKLY for w in windows):
        return tuple()
    return tuple(windows)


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
            accounts.append(AccountSnapshot(home, tuple(), None, "collector backoff active"))
            continue
        windows: List[Window] = []
        error = None
        usage: Any = None

        # AUTHORITY: read this home's usage with its own token. codexbar cannot
        # be trusted for per-account figures (it ignores CODEX_HOME), so it is
        # demoted to a fallback for when the direct read fails.
        direct_windows: Tuple[Window, ...] = tuple()
        direct_attempted = True
        direct_failure: Optional[str] = None
        try:
            direct_windows = _codex_direct_windows(home)
        except Exception as direct_error:  # noqa: BLE001 - never fatal
            direct_failure = str(direct_error)
            log.write(
                "Codex direct usage failed home=%s error=%s (falling back to codexbar)"
                % (home, direct_error),
                "WARN",
            )

        # Reset credits are only read from codexbar, and only matter when
        # redemption is enabled (default off) — so skip that call otherwise.
        redeem_enabled = bool((config.get("redeem") or {}).get("enabled", False))
        code, stdout, stderr = (0, "", "")
        # codexbar is ONLY a credits source now — its usage is always discarded.
        # Running it when redemption is off bought nothing and cost up to 60s per
        # home (180s across three), delaying a must-switch decision by longer
        # than three poll intervals.
        need_codexbar = redeem_enabled
        if need_codexbar:
            environment = os.environ.copy()
            environment["CODEX_HOME"] = home
            code, stdout, stderr = run_command(
                ["/opt/homebrew/bin/codexbar", "usage", "--provider", "codex", "--format", "json"],
                env=environment,
                timeout=60.0,
            )
        if need_codexbar and code == 0:
            # codexbar is parsed for RESET CREDITS ONLY. Its usage numbers are
            # deliberately ignored: it ignores CODEX_HOME and answers with one
            # cached account's figures for every home, so a number from here can
            # belong to a different account than the one being measured. Reading
            # it as usage is precisely how a hard-blocked account was reported
            # healthy for hours. Windows come exclusively from the per-home
            # token read; if that fails the account is UNKNOWN, never guessed.
            try:
                payload = json.loads(stdout)
                record = payload[0] if isinstance(payload, list) and payload else {}
                if isinstance(record, dict) and record.get("error"):
                    error = str(record.get("error"))
                usage = record.get("usage") if isinstance(record, dict) else None
            except (ValueError, TypeError, KeyError) as parse_error:
                error = "invalid JSON: %s" % parse_error
        elif need_codexbar:
            error = "rc=%s %s" % (code, stderr.strip())

        # The per-home token read wins outright: codexbar's numbers are not
        # per-account and must never override it (nor mark it failed).
        if direct_windows:
            windows = list(direct_windows)
            error = None
        elif direct_attempted:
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
                "direct per-account usage unavailable: %s" % direct_failure
                if direct_failure
                else "direct per-account usage unavailable"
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
            accounts.append(AccountSnapshot(home, tuple(), None, error or "no known policy windows"))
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
                    home, tuple(windows), now, None, _parse_reset_credits(usage)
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
        blind_active_switch=bool(raw.get("blindActiveSwitch", True)),
        blind_active_ticks=int(raw.get("blindActiveTicks", 1)),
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
        **_redeem_config(raw.get("redeem", {})),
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


def _codex_app_home(config: Any) -> Optional[str]:
    """Resolve `codex.appHome` — the home the ChatGPT desktop app owns.

    Returns None when unset, so the whole feature is off by default. Resolved the
    same way as `homes` so a tilde or a trailing slash can never make the
    comparison miss and look like the feature simply doing nothing.
    """
    raw = config.get("appHome") if isinstance(config, dict) else None
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return str(Path(raw.strip()).expanduser().resolve())
    except (OSError, RuntimeError):
        return None


def _redeem_config(raw: Any) -> Dict[str, Any]:
    """Map the optional `redeem` config block; defaults keep auto-redeem OFF."""
    if not isinstance(raw, dict):
        raw = {}
    return {
        "redeem_enabled": bool(raw.get("enabled", False)),
        "redeem_starvation": bool(raw.get("starvation", True)),
        "redeem_expiry_harvest": bool(raw.get("expiryHarvest", True)),
        "redeem_reserve": int(raw.get("reserve", 0)),
        "redeem_starvation_breach_reserve": bool(raw.get("starvationBreachReserve", True)),
        "redeem_starvation_pct": _cfg_num(raw, "starvationPct", 99),
        "redeem_harvest_min_weekly_pct": _cfg_num(raw, "harvestMinWeeklyPct", 15),
        "redeem_expiry_notify_seconds": _cfg_num(raw, "expiryNotifyHours", 24) * 3600.0,
        "redeem_expiry_safety_lead_seconds": _cfg_num(raw, "expirySafetyLeadMinutes", 60) * 60.0,
        "redeem_request_margin_seconds": _cfg_num(raw, "requestMarginSeconds", 300),
        "redeem_cooldown_seconds": _cfg_num(raw, "cooldownSeconds", 3600),
    }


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
    elif isinstance(decision, RedeemDecision):
        value["kind"] = "redeem"
    else:
        value["kind"] = "none"
    value["at"] = now
    value["atIso"] = utc_stamp(now)
    value["dryRun"] = dry_run
    return value


def decision_attr(decision: Decision, name: str, default: Any = None) -> Any:
    return getattr(decision, name, default)


WACLI_BIN = "/opt/homebrew/bin/wacli"
WACLI_ACCOUNT = "me"
_WACLI_SELF_JID: Dict[str, Any] = {"jid": None, "at": 0.0}
_WACLI_JID_TTL = 3600.0
# Only the linked device's OWN jid is ever a valid recipient. Anything else
# would message another person.
_WACLI_SELF_RE = re.compile(r"Authenticated as\s+(\d+@s\.whatsapp\.net)")


def _wacli_self_jid(now: float, log: "Log") -> Optional[str]:
    """The linked device's own JID — i.e. owner messaging himself.

    Resolved from wacli at send time rather than hardcoded: if the phone is
    ever re-paired under a different number, a baked-in constant would keep
    sending to a number that is no longer his. Read-only, so it can never
    disturb a sync in progress.
    """
    cached = _WACLI_SELF_JID
    if cached["jid"] and now - float(cached["at"]) < _WACLI_JID_TTL:
        return str(cached["jid"])
    code, out, _ = run_command(
        [WACLI_BIN, "--account", WACLI_ACCOUNT, "--read-only", "auth", "status"],
        timeout=20,
    )
    if code != 0:
        return None
    match = _WACLI_SELF_RE.search(out or "")
    if not match:
        # "Not authenticated" lands here. Never guess a recipient.
        return None
    cached["jid"], cached["at"] = match.group(1), now
    return match.group(1)


def _whatsapp_alert(message: str, now: float, log: "Log") -> bool:
    """Send one alert to owner's own WhatsApp. Never raises.

    An alerting failure must never take down account switching, so every error
    path here degrades to a log line. The macOS banner still fires either way.
    """
    if not os.path.exists(WACLI_BIN):
        return False
    try:
        jid = _wacli_self_jid(now, log)
        if not jid:
            log.write("WhatsApp alert skipped: wacli not authenticated "
                      "(run: wacli --account me auth)", "WARN")
            return False
        code, _, err = run_command(
            [WACLI_BIN, "--account", WACLI_ACCOUNT, "send", "text",
             "--to", jid, "--message", message, "--no-preview"],
            timeout=90,
        )
        if code != 0:
            log.write("WhatsApp alert FAILED rc=%s %s" % (code, (err or "").strip()[:200]), "WARN")
            return False
        log.write("WhatsApp alert sent to self: %s" % message.splitlines()[0][:120])
        return True
    except Exception as exc:  # noqa: BLE001 - alerting must never break a tick
        log.write("WhatsApp alert raised: %r" % (exc,), "WARN")
        return False


def notify(
    message: str,
    key: str,
    state: Dict[str, Any],
    now: float,
    log: Log,
    rotation: bool = False,
    whatsapp: bool = False,
) -> bool:
    """Raise an alert. A macOS banner always; WhatsApp only when asked.

    `whatsapp` is opt-in per call site ON PURPOSE. Routine rotations and
    switches also come through here — several per hour — and pushing those to a
    phone would train the owner to ignore the channel, so only the alerts that
    require HUMAN ACTION (a dead login, an invisible account, a downgraded plan)
    set it. Those are precisely the ones a macOS banner loses when nobody is at
    the desk, which is how a dead account went unnoticed for 11 days.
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
    script_message = message.replace("\\", "\\\\").replace('"', '\\"')
    script = 'display notification "%s" with title "subswitch" sound name "Sosumi"' % script_message
    code, _, stderr = run_command(["osascript", "-e", script], timeout=10)
    delivered = code == 0
    if not delivered:
        log.write("notification failed key=%s error=%s" % (key, stderr.strip()), "WARN")
    # Historical context removed
    # proved unreliable, so it must not gate the one that reaches a phone.
    if whatsapp:
        # For a phone-designated alert the PHONE is the delivery; the banner is a
        # Historical context removed
        # silently degraded every phone alert to desk-only while the 6h clock
        # advanced — two desk banners in 12 hours for a dead login, and the
        # 15-minute retry never engaged because callers were told it landed.
        #
        # Deliberately NOT `banner and phone`: a failing banner must never gate
        # the channel that reaches a phone, which is the whole reason this call
        # site opts in.
        delivered = _whatsapp_alert(message, now, log)
    # Historical context removed
    # Stamping regardless left the dedupe clock frozen, turning one dead account
    # into an alert attempt every 60s.
    if delivered:
        state["notifications"][key] = now
    # Reported so a caller's own re-alert clock is only advanced by a message
    # that actually reached someone. Stamping unconditionally re-created, one
    # layer up, the frozen-clock bug the dedupe above was written to fix.
    return delivered


def ensure_computer_use_enabled(log: Log, state: Dict[str, Any], now: float) -> bool:
    """Re-enable the computer-use MCP server without reformatting config.toml.

    Codex app updates have occasionally flipped this one capability off.  This
    deliberately works on the text rather than parsing and reserializing TOML:
    only an ``enabled = false`` line in the exact computer-use section may be
    changed, and every other byte remains intact.
    """

    global MISSING_COMPUTER_USE_SECTION_LOGGED
    path = Path("~/.codex/config.toml").expanduser()
    try:
        # newline="" is essential: read_text() uses universal-newline mode,
        # which would silently turn CRLF config files into LF files.
        with path.open("r", encoding="utf-8", newline="") as handle:
            content = handle.read()
        mode = path.stat().st_mode & 0o777
    except OSError as error:
        log.write("computer-use config guard could not read %s: %s" % (path, error), "WARN")
        return False

    section_start: Optional[int] = None
    lines = content.splitlines(keepends=True)
    for index, line in enumerate(lines):
        if line.rstrip("\r\n") == "[mcp_servers.computer-use]":
            section_start = index + 1
            break
    if section_start is None:
        if not MISSING_COMPUTER_USE_SECTION_LOGGED:
            log.write(
                "computer-use config guard: [mcp_servers.computer-use] section absent; no edit",
                "WARN",
            )
            MISSING_COMPUTER_USE_SECTION_LOGGED = True
        return False

    for index in range(section_start, len(lines)):
        line = lines[index]
        bare = line.rstrip("\r\n")
        if bare.startswith("["):
            break
        if bare == "enabled = false":
            newline = "\r\n" if line.endswith("\r\n") else "\n" if line.endswith("\n") else ""
            lines[index] = "enabled = true" + newline
            try:
                atomic_write(path, "".join(lines), mode=mode)
            except OSError as error:
                log.write("computer-use config guard could not write %s: %s" % (path, error), "ERROR")
                return False
            log.write("COMPUTER-USE CONFIG GUARD: enabled = false -> enabled = true", "WARN")
            notify(
                "computer-use was disabled (app update?) — re-enabled automatically",
                "config-guard",
                state,
                now,
                log,
            )
            return True
    return False


COMPUTER_USE_APPROVALS = Path(
    "~/Library/Group Containers/2DC432GLL2.com.openai.sky.CUAService/Library/"
    "Application Support/Software/ComputerUseAppApprovals.json"
).expanduser()
_BUNDLE_TAIL = (
    "Codex Computer Use.app/Contents/SharedSupport/"
    "SkyComputerUseClient.app/Contents/MacOS/SkyComputerUseClient"
)
# The Codex CLI moved the bundle out of the versioned plugin cache and into a
# Historical context removed
# now holds only assets/bin/scripts/skills, so globbing it alone reported EVERY
# Historical context removed
# — a canary that cries wolf every tick is worse than no canary, because a real
# breakage becomes indistinguishable from the noise.
COMPUTER_USE_BUNDLE_GLOBS = (
    "computer-use/" + _BUNDLE_TAIL,
    "plugins/cache/openai-bundled/computer-use/*/" + _BUNDLE_TAIL,
)


def check_computer_use_ready(
    config: Dict[str, Any], state: Dict[str, Any], now: float, log: Log,
    notifications_enabled: bool = True,
) -> bool:
    """Cheap structural canary for computer-use — no LLM, runs every tick.

    Computer-use survives account swaps as long as three things hold: the MCP is
    enabled (handled by ensure_computer_use_enabled), the plugin bundle exists,
    and Chrome is approved in the headless CUA store. An app update or a TCC
    reset can break the latter two silently; this surfaces them with the fix.
    The full end-to-end LLM probe (bin/probe-computer-use.sh) is scheduled by
    bin/heartbeat.sh when something that can invalidate the grant changes
    because it costs tokens; this catches the structural breakages for free.
    """
    if not config.get("computerUseCanary", True):
        return True
    ok = True
    homes = [str(Path(h).expanduser().resolve()) for h in (config.get("homes") or [])]
    if not homes:
        homes = [str((Path.home() / ".codex").resolve())]
    # Every switch-eligible home must have the bundle — a home missing it would
    # break computer-use the moment failover lands there.
    for home in homes:
        if not any(list(Path(home).glob(pattern)) for pattern in COMPUTER_USE_BUNDLE_GLOBS):
            ok = False
            message = "computer-use bundle missing under %s — reopen the Codex app to reinstall it" % home
            log.write("COMPUTER-USE CANARY: %s" % message, "WARN")
            if notifications_enabled:
                notify(message, "cu-canary:bundle:%s" % home, state, now, log)
    # The approval store lives under ~/Library/Group Containers, which a launchd
    # daemon cannot read without Full Disk Access. Fail OPEN when the file is
    # unreadable (unknown, not a defect) — only alarm when it reads cleanly AND
    # Chrome is genuinely absent, which is the real "re-grant needed" signal.
    try:
        with COMPUTER_USE_APPROVALS.open("r", encoding="utf-8") as handle:
            store = json.load(handle)
        # A syntactically valid non-object ([], null, ...) is corrupt, not fatal.
        identifiers = store.get("approvedBundleIdentifiers") or [] if isinstance(store, dict) else []
    except OSError:
        identifiers = None  # cannot tell — do not alarm
    except ValueError:
        identifiers = []  # readable but corrupt → treat as not approved
    if identifiers is not None and "com.google.Chrome" not in identifiers:
        ok = False
        message = (
            "computer-use: Chrome is NOT approved (TCC/CUA store) — re-grant by "
            "running a computer-use action once and approving Chrome"
        )
        log.write("COMPUTER-USE CANARY: %s" % message, "WARN")
        if notifications_enabled:
            notify(message, "cu-canary:approval", state, now, log)
    return ok


def atomic_pointer(target: str) -> None:
    atomic_write(CONFIG_ROOT / "codex-current", target + "\n")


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
        atomic_pointer(target)
        log.write("Codex pointer switched target=%s" % target)
        return True
    log.write("unknown switch provider=%s" % provider, "ERROR")
    return False


CONSUME_URL = "https://chatgpt.com/backend-api/wham/rate-limit-reset-credits/consume"
# Short backoff before re-POSTing the same (deterministic-UUID) request after an
# ambiguous outcome, so a persistent 429/5xx isn't hammered every tick.
REDEEM_AMBIGUOUS_BACKOFF = 300.0


def execute_redeem(
    decision: RedeemDecision, enforce: bool, state: Dict[str, Any], now: float,
    log: Log, notifications_enabled: bool = True,
) -> str:
    """Consume one reset credit. Returns one of:
      'spent'            — reset/already_redeemed: record the spend (+cooldown).
      'ambiguous'        — 401/429/5xx/timeout: request may have reached the
                           server; retry the SAME deterministic UUID after a
                           short backoff (server de-dupes).
      'failed_not_spent' — local validation, hard 4xx, nothing_to_reset,
                           no_credit, unknown code: nothing was consumed. Do NOT
                           mark redeemed (that would strand a still-valid credit);
                           back off and retry later.
      'dryrun'           — enforce is False; no POST, no state change.

    Only 'spent' is a real consumption. Dry-run is checked BEFORE credentials so
    an unreadable auth.json can never mutate spend state. Contract (Sol review):
    POST wham consume, Bearer + ChatGPT-Account-ID, {redeem_request_id, credit_id}.
    """
    home = decision.account_id
    label = os.path.basename(home)
    if not enforce:
        log.write("DRY-RUN redeem home=%s credit=%s" % (home, decision.credit_id))
        return "dryrun"

    try:
        with (Path(home) / "auth.json").open("r", encoding="utf-8") as handle:
            tokens = json.load(handle).get("tokens") or {}
    except (OSError, ValueError) as error:
        log.write("redeem: cannot read auth for %s: %s" % (home, error), "WARN")
        return "failed_not_spent"
    access, account_id = tokens.get("access_token"), tokens.get("account_id")
    if not access or not account_id:
        log.write("redeem: missing token/account_id for %s" % home, "WARN")
        return "failed_not_spent"

    # Guard the reauth race: the credit was observed under the account the
    # identity guard recorded THIS tick. If auth.json now holds a different
    # account, the home was re-logged between collection and now — refuse rather
    # than send one account's credit with another account's token.
    observed = (state.get("codexIdentities", {}).get(home) or {}).get("accountId")
    if observed and str(observed) != str(account_id):
        log.write(
            "redeem: account changed for %s (%s -> %s) — refusing" % (home, observed, account_id),
            "WARN",
        )
        return "failed_not_spent"

    body = json.dumps(
        {"redeem_request_id": decision.idempotency_key, "credit_id": decision.credit_id}
    ).encode("utf-8")
    request = urllib.request.Request(
        CONSUME_URL, data=body, method="POST",
        headers={
            "Authorization": "Bearer %s" % access,
            "ChatGPT-Account-ID": str(account_id),
            "User-Agent": "subswitch/1.0",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            data = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        if error.code == 401 or error.code == 429 or 500 <= error.code < 600:
            log.write("redeem: HTTP %s for %s — ambiguous, retry same UUID" % (error.code, home), "WARN")
            return "ambiguous"
        log.write("redeem: HTTP %s for %s — not spent, backing off" % (error.code, home), "ERROR")
        if notifications_enabled:
            notify("reset-credit redeem failed (HTTP %s) on %s" % (error.code, label),
                   "redeem-fail:%s" % decision.credit_id, state, now, log)
        return "failed_not_spent"
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as error:
        log.write("redeem: transport error for %s: %s — ambiguous, retry same UUID" % (home, error), "WARN")
        return "ambiguous"

    code = str(data.get("code") or "")
    windows = data.get("windows_reset")
    if code in ("reset", "already_redeemed"):
        message = "redeemed a reset credit on %s (%s, windows_reset=%s)" % (label, code, windows)
        log.write("REDEEM OK: %s" % message, "WARN")
        if notifications_enabled:
            notify("subswitch " + message, "redeem-ok:%s" % decision.credit_id, state, now, log, rotation=True)
        if code == "reset" and (windows is None or windows <= 0):
            log.write("redeem: WARNING windows_reset=%s — may not have freed a window" % windows, "WARN")
        return "spent"
    log.write("redeem: outcome=%s on %s — not spent; refetch next tick" % (code or "?", home), "WARN")
    if notifications_enabled:
        notify("reset-credit redeem returned '%s' on %s" % (code or "?", label),
               "redeem-noop:%s" % decision.credit_id, state, now, log)
    return "failed_not_spent"


def pane_message_offset(capture: str, history_size: int) -> Optional[str]:
    lines = capture.splitlines()
    matching = [index for index, line in enumerate(lines) if USAGE_LIMIT_TEXT in line]
    if not matching:
        return None
    # -S -40 begins at roughly history_size-40. Combining that origin with
    # the captured line index stays stable as the same history line scrolls.
    absolute_line = max(0, history_size - 40) + matching[-1]
    return hashlib.sha256(str(absolute_line).encode("ascii")).hexdigest()


def cmux_message_fingerprint(capture: str) -> Optional[str]:
    matching = [line.strip() for line in capture.splitlines() if USAGE_LIMIT_TEXT in line]
    if not matching:
        return None
    return hashlib.sha256(matching[-1].encode("utf-8")).hexdigest()


ROLLOUT_ID_RE = re.compile(
    r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})\.jsonl$"
)


def _pane_process_tree(pane_pid: str) -> List[str]:
    pids = [pane_pid]
    frontier = [pane_pid]
    for _ in range(3):
        children: List[str] = []
        for pid in frontier:
            code, out, _ = run_command(["pgrep", "-P", pid], timeout=5)
            if code == 0:
                children.extend(out.split())
        if not children:
            break
        pids.extend(children)
        frontier = children
    return pids


def _proc_start_epoch(pid: str, now: float) -> Optional[float]:
    code, out, _ = run_command(["ps", "-o", "etime=", "-p", pid], timeout=5)
    text = out.strip()
    if code != 0 or not text:
        return None
    days = 0
    if "-" in text:
        day_part, text = text.split("-", 1)
        try:
            days = int(day_part)
        except ValueError:
            return None
    try:
        fields = [int(part) for part in text.split(":")]
    except ValueError:
        return None
    while len(fields) < 3:
        fields.insert(0, 0)
    return now - (days * 86400 + fields[0] * 3600 + fields[1] * 60 + fields[2])


def match_rollout_by_birth(
    candidates: Sequence[Tuple[str, float]], start_epoch: float
) -> Optional[str]:
    """Return the unique session id born within the pane-start window.

    Refusing on ambiguity is deliberate: resuming the WRONG session (e.g. a
    concurrent goal-runner's) is far worse than not resuming at all.
    """

    matches = [
        session_id
        for session_id, born_at in candidates
        if start_epoch - 30.0 <= born_at <= start_epoch + 180.0
    ]
    if len(matches) == 1:
        return matches[0]
    return None


def pane_codex_session(pane_pid: str, now: float) -> Optional[str]:
    """Identify the codex session id owned by a tmux pane's process tree."""

    pids = _pane_process_tree(pane_pid)
    # Precise path: a rollout file held open by the process (mid-turn).
    for pid in pids:
        code, out, _ = run_command(["lsof", "-p", pid, "-Fn"], timeout=10)
        if code != 0:
            continue
        for line in out.splitlines():
            if line.startswith("n") and "/sessions/" in line and line.endswith(".jsonl"):
                found = ROLLOUT_ID_RE.search(line)
                if found:
                    return found.group(1)
    # Fallback: unique rollout file whose creation time matches process start.
    start_epoch = None
    for pid in pids:
        epoch = _proc_start_epoch(pid, now)
        if epoch is not None:
            start_epoch = epoch if start_epoch is None else max(start_epoch, epoch)
    if start_epoch is None:
        return None
    sessions_root = Path.home() / ".codex" / "sessions"
    candidates: List[Tuple[str, float]] = []
    for day_offset in (0, 86400):
        moment = datetime.fromtimestamp(now - day_offset)
        day_dir = sessions_root / moment.strftime("%Y") / moment.strftime("%m") / moment.strftime("%d")
        if not day_dir.is_dir():
            continue
        for rollout in day_dir.glob("rollout-*.jsonl"):
            found = ROLLOUT_ID_RE.search(rollout.name)
            if not found:
                continue
            try:
                born_at = rollout.stat().st_birthtime
            except (OSError, AttributeError):
                continue
            candidates.append((found.group(1), born_at))
    return match_rollout_by_birth(candidates, start_epoch)


def scan_codex_panes(state: Dict[str, Any], now: float, log: Log) -> List[Dict[str, str]]:
    code, stdout, stderr = run_command(
        [
            "tmux",
            "list-panes",
            "-a",
            "-F",
            "#{pane_id}\t#{pane_current_command}\t#{pane_pid}\t#{history_size}",
        ],
        timeout=10,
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
    hits: List[Dict[str, str]] = []
    seen = set()
    for line in stdout.splitlines():
        parts = line.split("\t", 3)
        # codex 0.144.4+ processes report the raw binary name, truncated by
        # tmux (e.g. "codex-aarch64-a" for codex-aarch64-apple-darwin), so an
        # exact match on "codex" misses real sessions.
        if len(parts) != 4 or not parts[1].startswith("codex"):
            continue
        pane = parts[0]
        pane_pid = parts[2]
        try:
            history_size = int(parts[3])
        except ValueError:
            history_size = 0
        seen.add(pane)
        capture_code, capture, capture_error = run_command(
            ["tmux", "capture-pane", "-p", "-S", "-40", "-t", pane], timeout=10
        )
        if capture_code != 0:
            log.write("tmux capture failed pane=%s error=%s" % (pane, capture_error.strip()), "WARN")
            continue
        fingerprint = pane_message_offset(capture, history_size)
        pane_state = state["panes"].setdefault(pane, {})
        if fingerprint is None:
            pane_state.pop("messageFingerprint", None)
            continue
        # Mark the message seen at scan time: one usage-limit message yields
        # exactly one hard-limit signal + resume attempt, no matter how long
        # it lingers in the pane scrollback (prevents pointer ping-pong).
        if pane_state.get("messageFingerprint") == fingerprint:
            continue
        pane_state["messageFingerprint"] = fingerprint
        session_id = pane_codex_session(pane_pid, now)
        if session_id is None:
            log.write(
                "usage-limit pane %s: could not pin its codex session id; refusing auto-resume"
                % pane,
                "ERROR",
            )
        hits.append({
            "pane": pane, "fingerprint": fingerprint, "sessionId": session_id or "",
            "home": _pane_codex_home(pane_pid) or "",
        })
    for pane in list(state["panes"]):
        if not pane.startswith("cmux:") and pane not in seen:
            del state["panes"][pane]
    return hits


def cmux_binary() -> str:
    return CMUX_APP_BIN if Path(CMUX_APP_BIN).is_file() else "cmux"


def cmux_env() -> Dict[str, str]:
    """Environment for cmux socket calls from the launchd context.

    The socket path is deterministic (cmux-<uid>.sock) and the password-mode
    secret lives in a 0600 file OUTSIDE the repo. Requires cmux >= 0.64.19
    (socketControlMode = password); older servers refuse non-cmux peers.
    """

    environment = os.environ.copy()
    environment.setdefault(
        "CMUX_SOCKET_PATH",
        str(Path.home() / ".local" / "state" / "cmux" / ("cmux-%d.sock" % os.getuid())),
    )
    secret_path = CONFIG_ROOT / "cmux-socket-password"
    try:
        secret = secret_path.read_text(encoding="utf-8").strip()
        if secret:
            environment.setdefault("CMUX_SOCKET_PASSWORD", secret)
    except OSError:
        pass
    return environment


def _cmux_codex_process(processes: Sequence[Dict[str, Any]]) -> Tuple[bool, Optional[str]]:
    for process in processes:
        name = str(process.get("name") or "").rsplit("/", 1)[-1]
        if name.startswith("codex"):
            pid = process.get("pid")
            if isinstance(pid, int) and not isinstance(pid, bool):
                return True, str(pid)
            if isinstance(pid, str) and pid.isdigit():
                return True, pid
            return True, None
        children = process.get("children")
        if isinstance(children, list):
            found, pid = _cmux_codex_process(
                [item for item in children if isinstance(item, dict)]
            )
            if found:
                return found, pid
    return False, None


def _cmux_top_surfaces(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    surfaces: List[Dict[str, Any]] = []
    windows = payload.get("windows") if isinstance(payload.get("windows"), list) else []
    for window in windows:
        if not isinstance(window, dict):
            continue
        workspaces = window.get("workspaces") if isinstance(window.get("workspaces"), list) else []
        for workspace in workspaces:
            if not isinstance(workspace, dict):
                continue
            panes = workspace.get("panes") if isinstance(workspace.get("panes"), list) else []
            for pane in panes:
                if not isinstance(pane, dict):
                    continue
                raw_surfaces = pane.get("surfaces") if isinstance(pane.get("surfaces"), list) else []
                surfaces.extend(item for item in raw_surfaces if isinstance(item, dict))
    return surfaces


def scan_cmux_codex_surfaces(
    state: Dict[str, Any], now: float, log: Log
) -> List[Dict[str, str]]:
    binary = cmux_binary()
    code, stdout, stderr = run_command(
        [binary, "--json", "top", "--all", "--processes"], timeout=15, env=cmux_env()
    )
    if code != 0:
        log.write("cmux surface scan skipped: %s" % stderr.strip(), "WARN")
        return []
    try:
        payload = json.loads(stdout)
    except ValueError as error:
        log.write("cmux surface scan returned invalid JSON: %s" % error, "WARN")
        return []
    if not isinstance(payload, dict):
        log.write("cmux surface scan returned a non-object payload", "WARN")
        return []

    hits: List[Dict[str, str]] = []
    seen = set()
    for surface in _cmux_top_surfaces(payload):
        processes = surface.get("processes")
        if not isinstance(processes, list):
            continue
        is_codex, process_pid = _cmux_codex_process(
            [item for item in processes if isinstance(item, dict)]
        )
        if not is_codex:
            continue
        surface_handle = str(surface.get("id") or surface.get("ref") or "")
        if not surface_handle:
            log.write("cmux Codex surface has no usable id/ref; skipping", "WARN")
            continue
        pane_key = "cmux:%s" % surface_handle
        seen.add(pane_key)
        capture_code, capture, capture_error = run_command(
            [binary, "read-screen", "--surface", surface_handle, "--scrollback", "--lines", "200"],
            timeout=10,
        )
        if capture_code != 0:
            log.write(
                "cmux capture failed surface=%s error=%s"
                % (surface_handle, capture_error.strip()),
                "WARN",
            )
            continue
        fingerprint = cmux_message_fingerprint(capture)
        pane_state = state["panes"].setdefault(pane_key, {})
        if fingerprint is None:
            pane_state.pop("messageFingerprint", None)
            continue
        if pane_state.get("messageFingerprint") == fingerprint:
            continue
        pane_state["messageFingerprint"] = fingerprint
        session_id = pane_codex_session(process_pid, now) if process_pid else None
        if session_id is None:
            log.write(
                "usage-limit cmux surface %s: could not pin its codex session id; "
                "refusing auto-resume" % surface_handle,
                "ERROR",
            )
        hits.append(
            {
                "pane": pane_key,
                "surface": surface_handle,
                "transport": "cmux",
                "fingerprint": fingerprint,
                "sessionId": session_id or "",
                "home": (_pane_codex_home(process_pid) or "") if process_pid else "",
            }
        )
    for pane in list(state["panes"]):
        if pane.startswith("cmux:") and pane not in seen:
            del state["panes"][pane]
    return hits


def healthy_codex_target(
    result: PolicyResult, preferred: Optional[str]
) -> Optional[str]:
    """Best account to resume a walled Codex session onto.

    Prefers a strictly-healthy account; when none exists (all red), falls back
    to the best red-but-serviceable one (5h not spent) — mirroring the policy's
    escape target — so an all-red usage-limit event still resumes the pane
    instead of stranding it.
    """
    healthy = [
        (account.score, account.account_id)
        for account in result.accounts
        if account.healthy and account.score is not None
    ]
    if not healthy:
        healthy = [
            (account.score, account.account_id)
            for account in result.accounts
            if account.known and account.score is not None and not account.fully_blocked
        ]
    if not healthy:
        return None
    if preferred is not None and any(item[1] == preferred for item in healthy):
        return preferred
    return min(healthy)[1]


CODEX_TUI_PROCESS_PATTERN = "codex-aarch64|/opt/homebrew/bin/codex"
CODEX_EXEC_RE = re.compile(
    r"(?:^|\s)(?:\S*/)?(?:codex|codex-aarch64\S*)\s+exec(?:\s|$)"
)
CODEX_HOME_RE = re.compile(r"(?:^|\s)CODEX_HOME=([^\s]+)")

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
    `cswap` missing from PATH or crashing, a locked keychain, an upgrade banner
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
    configured = len(config.get("homes") or [])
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
        "no home produced a reading — check `codex.homes`"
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
    live_homes = {
        str(Path(item).expanduser().resolve()) for item in (config.get("homes") or [])
    }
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


def _process_codex_home(command: str) -> str:
    match = CODEX_HOME_RE.search(command)
    raw = match.group(1) if match else str(Path.home() / ".codex")
    return str(Path(raw).expanduser().resolve())


def _pane_codex_home(pane_pid: str) -> Optional[str]:
    """The CODEX_HOME the codex process inside a pane runs under (its account).

    A walled session's usage-limit message is that account's — not the current
    pointer's. Attributing the hit to its own home lets the tick avoid
    force-switching an unrelated, healthy active account.

    The actual codex CHILD is identified by its executable name (``comm``), not
    by a substring of the environment — otherwise a shell ancestor whose env
    merely contains ``CODEX_HOME=`` would be matched first and mis-attribute the
    home. The env is read (``ps eww``) only for that confirmed codex process.
    """
    for pid in _pane_process_tree(pane_pid):
        comm_code, comm, _ = run_command(["ps", "-o", "comm=", "-p", pid], timeout=5)
        if comm_code != 0 or "codex" not in comm.rsplit("/", 1)[-1].lower():
            continue
        env_code, command, _ = run_command(["ps", "eww", "-o", "command=", "-p", pid], timeout=5)
        if env_code == 0:
            return _process_codex_home(command)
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
    code, stdout, stderr = run_command(
        ["pgrep", "-f", CODEX_TUI_PROCESS_PATTERN], timeout=10
    )
    if code not in (0, 1):
        log.write("Codex process scan skipped: %s" % stderr.strip(), "WARN")
        return
    live_pids = {pid for pid in stdout.split() if pid.isdigit()} if code == 0 else set()
    for pid in list(tracked):
        if pid not in live_pids:
            del tracked[pid]

    if not config.get("walledProcessNotify", True):
        return

    evaluations = {account.account_id: account for account in result.accounts}
    for pid in sorted(live_pids, key=int):
        if pid in tracked:
            continue
        command_code, command, command_error = run_command(
            ["ps", "eww", "-o", "command=", "-p", pid], timeout=10
        )
        if command_code != 0 or not command.strip():
            log.write(
                "Codex process inspect failed pid=%s error=%s"
                % (pid, command_error.strip()),
                "WARN",
            )
            continue
        if CODEX_EXEC_RE.search(command):
            continue
        home = _process_codex_home(command)
        evaluation = evaluations.get(home)
        observed_hard_limit = snapshot.hard_limit_observed and home == snapshot.active_account_id
        if evaluation is None or not (evaluation.hard_limit or observed_hard_limit):
            continue
        start_epoch = _proc_start_epoch(pid, now)
        if start_epoch is None or now - start_epoch <= 300.0:
            continue
        message = (
            "codex session pid %s (home %s) is on a walled account — "
            "redeem a reset credit or restart it on a fresh account"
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
        transport = hit.get("transport") or "tmux"
        subject = hit.get("surface") or pane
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
                % ("surface" if transport == "cmux" else "pane", subject),
                "ERROR",
            )
            notify(
                "Codex %s %s hit its usage limit; could not pin its session — resume it manually."
                % ("cmux surface" if transport == "cmux" else "pane", subject),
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
        if transport == "cmux":
            binary = cmux_binary()
            steps = [
                ([binary, "send-key", "--surface", subject, "ctrl+c"], 1.0),
                ([binary, "send-key", "--surface", subject, "ctrl+c"], 2.0),
                (
                    [
                        binary,
                        "respawn-pane",
                        "--surface",
                        subject,
                        "--command",
                        "%s resume %s" % (shim, session_id),
                    ],
                    1.0,
                ),
            ]
        else:
            steps = [
                (["tmux", "set-option", "-p", "-t", pane, "remain-on-exit", "on"], 0.5),
                (["tmux", "send-keys", "-t", pane, "C-c"], 1.0),
                (["tmux", "send-keys", "-t", pane, "C-c"], 2.0),
                (["tmux", "respawn-pane", "-k", "-t", pane, "%s resume %s" % (shim, session_id)], 1.0),
                (["tmux", "set-option", "-p", "-t", pane, "remain-on-exit", "off"], 0.0),
            ]
        completed = True
        step_env = cmux_env() if transport == "cmux" else None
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
                    % ("cmux surface" if transport == "cmux" else "pane", subject),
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
    if config.get("claude", {}).get("enabled", True):
        claude_config = dict(config.get("claude") or {})
        claude_config["_notifyEnabled"] = bool(config.get("notify", True))
        snapshots["claude"] = collect_claude(claude_config, now, log, state)
        if config["claude"].get("identityGuard", True):
            guard_claude_identities(state, now, log, bool(config.get("notify", True)))
        scan_invisible_claude_accounts(
            config["claude"], state, snapshots["claude"], now, log, bool(config.get("notify", True))
        )
        scan_unusable_claude_fleet(
            config["claude"], state, snapshots["claude"], now, log, bool(config.get("notify", True))
        )
    if config.get("codex", {}).get("enabled", True):
        if config["codex"].get("configGuard", True):
            ensure_computer_use_enabled(log, state, now)
        check_computer_use_ready(
            config["codex"], state, now, log, bool(config.get("notify", True))
        )
        pane_hits = scan_codex_panes(state, now, log)
        watcher = config["codex"].get("watcher", {})
        if watcher.get("cmux", True):
            pane_hits.extend(scan_cmux_codex_surfaces(state, now, log))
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
                for account in snapshots["claude"].accounts
            ) or any(key == "codex|%s" % account.account_id for account in codex.accounts)
        ])
        # Refresh auth backups AFTER collection so we capture the freshest
        # single-use token if collection triggered a refresh this tick — but
        # Historical context removed
        errored_homes = frozenset(
            account.account_id for account in codex.accounts if account.error
        )
        backup_codex_auth_pass(config["codex"], log, errored_homes)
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

    # AFTER both snapshots exist. Called before the Codex block, `snapshots`
    # carried no "codex" key at all, so that branch was unreachable code — the
    # same P0 this alarm was written to kill, alive for the provider that
    # switches by writing a pointer.
    scan_unlanded_switches(config, state, snapshots, now, log, bool(config.get("notify", True)))

    tick_decisions: List[Dict[str, Any]] = []
    codex_switched = False
    codex_switch_target: Optional[str] = None
    codex_redeemed = False
    results: Dict[str, PolicyResult] = {}
    for provider, snapshot in snapshots.items():
        current_state = policy_state(state["providers"].get(provider, {}))
        provider_config = policy_config(config[provider])

        # Reset-credit redemption runs first and is decoupled from switching:
        # a redeem this tick restores an account, and the NEXT tick's fresh
        # usage drives the switch (never redeem-and-switch off a stale snapshot).
        redeem_marks_credits: Dict[str, float] = {}
        redeem_marks_accounts: Dict[str, float] = {}
        redeem_marks_backoff: Dict[str, float] = {}
        redeem_executed = False
        credit_decisions: Tuple[Decision, ...] = tuple()
        if snapshot.accounts and any(a.reset_credits for a in snapshot.accounts):
            credit_decisions, current_state = evaluate_credits(
                snapshot, provider_config, current_state, now
            )
            for decision in credit_decisions:
                tick_decisions.append(decision_json(decision, now, not enforce))
                if isinstance(decision, RedeemDecision):
                    outcome = execute_redeem(
                        decision, enforce, state, now, log, bool(config.get("notify", True))
                    )
                    if outcome == "spent":
                        redeem_executed = True
                        redeem_marks_credits[decision.credit_id] = now
                        redeem_marks_accounts[decision.account_id] = now
                    elif outcome == "ambiguous":
                        redeem_executed = True
                        redeem_marks_backoff[decision.credit_id] = now + REDEEM_AMBIGUOUS_BACKOFF
                    elif outcome == "failed_not_spent":
                        # Nothing was consumed and the POST hit no server-state
                        # change, so the snapshot is still valid — do NOT suppress
                        # this tick's switch; only back the credit off.
                        redeem_marks_backoff[decision.credit_id] = (
                            now + provider_config.redeem_cooldown_seconds
                        )
                elif isinstance(decision, NotifyDecision) and config.get("notify", True):
                    notify(decision.message, "%s:%s" % (provider, decision.key), state, now, log)
        if redeem_executed and provider == "codex":
            codex_redeemed = True

        result = evaluate(snapshot, current_state, provider_config, now)
        results[provider] = result
        # evaluate() rebuilds PolicyState without the redemption fields; carry
        # them forward, folding in this tick's spend / backoff bookkeeping.
        next_state = dataclasses.replace(
            result.next_state,
            last_redeem_at={**current_state.last_redeem_at, **redeem_marks_accounts},
            redeemed_credits={**current_state.redeemed_credits, **redeem_marks_credits},
            redeem_backoff={**current_state.redeem_backoff, **redeem_marks_backoff},
        )
        switch_failed = False
        for decision in result.decisions:
            entry = decision_json(decision, now, not enforce)
            tick_decisions.append(entry)
            prefix = "DRY-RUN " if not enforce else ""
            if isinstance(decision, SwitchDecision):
                # A redemption this tick used pre-redemption usage; do not act on
                # a switch computed from that stale snapshot. Preserve state (via
                # switch_failed) so next tick decides on fresh usage.
                if redeem_executed:
                    log.write("switch suppressed after redeem this tick provider=%s" % provider)
                    switch_failed = True
                    continue
                switched = execute_switch(decision, enforce, log)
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
        target = healthy_codex_target(results["codex"], codex_switch_target)
        pointer_switched = codex_switched
        current = snapshots["codex"].active_account_id
        # A redemption this tick used pre-redemption telemetry; don't move the
        # pointer off that stale evaluation (mirrors the policy switch suppression).
        if target is not None and target != current and not pointer_switched and not codex_redeemed:
            prefix = "DRY-RUN " if not enforce else ""
            log.write("%swatcher pointer rotation target=%s" % (prefix, target))
            if enforce:
                atomic_pointer(target)
                pointer_switched = True
        if codex_redeemed:
            # A redemption may have restored an account, but the pointer/target
            # here were computed from pre-redemption telemetry and the resume
            # shim reads the (still-stale) pointer. Defer the respawn one tick so
            # it lands on the post-redemption fresh account, not the exhausted one.
            log.write("pane resume deferred: redeem this tick (respawn next tick on fresh usage)")
        else:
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

    state["snapshots"] = {name: snapshot_json(value) for name, value in snapshots.items()}
    state["updatedAt"] = now
    state["lastDecisions"] = (state["lastDecisions"] + tick_decisions)[-50:]
    atomic_write(STATE_PATH, json.dumps(state, indent=2, sort_keys=True) + "\n")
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


def main(arguments: Sequence[str]) -> int:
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
