#!/usr/bin/python3
"""subswitch usage poller, policy runner, and Codex session watcher."""

import argparse
import base64
import contextlib
import dataclasses
import fcntl
import glob
import hashlib
import http.client
import itertools
import json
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
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Sequence, Tuple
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
CLAUDE_PROC_ROOT = Path("/proc")


def is_usage_limit_line(text: str) -> bool:
    return bool(CLAUDE_LIMIT_RE.fullmatch(text.strip()))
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
    r"\s*(?:│\s*)?you(?:'|’)ve (?:hit|reached) your "
    r"(?:session|usage|weekly|5-hour|7-day|fable\s+\d+) limit\b.*",
    re.IGNORECASE,
)
CLAUDE_ASSISTANT_LINE_RE = re.compile(r"^\s*[●⏺]\s")
CLAUDE_RESET_DEFAULT_SECONDS = 3600.0
STOP_REQUESTED = False
DEFAULT_CODEX_HOME_GLOB = "~/.codex*"

DIRECT_PROBE_MIN_SECONDS = 900.0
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
_PROVIDER_GATE_CONTEXT = threading.local()
_PROBE_EPISODE_SEQUENCE = itertools.count()
# One tick reads a Codex auth file once.  Besides avoiding inconsistent reads
# during a concurrent CLI refresh, its content digest is the cache identity:
# a token rotation for the same account must not inherit old usage windows.
_CODEX_AUTH_EPISODE: Dict[str, Tuple[Any, Optional[str]]] = {}
_CONTROL_LOCK_TOKEN = object()
_CONTROL_LOCK_REGISTRY: Dict[int, Tuple[Any, int, int, int]] = {}


class ControlLock:
    """Live, process-local proof that this exact fd owns ``control.lock``."""

    __slots__ = ("_handle", "_fd", "_device", "_inode")

    def __init__(self, handle: Any, token: Any) -> None:
        if token is not _CONTROL_LOCK_TOKEN:
            raise TypeError("ControlLock capabilities come from acquire_control_lock()")
        info = os.fstat(handle.fileno())
        self._handle = handle
        self._fd = handle.fileno()
        self._device = info.st_dev
        self._inode = info.st_ino

    def is_held(self) -> bool:
        """Validate registry identity, the live fd/inode, and the flock itself."""

        try:
            registered = _CONTROL_LOCK_REGISTRY.get(id(self))
            if (
                registered is None
                or registered[0] is not self
                or registered[1:] != (self._fd, self._device, self._inode)
                or self._handle.closed
                or self._handle.fileno() != self._fd
            ):
                return False
            info = os.fstat(self._fd)
            if (info.st_dev, info.st_ino) != (self._device, self._inode):
                return False
            # flock is tied to the open file description.  Re-locking this
            # exact descriptor is therefore an idempotent no-op when it still
            # owns the lock.  If somebody closed and reused the numeric fd,
            # this either reports contention (not held) or proves that the
            # reused descriptor can now be locked; release() then unlocks it.
            fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except (AttributeError, OSError, ValueError):
            return False

    def release(self) -> None:
        """Invalidate the capability before dropping its kernel lock."""

        _CONTROL_LOCK_REGISTRY.pop(id(self), None)
        try:
            fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
        finally:
            self._handle.close()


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
        "dailyProof": {"sent": {}, "delivered": {}, "highWater": {}},
        # The watcher owns these lifetime counters. Keep both providers present
        # so a partial legacy write cannot make daily proof ambiguous.
        "wallCounters": {
            "claude": {"detected": 0, "resolved": 0},
            "codex": {"detected": 0, "resolved": 0},
        },
        "operationalEvents": [],
        "operationalCounters": {"ladder_entries": 0},
        "codexBackoff": {},
        "claudePanes": {},
        "claudeAutoResumes": 0,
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
        "sessionHygiene": {
            "raw_claude_processes": 0,
            "unregistered_claude_panes": 0,
            "raw_sessions": [],
            "raw_panes": [],
            "hygiene_scan_ms": 0,
        },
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
        "dailyProof",
        "operationalEvents",
        "operationalCounters",
        "codexBackoff",
        "claudePanes",
        "probeLedger",
        "probeCounters",
        "claudeTelemetry",
        "codexIdentities",
        "claudeIdentities",
        "claudeInvisible",
        "deadAuth",
        "panes",
        "walledPids",
        "sessionHygiene",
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
        if key in loaded and isinstance(loaded[key], type(state[key])):
            state[key] = _merge_state_defaults(state[key], loaded[key])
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
    _daily_proof_store(state)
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

    del provider
    return _probing_config(config)["directMinIntervalSeconds"]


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
)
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

    if identity is None:
        return
    digest = _identity_digest(identity)
    previous = entry.get("cache_identity")
    if previous is not None and previous != digest:
        for field in _CACHE_FIELDS:
            entry.pop(field, None)
    entry["cache_identity"] = digest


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
        outcomes[kind] = right_item if right_at > left_at else left_item
    if outcomes:
        merged["call_outcomes"] = outcomes

    left_outcome_at = outcome_wall(left)
    right_outcome_at = outcome_wall(right)
    outcome_source = right if right_outcome_at > left_outcome_at else left
    for key in ("reason", "last_outcome_kind", "last_outcome_clock"):
        if key in outcome_source:
            merged[key] = outcome_source[key]
        else:
            merged.pop(key, None)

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

    handle = None if _has_control_lock(control_lock) else acquire_control_lock()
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

    handle = None if _has_control_lock(control_lock) else acquire_control_lock()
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
        )
        episode_kinds = list(entry.get("episode_kinds") or [])
        denial: Optional[str] = None
        # The emergency switch lane is provider-wide and strictly budgeted.
        # Its backoff lives in a separate persisted entry, so telemetry 429s
        # cannot block it and its own outcome cannot mutate telemetry state.
        bypass_budget = force and not is_switch
        if not bypass_budget and _deadline_active(entry, "backoff", reading):
            denial = "backoff"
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
                        _direct_observation_matches_latest_probe(entry) or same_tick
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
    elif reason == "success":
        entry["direct_reason"] = reason
        entry["direct_observation_clock"] = dict(reading)
        _clear_deadline(entry, "backoff")
        entry["consecutive_failures"] = 0
        entry["observed_at"] = float(now)
        # This is the observation corresponding to the existing I16
        # reservation; do not reset the deadline on success.
        entry["last_direct_probe_at"] = float(now)
        entry["last_usage_probe_at"] = float(now)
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
    ledger[key.slot] = entry
    event = ("http_429", float(reading["wall"]), key.provider, "direct") \
        if reason == "http-429" else None
    _persist_probe_state(
        state, key.provider, key.slot, entry, counter_deltas, event,
        control_lock=control_lock,
    )


def ensure_config() -> Dict[str, Any]:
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
    del notifications_enabled, clock, config
    by_org: Dict[str, Dict[str, str]] = {}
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
    for slot in list(registry):
        # `cswap list` can omit the active record while preserving its pointer.
        # Keep its last verified identity so the synthesized record can still
        # authenticate and reach the direct usage probe.
        if slot not in seen_slots and slot != active_slot:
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


_CLAUDE_PROFILE_CACHE: Dict[str, Tuple[float, Optional[str], Dict[str, Any]]] = {}


def _claude_profile_cache(slot: str, identity: Optional[str], now: float) -> Optional[Dict[str, Any]]:
    """Read the physical-slot profile cache, invalidating it on identity change."""

    key = str(slot)
    cached = _CLAUDE_PROFILE_CACHE.get(key)
    digest = _identity_digest(identity)
    if not cached:
        return None
    observed_at, cached_identity, data = cached
    if cached_identity != digest or now - observed_at > 3600.0:
        _CLAUDE_PROFILE_CACHE.pop(key, None)
        return None
    return data


def _read_provider_bytes(response: Any) -> bytes:
    """Consume and close one provider response passed from provider_call."""

    with response:
        return response.read()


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
):
    """Which account a token actually belongs to.

    The live credential store entry carries no email, and `activeAccountNumber` can go
    stale (a known ~/.claude.json drift). Attributing one account's usage to
    another slot would be worse than having no reading at all, so the live
    token is only trusted once the provider confirms whose it is.
    """
    # The cache is keyed by physical slot. Identity is only an invalidation tag;
    # it never participates in admission/backoff identity.
    cached = _claude_profile_cache(slot, identity, now)
    if cached is not None:
        data = cached
        account = data.get("account") if isinstance(data, dict) else None
        email = account.get("email") if isinstance(account, dict) else None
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
        force=force, identity=identity, episode_id=episode_id, clock=clock,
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
    cached = _claude_profile_cache(slot, identity, now)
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
            _CLAUDE_PROFILE_CACHE[str(slot)] = (now, _identity_digest(identity), data)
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

    # Reject an incomplete read: without the session window we cannot tell a
    # session-blocked account from a healthy one.
    if five is None:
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
    stale_max = observation_freshness_seconds(runtime_config or {}, "claude")
    identities = state.get("claudeIdentities", {})
    present = set()
    invisible_slots = []
    accounts_by_slot = {account.account_id: account for account in snapshot.accounts}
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
        if invisible and (_http_429_error(account.error) or _http_429_error(account.probe_error)):
            # Endpoint pressure is neither an account incident nor proof that a
            # Historical context removed
            continue
        if invisible:
            invisible_slots.append(slot)
            if not isinstance(tracked.get(slot), dict):
                tracked[slot] = {"since": now}
        else:
            tracked.pop(slot, None)  # recovered → allow a future alert
            resolve_incident(
                state, "claude", slot, "account-unusable", now, log,
                notifications_enabled, control_lock=control_lock,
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
        episode_id = "claude:%s:%s:%s" % (
            identifier, os.getpid(), next(_PROBE_EPISODE_SEQUENCE)
        )
        status = raw.get("usageStatus")
        email = str(raw.get("email") or raw.get("emailAddress") or "")
        age = number(raw.get("usageAgeSeconds"))
        if not telemetry_fresh and age is not None:
            telemetry_at = number((state.get("claudeTelemetry") or {}).get("at"))
            if telemetry_at is not None:
                age += max(0.0, now - telemetry_at)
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
        fresh_direct = False
        cache_current = False
        backup_token = None
        credential_usable = False
        identity_probe_error = None
        selected_for_probe = probe_slots is None or identifier in probe_slots
        if error is not None or stale:
            # Linux has no Keychain fallback: the configured slot home is the
            # sole credential authority. Reading it is bounded and local.
            backup_token = _claude_home_access_token(config, identifier, now)
            credential_usable = bool(backup_token)
        if (error is not None or stale) and config.get("directFallback", True):
            reason = status if error is not None else "stale %.0fs" % (age or 0.0)
            if probe_error is None:
                probe_error = reason
            # Admission/backoff use only the physical provider+slot key. Account
            # identity is an invalidation tag for cached usage and nothing else.
            slot_key = identifier
            identity = _claude_usage_identity(raw.get("organizationUuid"), email)
            ledger_key = slot_key
            cached = _physical_ledger_entry(
                _probe_ledger(state, "claude"), _provider_key("claude", slot_key)
            )
            _invalidate_usage_cache(cached, identity)
            cache_windows = _ledger_windows(cached)
            cache_at = float(cached.get("observed_at", 0.0))
            direct_interval = observation_freshness_seconds(
                runtime_config or {}, "claude"
            )
            cache_current = _direct_observation_fresh(
                cached, now, direct_interval
            )
            cache_valid = _ledger_cache_valid(
                cached, config, now, direct_interval
            )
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
                    outcome_recorded = False
                    # Linux stores one credential per configured ~/.claude*
                    # home. Confirm the active token's provider identity before
                    # attributing its usage to the physical slot.
                    if token and identifier == active_id:
                        try:
                            identity_observation = _claude_token_email(
                                token, now, state, slot_key,
                                runtime_config or {}, log, identity,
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
                            if not identity_result.attempted:
                                # Admission/backoff denial is not an identity
                                # mismatch. Keep the slot's own Linux token and
                                # let the usage call return the ledger cache
                                # through the same gate.
                                pass
                            elif owner and email and owner.lower() == str(email).lower():
                                _clear_unreachable(identifier)
                            else:
                                token = None
                                if owner:
                                    log.write(
                                        "Claude credential belongs to %s, not slot %s (%s) — "
                                        "refusing to attribute usage"
                                        % (owner, identifier, email), "WARN"
                                    )
                    if not token and not outcome_recorded:
                        # Previously a SILENT dead end: no token meant no fetch,
                        # no log, no backoff — the account simply went stale
                        # forever. Never let that be quiet again.
                        probe_error = probe_error or "no usable token"
                        record_direct_probe(
                            state, _provider_key("claude", slot_key), now,
                            runtime_config or {}, "no-usable-token",
                            identity=identity, clock=clock,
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
                    probe_error = "HTTP %s" % http_error.code
                    _record_unwrapped_outcome(
                        "direct", "http-%s" % http_error.code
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
                    probe_error = "transport: %s" % fallback_error
                    _record_unwrapped_outcome(
                        "direct", "transport:%s" % fallback_error
                    )
                    _mark_unreachable(identifier, fallback_error, now)
                    log.write("Claude direct fallback failed for account %s: %s"
                              % (identifier, fallback_error), "WARN")
            # A failed attempt cannot advance or erase the observation clock.
            cache_current = _direct_observation_fresh(
                _probe_ledger(state, "claude").get(ledger_key) or {},
                now,
                direct_interval,
            )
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
            def _read_plan(slot=identifier, mail=plan_email):
                token = _claude_home_access_token(config, slot, now)
                if not token:
                    raise RuntimeError("no usable token for plan check")
                return _claude_plan_verdict(
                    token, state, slot, now, runtime_config or {}, log,
                    mail, force_probes, episode_id, clock,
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

        accounts.append(
            AccountSnapshot(
                account_id=identifier,
                windows=tuple(windows),
                observed_at=observed_at,
                error=error,
                probe_error=probe_error,
                probe_succeeded_at=probe_succeeded_at,
                valid_observation=bool(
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
                ),
                credential_usable=credential_usable,
            )
        )
    return ProviderSnapshot(provider="claude", active_account_id=active_id or "", accounts=tuple(accounts))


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
    interval = observation_freshness_seconds(config, "claude")
    regular_phase_ready = _probe_phase_ready(config, now)
    active = payload.get("activeAccountNumber")
    active_id = str(active) if active is not None else None
    roster_accounts = list(raw_accounts)
    if active_id is not None and not any(
        isinstance(raw, dict) and str(raw.get("number")) == active_id
        for raw in roster_accounts
    ):
        roster_accounts.append({"number": active_id, "usageStatus": "missing"})
    due: List[Tuple[str, Optional[float]]] = []
    for raw in roster_accounts:
        if not isinstance(raw, dict) or raw.get("number") is None:
            continue
        identifier = str(raw.get("number"))
        identity = _claude_usage_identity(
            raw.get("organizationUuid"),
            raw.get("email") or raw.get("emailAddress"),
        )
        cached = _physical_ledger_entry(
            _probe_ledger(state, "claude"), _provider_key("claude", identifier)
        )
        _invalidate_usage_cache(cached, identity)
        # Direct scheduling is driven by our persisted authenticated
        # observation, never by the roster's cache timestamp.
        if not _usage_cache_due(cached, now, interval):
            continue
        decision = direct_probe_budget(
            state,
            _provider_key("claude", identifier),
            now,
            config,
            Log(LOG_PATH),
            force=force,
            reserve=False,
            # Linux startup may widen only the host phase. The ledger freshness
            # predicate and provider backoff remain authoritative.
            phase_ready=(force or regular_phase_ready or bootstrap_stale_cache),
            count_denial=True,
            identity=identity,
            clock=clock,
        )
        if decision.allowed:
            due.append((identifier, number(cached.get("observed_at"))))
    if not due:
        return "telemetry", tuple()
    # The active slot is time-critical; remaining slots recover oldest first.
    due.sort(key=lambda item: (
        0 if item[0] == active_id else 1,
        float("-inf") if item[1] is None else item[1],
    ))
    return "direct", tuple(identifier for identifier, _ in due)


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
        direct_attempted = False
        direct_failure: Optional[str] = None
        preview = direct_probe_budget(
            state, _provider_key("codex", ledger_key), now,
            runtime_config or {}, log,
            force=force_probes, reserve=False,
            phase_ready=(phase_ready or bootstrap_probe),
            count_denial=True,
            identity=cache_identity,
            clock=clock,
        )
        try:
            observation = (
                _codex_direct_observation(
                    home, state, now, runtime_config or {}, log,
                    force_probes,
                    (phase_ready or bootstrap_probe), with_result=True, clock=clock,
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
                    if not cache_current:
                        direct_failure = _probe_error_from_reason(
                            _direct_outcome_reason(cached_entry)
                        ) or "direct probe skipped: %s" % call_result.reason
                    if preview.allowed:
                        record_direct_probe(
                            state, _provider_key("codex", home), now,
                            runtime_config or {},
                            call_result.reason, identity=cache_identity, clock=clock,
                        )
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
            direct_failure = "transport: %s" % direct_error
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
            accounts.append(
                AccountSnapshot(
                    home,
                    tuple(windows),
                    now if direct_succeeded else cached_at,
                    None,
                    probe_error=direct_failure,
                    probe_succeeded_at=(
                        now if direct_succeeded
                        else cached_at if cache_current else None
                    ),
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

    handle = None if _has_control_lock(control_lock) else acquire_control_lock()
    try:
        persisted = merge_state(load_json(STATE_PATH, {}))
        for key in ("notifications", "incidents", "wallCounters"):
            disk = persisted.setdefault(key, {})
            memory = state.get(key) or {}
            if isinstance(disk, dict) and isinstance(memory, dict):
                disk.update(memory)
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
    control_lock: Optional[ControlLock] = None,
) -> str:
    """Open once, retry only an undelivered OPEN, and re-alert on class change."""

    iid = incident_id(provider, subject, kind)
    incidents = state.setdefault("incidents", {})
    entry = incidents.get(iid)
    if not isinstance(entry, dict):
        entry = {}
        incidents[iid] = entry
    same_open = entry.get("status") == "open" and entry.get("class") == incident_class
    if same_open and entry.get("openSent"):
        return iid
    last_try = entry.get("attemptedAt")
    if same_open and last_try is not None and now - float(last_try) < UNDELIVERED_RETRY_SECONDS:
        return iid

    generation = int(entry.get("generation", 0))
    if not same_open:
        generation += 1
        entry.pop("resolveAttemptedAt", None)
        entry.pop("resolveSent", None)
        entry.pop("resolvedAt", None)
        # Historical context removed
        # Historical context removed
        if kind == "wall":
            entry.pop("wallDetectedCounted", None)
            entry.pop("wallResolvedCounted", None)
    entry.update({
        "id": iid,
        "provider": provider,
        "subject": subject,
        "kind": kind,
        "class": incident_class,
        "status": "open",
        "generation": generation,
        "openedAt": float(now),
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
    log.write(message, "WARN")
    if not notifications_enabled:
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
    control_lock: Optional[ControlLock] = None,
) -> Optional[str]:
    """Resolve an open incident once; an unseen OPEN resolves silently."""

    iid = incident_id(provider, subject, kind)
    entry = (state.get("incidents") or {}).get(iid)
    if not isinstance(entry, dict) or entry.get("status") != "open":
        return None
    if not entry.get("openSent") or not notifications_enabled:
        entry.update({"status": "resolved", "resolvedAt": float(now)})
        return iid
    last_try = entry.get("resolveAttemptedAt")
    if last_try is not None and now - float(last_try) < UNDELIVERED_RETRY_SECONDS:
        return iid
    entry["resolveAttemptedAt"] = float(now)
    message = (
        "SUBSWITCH event=RESOLVE incident=%s host=%s provider=%s slot=%s kind=%s "
        "class=%s reset=%s"
        % (
            iid,
            hostname or _host_name(),
            provider,
            subject,
            kind,
            entry.get("class", "unknown"),
            _reset_label(entry.get("resetAt")),
        )
    )
    log.write(message)
    delivered = notify(
        message,
        "incident:%s:resolve:%d" % (iid, int(entry.get("generation", 1))),
        state,
        now,
        log,
        whatsapp=True,
    )
    if delivered:
        entry.update({"status": "resolved", "resolvedAt": float(now), "resolveSent": True})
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
    managed pane is pending or has landed, and a successful landed resume can
    resolve that exact incident in the same tick. Incidents are the only wall
    delivery mechanism, preventing a duplicate generic hard-limit alert.
    """

    active_ids = set()
    cleared_ids = {
        incident_id("claude", str(subject), "wall")
        for subject in state.get("wallClearedSubjects", [])
        if str(subject)
    }
    raw_session_names = {str(value) for value in (raw_sessions or [])}
    for provider, hits, landed, pane_store in (
        ("claude", claude_hits, claude_landed, state.setdefault("claudePanes", {})),
        ("codex", codex_hits, codex_landed, state.setdefault("panes", {})),
    ):
        for hit in hits:
            subject = _wall_subject(provider, hit)
            iid = incident_id(provider, subject, "wall")
            first_for_incident = iid not in active_ids
            active_ids.add(iid)
            session = str(hit.get("session") or "")
            raw_session = str(hit.get("rawSession") or "")
            if not raw_session and session in raw_session_names:
                raw_session = session
            operator_command = (
                "forge %s" % raw_session if raw_session else
                "auto-resume %s" % ("landed" if landed else "pending")
            )
            reset_value = hit.get("resetsAt")
            reset_at = float(reset_value) if isinstance(reset_value, (int, float)) else None
            if first_for_incident:
                open_incident(
                    state, provider, subject, "wall", "wall",
                    "confirmed provider wall in pane %s" % (
                        hit.get("pane") or hit.get("surface") or "unknown"
                    ),
                    operator_command, reset_at, now, log, notifications_enabled,
                    hostname, control_lock=control_lock,
                )
            entry = state["incidents"].get(iid) or {}
            if not entry.get("wallDetectedCounted"):
                _wall_counter(state, provider, "detected")
                entry["wallDetectedCounted"] = True
                _persist_delivery_state(state, control_lock=control_lock)

            pane = str(hit.get("pane") or "")
            if pane:
                pane_store.setdefault(pane, {})["wallIncidentSubject"] = subject
            pane_state = pane_store.get(pane) if pane else None
            resumed = isinstance(pane_state, dict) and pane_state.get("lastResumeAt") == now
            if landed and resumed:
                resolve_incident(
                    state, provider, subject, "wall", now, log,
                    notifications_enabled, hostname, control_lock=control_lock,
                )
                if entry.get("status") == "resolved" and not entry.get("wallResolvedCounted"):
                    _wall_counter(state, provider, "resolved")
                    entry["wallResolvedCounted"] = True
                    _persist_delivery_state(state, control_lock=control_lock)

    # A historical banner can remain in scrollback after provider reset. Only
    # resolve once the banner is gone and its recorded reset has passed.
    for iid, entry in list((state.get("incidents") or {}).items()):
        if not isinstance(entry, dict) or entry.get("kind") != "wall":
            continue
        if iid in active_ids or entry.get("status") != "open":
            continue
        reset_at = entry.get("resetAt")
        reset_elapsed = isinstance(reset_at, (int, float)) and now >= float(reset_at)
        if iid not in cleared_ids and not reset_elapsed:
            continue
        provider = str(entry.get("provider") or "")
        subject = str(entry.get("subject") or "")
        resolve_incident(
            state, provider, subject, "wall", now, log,
            notifications_enabled, hostname, control_lock=control_lock,
        )
        if entry.get("status") == "resolved" and not entry.get("wallResolvedCounted"):
            _wall_counter(state, provider, "resolved")
            entry["wallResolvedCounted"] = True
            _persist_delivery_state(state, control_lock=control_lock)
    state.pop("wallClearedSubjects", None)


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
    if re.search(r"transport|network|timeout|timed out|dns|connection", text, re.IGNORECASE):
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
        try:
            open_paths = [
                os.readlink(str(descriptor))
                for descriptor in (process_dir / "fd").iterdir()
            ]
        except OSError:
            open_paths = []
        parent, effective_uid = _proc_status(process_dir)
        inventory[process_dir.name] = {
            "parent": parent, "uid": effective_uid, "argv": argv,
            "environment": decoded_environment, "executable": executable,
            "cwd": cwd, "open_paths": open_paths,
            "age_seconds": _linux_process_age_seconds(process_dir, uptime_seconds),
        }
    return _classify_claude_inventory(
        inventory, local_bin, daemon_pid, daemon_uid
    )


def _darwin_claude_inventory(
    local_bin: Path, daemon_pid: int, daemon_uid: int,
    ps_output: Optional[str] = None,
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
    return _darwin_claude_inventory(local_bin, daemon_pid, daemon_uid)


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
            [
                "tmux", "list-panes", "-a", "-F",
                "#{session_name}\t#{pane_pid}\t#{pane_current_command}",
            ],
            timeout=10,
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
        ",".join("forge %s" % session for session in raw_sessions)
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
        return (
            "proof=1 day=%s host=%s role=%s p=%s sw24=%s h429=%s pd=%d ps=%d "
            "w=%d/%d/%s a=%d/%d s=%d/%d l=%d raw=%d panes=%d d=%d/%d"
            % (
                day, host, role, provider, sw, rate,
                int(counters.get("probes_direct", 0)),
                int(counters.get("probes_skipped_budget", 0)), walls_detected,
                walls_resolved, walls_source, opened, resolved, usable, total,
                int((state.get("operationalCounters") or {}).get("ladder_entries", 0)),
                int(metrics.get("raw_claude_processes", 0)),
                int(metrics.get("unregistered_claude_panes", 0)), uptime,
                int(runtime.get("restarts", 0)),
            )
        )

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


def acquire_control_lock():
    """Take the machine-local lock shared by the daemon and control clients."""
    CONTROL_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    handle = CONTROL_LOCK_PATH.open("a+", encoding="utf-8")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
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


def _codex_control_home_is_positively_unusable(
    home: str, state: Dict[str, Any], snapshot: ProviderSnapshot,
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
    if home in provider_state.exhausted:
        return True
    account = next(
        (item for item in snapshot.accounts if item.account_id == home), None
    )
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

    config = load_json(CONFIG_PATH, {})
    config = config if isinstance(config, dict) else {}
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
    )
    return _print_probe_admission(provider, slot, kind, decision, entry, explain)


def control_probe_record(
    provider: str, slot: str, kind: str, status: str,
    resets_at: Optional[str] = None, clock: Optional[Clock] = None,
    episode: Optional[str] = None, identity: Optional[str] = None,
    usage_json: Optional[str] = None,
) -> int:
    """Record a reserved subprocess outcome through the daemon's ledger path."""

    config = load_json(CONFIG_PATH, {})
    config = config if isinstance(config, dict) else {}
    scheduler_clock = clock or SYSTEM_CLOCK
    handle = acquire_control_lock()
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
        if _codex_control_home_is_positively_unusable(home, state, snapshot):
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
        result = evaluate(
            snapshot, provider_state,
            policy_config(codex_config, config, "codex"), now,
        )
        apply_result_state(state, "codex", result.next_state)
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
    config: Any = None, force: bool = False, control_lock: Optional[ControlLock] = None,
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
            lambda: run_command(["cswap", "switch", target, "--json"]),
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
        stored = (state or {}).get("claudeTelemetry")
        payload = stored.get("payload") if isinstance(stored, dict) else None
        if isinstance(payload, dict):
            payload["activeAccountNumber"] = int(target) if target.isdigit() else target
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


def drop_ineligible_pending_switches(
    config: Dict[str, Any],
    state: Dict[str, Any],
    snapshots: Dict[str, ProviderSnapshot],
    now: float,
    log: Log,
    control_lock: Optional[ControlLock] = None,
) -> None:
    """Drop retry state when its target no longer belongs to the roster."""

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
            target_left = target not in set(
                resolve_codex_homes(config.get("codex") or {})
            )
        elif provider == "claude":
            roster = {account.account_id for account in snapshot.accounts}
            configured = {
                str(index)
                for index, _home in enumerate(
                    resolve_claude_homes(config.get("claude") or {}), 1
                )
            }
            target_left = bool(roster) and target not in roster
            if not roster and configured:
                target_left = target not in configured
        else:
            continue
        if not target_left:
            continue

        pending.pop(provider, None)
        provider_state = state.setdefault("providers", {}).setdefault(provider, {})
        attempts = provider_state.get("unlanded_switch_attempts")
        if isinstance(attempts, dict):
            attempts.pop(provider, None)
        resolve_incident(
            state, provider, target, "switch-not-landing", now, log,
            notifications_enabled=False, control_lock=control_lock,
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
    control_lock: Optional[ControlLock] = None,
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
        iid = open_incident(
            state, provider, target, "switch-not-landing", "unlanded",
            "asked %d times; still on %s" % (misses, active), command,
            _account_reset(snapshot, target), now, log, notifications_enabled,
            control_lock=control_lock,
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

    usable = [
        account for account in snapshot.accounts
        if account.error is None
        and account.windows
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

    if snapshot.accounts and all(
        _http_429_error(account.error) or _http_429_error(account.probe_error)
        for account in snapshot.accounts
    ):
        return

    since = float(tracked.get("since") or now)
    tracked["since"] = since
    if now - since < threshold:
        return
    if not snapshot.accounts:
        detail = "cswap returned no accounts at all — check `cswap list`"
    else:
        detail = "; ".join(sorted({(a.error or "no usage reading") for a in snapshot.accounts}))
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


def _codex_fleet_unusable_evidence(
    config: Dict[str, Any], state: Dict[str, Any], snapshot: ProviderSnapshot,
) -> Dict[str, str]:
    """Return affirmative, per-home evidence that a Codex fleet cannot serve.

    A missing collector entry is UNKNOWN, not capacity evidence.  In particular,
    state can survive a daemon restart while its usage cache has not yet been
    rebuilt; opening a fleet incident from that gap would falsely report every
    paid home as unusable.  The fleet alarm therefore requires one affirmative
    reason for *each configured home*.
    """
    configured = resolve_codex_homes(config)
    by_home = {account.account_id: account for account in snapshot.accounts}
    provider_state = policy_state((state.get("providers") or {}).get("codex", {}))
    auth_dead = provider_state.auth_dead_accounts.get("codex", {})
    auth_dead = auth_dead if isinstance(auth_dead, dict) else {}
    plan_verdicts = state.get("planVerdicts") or {}
    plan_verdicts = plan_verdicts if isinstance(plan_verdicts, dict) else {}
    evidence: Dict[str, str] = {}

    for home in configured:
        account = by_home.get(home)
        plan = plan_verdicts.get("codex|%s" % home)
        if auth_dead.get(home):
            evidence[home] = "auth-dead"
        elif isinstance(plan, dict) and plan.get("verdict") == PLAN_DOWNGRADED:
            evidence[home] = "plan-unusable"
        elif home in provider_state.exhausted:
            evidence[home] = "walled"
        elif account is not None and (
            account.limit_observed
            or (snapshot.hard_limit_observed and home == snapshot.active_account_id)
        ):
            evidence[home] = "walled"
        elif account is not None and any(
            window.used_percent >= 100.0 and not window.name.startswith("scoped:")
            for window in account.windows
        ):
            evidence[home] = "100%"
    return evidence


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
    if not config.get("unusableFleetNotify", True):
        return
    threshold = _cfg_num(config, "invisibleThresholdSeconds", 300)
    stale_max = observation_freshness_seconds(runtime_config or {}, "codex")
    tracked = state.setdefault("codexUnusable", {})

    configured = resolve_codex_homes(config)
    evidence = _codex_fleet_unusable_evidence(config, state, snapshot)
    usable = [
        account for account in snapshot.accounts
        if account.account_id in configured
        and account.account_id not in evidence
        and account.error is None
        and account.windows
        and account.observed_at is not None
        and now - account.observed_at <= stale_max
    ]
    if usable or not configured:
        tracked.clear()          # recovered, or nothing configured to judge
        resolve_incident(
            state, "codex", "fleet", "fleet-unusable", now, log,
            notifications_enabled, control_lock=control_lock,
        )
        return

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
    reasons = sorted(set(evidence.values()))
    message = (
        "NO USABLE CODEX ACCOUNT for %d min — rotation has stopped. %s"
        % (int((now - since) / 60), "; ".join(reasons)[:160])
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
    for account in snapshot.accounts:
        home = account.account_id
        error_text = account.error or ""
        if _http_429_error(account.error) or _http_429_error(account.probe_error):
            # Provider pressure proves neither death nor recovery. Preserve an
            # existing incident unchanged until an account-authenticated read.
            continue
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
        elif account.error is None and account.windows:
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


def scan_codex_panes(
    state: Dict[str, Any], now: float, log: Log,
    inventory_source: Optional[Callable[[], Dict[str, Dict[str, Any]]]] = None,
) -> List[Dict[str, str]]:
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
    inventory: Optional[Dict[str, Dict[str, Any]]] = None
    for line in stdout.splitlines():
        pane, command, pid, _, = (line.split("\t", 3) + [""] * 4)[:4]
        if not pane or not command.startswith("codex"):
            continue
        seen.add(pane)
        capture_code, capture, _ = run_command(["tmux", "capture-pane", "-p", "-S", "-40", "-t", pane], timeout=10)
        codex_limit_seen = any(
            line.strip() == USAGE_LIMIT_TEXT for line in capture.splitlines()
        )
        if capture_code != 0 or not codex_limit_seen:
            continue
        fingerprint = hashlib.sha256(capture.encode()).hexdigest()
        pane_state = state["panes"].setdefault(pane, {})
        if pane_state.get("messageFingerprint") == fingerprint:
            continue
        pane_state["messageFingerprint"] = fingerprint
        if inventory is None and inventory_source is not None:
            # An injected inventory is complete. Never fill its omissions from
            # /proc or ps while a test is exercising this scanner.
            inventory = inventory_source() or {}
        hits.append({
            "pane": pane,
            "fingerprint": fingerprint,
            "sessionId": pane_codex_session(pid, now, inventory) or "",
            "home": _pane_codex_home(pid, inventory) or "",
        })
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
    if inventory_source is not None:
        # Tests inject the complete process inventory.  Do not supplement it
        # with a /proc or ps read: an injected inventory is the scan's sole
        # source of PID discovery.
        for raw_pid, raw_row in (inventory_source() or {}).items():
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

    live_pids = set(processes)
    for pid in list(tracked):
        if pid not in live_pids:
            del tracked[pid]

    if not config.get("walledProcessNotify", True):
        return

    evaluations = {account.account_id: account for account in result.accounts}
    for pid in sorted(live_pids, key=int):
        if pid in tracked:
            continue
        process = processes[pid]
        command = str(process["command"])
        if CODEX_EXEC_RE.search(command):
            continue
        home = str(process["home"])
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
        tracked[pid] = now
        log.write("WALLED CODEX PROCESS: %s" % message, "WARN")
        open_incident(
            state, "codex", pid, "walled-process", "walled", message,
            "restart codex session pid %s" % pid, None, now, log,
            notifications_enabled, control_lock=control_lock,
        )


def resume_panes(
    hits: Sequence[Dict[str, str]],
    target: Optional[str],
    config: Dict[str, Any],
    state: Dict[str, Any],
    now: float,
    enforce: bool,
    pointer_was_switched: bool,
    log: Log,
    notifications_enabled: bool = True,
    control_lock: Optional[ControlLock] = None,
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
            open_incident(
                state, "codex", pane, "auto-resume", "unpinned",
                "Codex pane %s hit its usage limit; could not pin its session"
                % subject,
                "resume pane %s manually" % subject, None, now, log,
                notifications_enabled, control_lock=control_lock,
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
        probe_command = "SUBSWITCH_PROBE=1 %s resume %s" % (shim, session_id)
        steps = [
                (["tmux", "set-option", "-p", "-t", pane, "remain-on-exit", "on"], 0.5),
                (["tmux", "send-keys", "-t", pane, "C-c"], 1.0),
                (["tmux", "send-keys", "-t", pane, "C-c"], 2.0),
                (["tmux", "respawn-pane", "-k", "-t", pane, probe_command], 1.0),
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
                open_incident(
                    state, "codex", pane, "auto-resume", "resume-failed",
                    "Codex auto-resume failed for pane %s" % subject,
                    "resume pane %s manually" % subject, None, now, log,
                    notifications_enabled, control_lock=control_lock,
                )
                completed = False
                break
            if pause:
                time.sleep(pause)
        if completed:
            pane_state["lastResumeAt"] = now
            pane_state["target"] = target
            resolve_incident(
                state, "codex", pane, "auto-resume", now, log,
                notifications_enabled, control_lock=control_lock,
            )


def claude_limit_fingerprint(
    capture: str, history_size: int, now: float,
) -> Optional[str]:
    """Return a stable identity for an actual Claude quota banner.

    A 429 printed by a shell or by the collector is deliberately not accepted:
    the pane must show Claude's own "You've hit/reached your ... limit" wording
    before it can become provider-confirmed wall evidence.
    """

    lines = capture.splitlines()[-12:]
    for index in range(len(lines) - 1, -1, -1):
        if CLAUDE_LIMIT_RE.fullmatch(lines[index]):
            following = [
                (offset, line) for offset, line in enumerate(
                    lines[index + 1:], 1
                ) if line.strip()
            ]
            if any(CLAUDE_ASSISTANT_LINE_RE.match(line) for _, line in following):
                return None
            # Tier A requires the banner to be the last non-empty line. The
            # only accepted continuation is an adjacent provider reset line
            # that the reset parser recognizes; reset-shaped prose is not
            # wall evidence.
            if following and (
                len(following) != 1
                or following[0][0] != 1
                or _parse_claude_reset_text(following[0][1], now) is None
            ):
                return None
            absolute_line = max(0, history_size - 12) + index
            material = "%d:%s" % (absolute_line, lines[index].strip().lower())
            return hashlib.sha256(material.encode("utf-8")).hexdigest()
    return None


def _parse_claude_reset_text(reset_text: str, now: float) -> Optional[float]:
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
            r"(?P<hour>1[0-2]|0?[1-9])(?::(?P<minute>[0-5][0-9]))?\s*"
            r"(?P<ampm>a\.?m\.?|p\.?m\.?)\s*"
            r"\((?P<zone>UTC|[A-Za-z_+-]+/[A-Za-z_+-]+)\)",
            reset_text,
            re.IGNORECASE,
        )
        if clock is None:
            return None
        hour = int(clock.group("hour")) % 12
        if clock.group("ampm").replace(".", "").lower() == "pm":
            hour += 12
        minute = int(clock.group("minute") or "0")
        zone = ZoneInfo(clock.group("zone"))
        current = datetime.fromtimestamp(now, zone)
        when = (clock.group("when") or "").lower()
        candidate = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if when == "tomorrow":
            candidate += timedelta(days=1)
        elif when.startswith("next "):
            weekday = (
                "monday", "tuesday", "wednesday", "thursday",
                "friday", "saturday", "sunday",
            ).index(when.split()[-1])
            candidate += timedelta(days=((weekday - current.weekday()) % 7) or 7)
        elif when:
            parsed = datetime.strptime(when, "%b %d")
            candidate = candidate.replace(month=parsed.month, day=parsed.day)
            if candidate.timestamp() <= now:
                candidate = candidate.replace(year=candidate.year + 1)
        elif candidate.timestamp() <= now:
            candidate += timedelta(days=1)
        return candidate.timestamp()
    except (KeyError, ValueError, OverflowError, OSError):
        return None


def _claude_adjacent_reset_at(capture: str, now: float) -> Optional[float]:
    """Parse a reset marker on the banner line or within two pane lines."""

    lines = capture.splitlines()[-12:]
    indices = [
        index for index, line in enumerate(lines)
        if CLAUDE_LIMIT_RE.fullmatch(line)
    ]
    if not indices:
        return None
    banner = indices[-1]
    nearby = lines[max(0, banner - 2):min(len(lines), banner + 3)]
    if not any(re.search(r"\bresets?\b", line, re.I) for line in nearby):
        return None
    return _parse_claude_reset_text("\n".join(nearby), now)


def claude_limit_reset_at(
    capture: str, now: float, log: Optional[Log] = None
) -> Optional[float]:
    """Parse every supported Claude reset form, with a bounded safe default."""

    lines = capture.splitlines()[-12:]
    indices = [
        index for index, line in enumerate(lines)
        if CLAUDE_LIMIT_RE.fullmatch(line)
    ]
    if not indices:
        return None
    parsed = _parse_claude_reset_text("\n".join(lines[indices[-1]:]), now)
    if parsed is not None:
        return parsed
    if log is not None:
        log.write("Claude wall reset=unparsed; excluding account for 3600s", "WARN")
    return now + CLAUDE_RESET_DEFAULT_SECONDS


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


def _linux_claude_open_paths(pid: str) -> List[str]:
    try:
        return [os.readlink(str(entry)) for entry in (CLAUDE_PROC_ROOT / pid / "fd").iterdir()]
    except OSError:
        return []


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
    inventory = inventory_source() or {} if inventory_source is not None else None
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
) -> List[Dict[str, Any]]:
    """Turn new Claude in-pane quota banners into account-attributed evidence."""

    panes = state.setdefault("claudePanes", {})

    def clear_wall(pane_state: Dict[str, Any]) -> None:
        subject = str(
            pane_state.get("wallIncidentSubject")
            or pane_state.get("wallAccountId")
            or ""
        )
        if subject:
            cleared = state.setdefault("wallClearedSubjects", [])
            if subject not in cleared:
                cleared.append(subject)
        for key in (
            "messageFingerprint", "wallFingerprint", "wallAccountId",
            "wallIncidentSubject", "wallResetsAt", "consecutiveWallFingerprint",
            "consecutiveWallSamples",
        ):
            pane_state.pop(key, None)

    code, stdout, stderr = run_command([
        "tmux", "list-panes", "-a", "-F",
        "#{pane_id}\t#{pane_pid}\t#{pane_current_command}\t#{history_size}\t"
        "#{session_name}\t#{window_name}\t#{pane_current_path}\t#{window_id}",
    ], timeout=10)
    if code != 0:
        if any(item in stderr.lower() for item in ("no server running", "failed to connect", "error connecting")):
            for pane_state in panes.values():
                if isinstance(pane_state, dict):
                    clear_wall(pane_state)
            panes.clear()
        else:
            log.write("Claude tmux pane scan skipped: %s" % stderr.strip(), "WARN")
        log.write("Claude tmux watcher active panes=0 limitHits=0 newHits=0")
        return []
    hits: List[Dict[str, Any]] = []
    seen, active, limits = set(), 0, 0
    inventory: Optional[Dict[str, Dict[str, Any]]] = None
    for line in stdout.splitlines():
        pane, pid, foreground, raw_history, session, window, cwd, window_id = (
            line.split("\t") + [""] * 8
        )[:8]
        if not pane or not pid or Path(foreground).name.lower() != "claude":
            continue
        seen.add(pane)
        if inventory is None and inventory_source is not None:
            # The injected fixture is the entire process table for this scan.
            # In particular, an empty one is not permission to inspect /proc.
            inventory = inventory_source() or {}
        info = _pane_claude_info(pid, inventory)
        if info is None:
            continue
        active += 1
        capture_code, capture, _ = run_command(
            ["tmux", "capture-pane", "-p", "-S", "-12", "-t", pane], timeout=10
        )
        try:
            history_size = int(raw_history)
        except ValueError:
            history_size = 0
        pane_state = panes.setdefault(pane, {})
        fingerprint = claude_limit_fingerprint(capture, history_size, now) if capture_code == 0 else None
        if fingerprint is None:
            # A successful capture without the provider banner is positive
            # Historical context removed
            # phase can RESOLVE now and a later identical banner can reopen.
            if capture_code == 0:
                clear_wall(pane_state)
            continue
        limits += 1
        if pane_state.get("consecutiveWallFingerprint") == fingerprint:
            consecutive = int(pane_state.get("consecutiveWallSamples", 0)) + 1
        else:
            consecutive = 1
        pane_state["consecutiveWallFingerprint"] = fingerprint
        pane_state["consecutiveWallSamples"] = consecutive
        adjacent_reset_at = _claude_adjacent_reset_at(capture, now)
        last_resort_confirmed = consecutive >= 2 or adjacent_reset_at is not None
        same_wall = pane_state.get("messageFingerprint") == fingerprint
        if same_wall and isinstance(pane_state.get("wallResetsAt"), (int, float)):
            reset_at = float(pane_state["wallResetsAt"])
        else:
            reset_at = adjacent_reset_at or claude_limit_reset_at(capture, now, log)
            if reset_at is None:
                pane_state.pop("wallResetsAt", None)
            else:
                pane_state["wallResetsAt"] = reset_at
        if reset_at is not None and now >= reset_at:
            # The preserved transcript still contains the old banner, but its
            # own provider-stated wall has ended. Do not relatch it for another
            # day merely because the historical line remains in scrollback.
            clear_wall(pane_state)
            continue
        # Do not consume a banner here. A process can expose its transcript
        # before lsof catches up; it remains actionable until Claude answers.
        # `resume_claude_panes` applies the destructive-action debounce.
        pane_state["messageFingerprint"] = fingerprint
        hit = {"pane": pane, "pid": pid, "fingerprint": fingerprint, "session": session,
               "window": window, "cwd": cwd, "windowId": window_id,
               "resetsAt": reset_at,
               "lastResortConfirmed": last_resort_confirmed, **info}
        source, session_id = claude_live_uuid(hit, log, allow_cached=True)
        if session_id:
            hit["sessionId"], hit["sessionIdSource"] = session_id, source
            refresh_forge_registry(hit, session_id, source, state, log)
        hits.append(hit)
    for pane in list(panes):
        if pane not in seen:
            if isinstance(panes[pane], dict):
                clear_wall(panes[pane])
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


def apply_claude_wall_hits(
    snapshot: ProviderSnapshot, hits: Sequence[Dict[str, Any]], config: Dict[str, Any],
    state: Optional[Dict[str, Any]] = None,
) -> ProviderSnapshot:
    """Overlay provider-confirmed pane walls on their owning Claude accounts."""

    walls: Dict[str, Dict[str, Any]] = {}
    for hit in hits:
        if not hit.get("home"):
            continue
        pane = str(hit.get("pane") or "")
        fingerprint = str(hit.get("fingerprint") or "")
        pane_state = (
            state.setdefault("claudePanes", {}).setdefault(pane, {})
            if state is not None and pane else {}
        )
        account_id = None
        if pane_state.get("wallFingerprint") == fingerprint:
            pinned = pane_state.get("wallAccountId")
            if isinstance(pinned, str) and pinned:
                account_id = pinned
        if account_id is None:
            account_id = _claude_hit_account_id(str(hit["home"]), snapshot, config)
            if account_id and pane_state is not None:
                pane_state["wallFingerprint"] = fingerprint
                pane_state["wallAccountId"] = account_id
        if not account_id:
            continue
        hit["accountId"] = account_id
        candidate = hit.get("resetsAt")
        reset_at = float(candidate) if isinstance(candidate, (int, float)) else None
        previous = walls.get(account_id)
        if previous is None:
            walls[account_id] = {
                "resetAt": reset_at,
                "lastResortConfirmed": bool(hit.get("lastResortConfirmed")),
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
    accounts = tuple(
        dataclasses.replace(
            account,
            limit_observed=True,
            limit_resets_at=walls[account.account_id]["resetAt"],
            limit_last_resort_confirmed=bool(
                walls[account.account_id]["lastResortConfirmed"]
            ),
        )
        if account.account_id in walls else account
        for account in snapshot.accounts
    )
    return dataclasses.replace(
        snapshot, accounts=accounts,
        hard_limit_observed=(snapshot.active_account_id in walls) or snapshot.hard_limit_observed,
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


def healthy_claude_target(
    result: PolicyResult, config: Dict[str, Any], current_home: str
) -> Optional[str]:
    """Map policy-ranked slots to config homes for the replacement process."""

    homes = {str(index): home for index, home in enumerate(resolve_claude_homes(config), 1)}
    for candidates in (
        [item for item in result.accounts if item.healthy and item.score is not None],
        [item for item in result.accounts if item.known and not item.fully_blocked and item.score is not None],
    ):
        for item in sorted(candidates, key=lambda value: (value.score, value.account_id)):
            home = homes.get(item.account_id)
            if home is not None and home != current_home:
                return home
    return None


def _claude_has_resume_target(result: PolicyResult, hit: Dict[str, Any], config: Dict[str, Any]) -> bool:
    target = healthy_claude_target(result, config, str(hit.get("home") or ""))
    if target is not None:
        return True
    # Mac's current global ~/.claude config deliberately has no per-slot homes;
    # after cswap switches, the shim reads that current global credential.
    return any(
        item.healthy and item.account_id != _claude_hit_account_id(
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
        inventory = inventory_source() or {}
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


def _claude_prompt_and_message(target: str, log: Log) -> bool:
    """Answer known resume prompts and tell the restored agent to continue."""

    for prompt in ("resume full session", "keep bypass permissions"):
        found = False
        for attempt in range(10):
            code, capture, stderr = run_command(
                ["tmux", "capture-pane", "-p", "-S", "-40", "-t", target],
                timeout=10,
            )
            if code != 0:
                log.write(
                    "CRITICAL Claude auto-resume after old kill: prompt capture failed: %s"
                    % stderr.strip(),
                    "ERROR",
                )
                return False
            if prompt in capture.lower():
                found = True
                break
            if attempt < 9:
                time.sleep(0.5)
        if found and not _claude_tmux_ok(
            ["tmux", "send-keys", "-t", target, "Down", "Enter"], log, "prompt"
        ):
            return False
        if found:
            log.write("Claude auto-resume answered prompt=%s" % prompt)
            time.sleep(1.0)
    if not _claude_tmux_ok(
        ["tmux", "send-keys", "-t", target, CLAUDE_RESUME_MESSAGE],
        log,
        "message text",
    ):
        return False
    time.sleep(0.5)
    if not _claude_tmux_ok(
        ["tmux", "send-keys", "-t", target, "Enter"], log, "message submit"
    ):
        return False
    log.write("Claude auto-resume sent handoff message")
    return True


def resume_claude_panes(
    hits: Sequence[Dict[str, Any]], result: PolicyResult, config: Dict[str, Any],
    state: Dict[str, Any], now: float, enforce: bool, log: Log,
    landed_account: Optional[str] = None,
    inventory_source: Optional[Callable[[], Dict[str, Dict[str, Any]]]] = None,
) -> None:
    """Replace a walled Claude pane only with a process-pinned session UUID."""

    watcher = config.get("watcher", {})
    if not watcher.get("autoResume", True):
        return
    panes = state.setdefault("claudePanes", {})
    debounce = max(600.0, _cfg_num(watcher, "debounceSeconds", 600))
    for hit in hits:
        pane = str(hit.get("pane") or "")
        if not pane:
            continue
        pane_state = panes.setdefault(pane, {})
        if now - float(pane_state.get("lastResumeAt", 0.0)) < debounce:
            continue
        hit_account = str(hit.get("accountId") or _claude_hit_account_id(
            str(hit.get("home") or ""), ProviderSnapshot("claude", "", tuple()), config
        ) or "")
        healthy_ids = {
            item.account_id for item in result.accounts if item.healthy
        }
        claude_auth_dead = result.next_state.auth_dead_accounts.get("claude", {})
        landed_last_resort = bool(
            landed_account
            and landed_account != hit_account
            and landed_account not in claude_auth_dead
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
        proven_landing = bool(
            landed_account and landed_account != hit_account
            and (landed_account in healthy_ids or landed_last_resort)
        )
        # A healthy ranked target is not proof that the switch landed.  In
        # per-home mode respawning before that proof kills a live pane against
        # the original credentials; global mode has the same safety rule.
        if not proven_landing:
            log.write(
                "Claude usage-limit pane hit but no different landed healthy target",
                "WARN",
            )
            continue
        # Resolve from the live parent and its current direct children only
        # after landing is proven, immediately before any destructive command.
        source, session_id = claude_resume_uuid(
            hit, watcher, log, inventory_source=inventory_source,
        )
        if session_id is None or source == "registry":
            reason = "registry is not live-process proof" if source == "registry" else "no validated pinned UUID"
            log.write("Claude AUTO-RESUME refused pane=%s: %s" % (pane, reason), "ERROR")
            continue
        target_home = homes.get(str(landed_account))
        prefix = "" if enforce else "DRY-RUN "
        log.write("%sCLAUDE AUTO-RESUME pane=%s uuidSource=%s target=%s" % (
            prefix, pane, source, target_home or "active-global"))
        if not enforce:
            continue
        old_pids = {str(pid) for pid in hit.get("pids", [])}
        jsonl_path = str(hit.get("jsonlPath") or "") or None
        live = set(_live_claude_processes_with_uuid(
            session_id, jsonl_path, inventory_source=inventory_source,
        ))
        if live - old_pids:
            log.write("Claude AUTO-RESUME refused pane=%s: UUID is live elsewhere" % pane, "ERROR")
            continue
        session, window, old_window = (str(hit.get(key) or "") for key in ("session", "window", "windowId"))
        if not session or not window or not old_window:
            log.write("Claude AUTO-RESUME refused pane=%s: tmux session/window metadata missing" % pane, "ERROR")
            continue
        create = ["tmux", "new-window", "-d", "-P", "-F", "#{window_id}\t#{pane_id}",
                  "-t", session, "-n", window]
        if hit.get("cwd"):
            create.extend(["-c", str(hit["cwd"])])
        create.append("sleep 300")
        code, created, stderr = run_command(create, timeout=10)
        fields = created.strip().split("\t", 1)
        if code != 0 or len(fields) != 2 or not fields[0] or not fields[1]:
            log.write("Claude AUTO-RESUME create placeholder failed: %s" % stderr.strip(), "ERROR")
            continue
        new_window, new_pane = fields
        if not _claude_tmux_ok(
            ["tmux", "kill-window", "-t", old_window], log, "kill old window"
        ):
            _claude_tmux_ok(
                ["tmux", "kill-window", "-t", new_window],
                log,
                "remove placeholder",
            )
            continue
        still_live: List[str] = []
        for attempt in range(3):
            still_live = _live_claude_processes_with_uuid(
                session_id, jsonl_path, inventory_source=inventory_source,
            )
            if not still_live:
                break
            if attempt < 2:
                time.sleep(0.5)
        if still_live:
            log.write(
                "CRITICAL Claude auto-resume after old kill: UUID %s is still live; refusing respawn"
                % session_id,
                "ERROR",
            )
            continue
        command_parts = [str(Path.home() / ".local" / "bin" / "claude"), "--resume", session_id]
        if target_home:
            command_parts = ["env", "CLAUDE_CONFIG_DIR=%s" % target_home] + command_parts
        command = shlex.join(command_parts)
        if not _claude_tmux_ok(
            ["tmux", "respawn-pane", "-k", "-t", new_window, command],
            log,
            "respawn",
        ):
            log.write(
                "CRITICAL Claude auto-resume after old kill: replacement window=%s"
                % new_window,
                "ERROR",
            )
            continue
        replacement_state = panes.setdefault(new_pane, {})
        replacement_state.update({
            "lastResumeAt": now,
            "target": target_home or "active-global",
            "sessionId": session_id,
        })
        if not _claude_prompt_and_message(new_window, log):
            continue
        pane_state.update({
            "lastResumeAt": now,
            "fingerprint": hit.get("fingerprint", ""),
            "target": target_home or "active-global",
            "sessionId": session_id,
        })
        state["claudeAutoResumes"] = int(state.get("claudeAutoResumes", 0)) + 1
        log.write("Claude AUTO-RESUME completed pane=%s replacement=%s source=%s" % (pane, new_pane, source))


def apply_result_state(state: Dict[str, Any], provider: str, next_state: PolicyState) -> None:
    state["providers"][provider] = dataclasses.asdict(next_state)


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
) -> Dict[str, Any]:
    global _DAEMON_PROCESS_TICKED
    _CODEX_AUTH_EPISODE.clear()
    state["identityCollisions"] = {}
    state["wallClearedSubjects"] = []
    scheduler_clock = clock or SYSTEM_CLOCK
    bootstrap_providers = not _DAEMON_PROCESS_TICKED
    _DAEMON_PROCESS_TICKED = True
    now = scheduler_clock.now_wall()
    _reset_alert_budget()
    enforce = bool(config.get("enforce", False)) and not force_dry_run
    snapshots: Dict[str, ProviderSnapshot] = {}
    pane_hits: List[Dict[str, str]] = []
    claude_pane_hits: List[Dict[str, Any]] = []
    metrics: Dict[str, Any] = {
        "raw_claude_processes": 0,
        "unregistered_claude_panes": 0,
        "raw_sessions": [],
        "raw_panes": [],
        "hygiene_scan_ms": 0,
    }
    alert_settings = config.get("alerts") if isinstance(config.get("alerts"), dict) else {}
    if config.get("claude", {}).get("enabled", True):
        # This watcher has its own state and lifecycle; a Codex scan or pointer
        # rotation cannot suppress a Claude session handoff.
        # A dry run is the explicit production seeding path: it records current
        # banners without killing or moving any of the existing panes.
        claude_pane_hits = scan_claude_panes(
            state, now, log, inventory_source=inventory_source,
        )
        claude_config = dict(config.get("claude") or {})
        claude_config["_notifyEnabled"] = bool(config.get("notify", True))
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
        )
        # A cache-empty restart first needs the local, provider-I/O-free roster
        # to discover Claude slots. Bootstrap them in the same policy tick once
        # the roster exists; every direct call still crosses I15/I16.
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
                )
        snapshots["claude"] = apply_claude_wall_hits(
            snapshots["claude"], claude_pane_hits, claude_config, state
        )
        log.write(
            "Claude collection mode=%s slots=%s"
            % (collection_mode, ",".join(probe_slots) or "none")
        )
    if config.get("codex", {}).get("enabled", True):
        pane_hits = scan_codex_panes(
            state, now, log, inventory_source=inventory_source,
        )
        duplicate_homes = guard_codex_identities(
            config["codex"], state, now, log, bool(config.get("notify", True))
        )
        codex_config = dict(config.get("codex") or {})
        codex_config["_notifyEnabled"] = bool(config.get("notify", True))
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

    # Probes and desktop/process inspection stay outside the coordination lock.
    # From this point through the final state write, daemon evaluation and
    # pointer movement serialize with consumer-confirmed rotations.
    return _tick_under_control_lock(
        config, state, now, enforce, snapshots, pane_hits, claude_pane_hits,
        metrics, alert_settings, scheduler_clock, force_probes, log,
        inventory_source,
    )


def _tick_under_control_lock(
    config: Dict[str, Any], state: Dict[str, Any], now: float, enforce: bool,
    snapshots: Dict[str, ProviderSnapshot], pane_hits: List[Dict[str, str]],
    claude_pane_hits: List[Dict[str, Any]], metrics: Dict[str, Any],
    alert_settings: Dict[str, Any], scheduler_clock: Clock,
    force_probes: bool, log: Log,
    inventory_source: Callable[[], Dict[str, Dict[str, Any]]],
) -> Dict[str, Any]:
    """Own the capability for every exit from post-collection tick work."""

    control_handle = acquire_control_lock()
    try:
        return _tick_post_acquisition(
            config, state, now, enforce, snapshots, pane_hits,
            claude_pane_hits, metrics, alert_settings, scheduler_clock,
            force_probes, log, inventory_source, control_handle,
        )
    finally:
        control_handle.release()


def _tick_post_acquisition(
    config: Dict[str, Any], state: Dict[str, Any], now: float, enforce: bool,
    snapshots: Dict[str, ProviderSnapshot], pane_hits: List[Dict[str, str]],
    claude_pane_hits: List[Dict[str, Any]], metrics: Dict[str, Any],
    alert_settings: Dict[str, Any], scheduler_clock: Clock,
    force_probes: bool, log: Log,
    inventory_source: Callable[[], Dict[str, Dict[str, Any]]],
    control_handle: ControlLock,
) -> Dict[str, Any]:
    """Run only while ``control_handle`` remains registered and live."""

    persisted = merge_state(load_json(STATE_PATH, {}))
    # A concurrent forced CLI may have completed after this daemon collected
    # but before it acquired the policy lock. Fold that ledger/counter result
    # into the final write instead of overwriting the newer reservation.
    for provider in ("claude", "codex"):
        memory_ledger = _probe_ledger(state, provider)
        for slot, disk_entry in _probe_ledger(persisted, provider).items():
            memory_ledger[slot] = _merge_probe_entry(
                memory_ledger.get(slot), disk_entry
            )
    memory_counters = _probe_counters(state)
    disk_counters = _probe_counters(persisted)
    _merge_probe_counter_totals(memory_counters, disk_counters)
    _merge_operational_events(state, persisted)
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

    # A removed destination is not an unlanded failure. Clear it before policy
    # can carry the stale target into another retry decision.
    drop_ineligible_pending_switches(
        config, state, snapshots, now, log, control_lock=control_handle
    )

    tick_decisions: List[Dict[str, Any]] = []
    codex_switched = False
    codex_wall_landed = False
    codex_switch_target: Optional[str] = None
    claude_landed_account: Optional[str] = None
    results: Dict[str, PolicyResult] = {}
    for provider, snapshot in snapshots.items():
        current_state = policy_state(state["providers"].get(provider, {}))
        # A direct observation stays policy-current for exactly the same span
        # that keeps its physical provider slot off the direct due list.
        provider_config = policy_config(config[provider], config, provider)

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
                if switched:
                    target = str(decision_attr(decision, "to_account_id"))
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

    if pane_hits and "codex" in snapshots:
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
                pointer_switched = True
        codex_wall_landed = pointer_switched
        resume_panes(
            pane_hits,
            target,
            config["codex"],
            state,
            now,
            enforce,
            pointer_switched,
            log,
            notifications_enabled=bool(config.get("notify", True)),
            control_lock=control_handle,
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
            landed_account=claude_landed_account,
            inventory_source=inventory_source,
        )

    # Incidents are deliberately last among operational work. Watcher evidence
    # feeds collection and policy/execute first, so every alarm sees the real
    # landed/pending outcome rather than a stale pre-switch view.
    if "claude" in snapshots:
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
        scan_invisible_claude_accounts(
            config["claude"], state, snapshots["claude"], now, log,
            bool(config.get("notify", True)),
            control_lock=control_handle,
            runtime_config=config,
        )
        scan_unusable_claude_fleet(
            config["claude"], state, snapshots["claude"], now, log,
            bool(config.get("notify", True)),
            control_lock=control_handle,
            runtime_config=config,
        )
    if "codex" in snapshots:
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
    evaluate_wall_incidents(
        state, claude_pane_hits, pane_hits, now, log,
        bool(config.get("notify", True)),
        claude_landed=bool(claude_landed_account),
        codex_landed=codex_wall_landed,
        raw_sessions=metrics.get("raw_sessions") or [],
        control_lock=control_handle,
    )

    maybe_send_daily_proof(
        config, state, snapshots, metrics, now, log, control_lock=control_handle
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
    commands.add_parser("codex-home")
    homes = commands.add_parser("codex-homes")
    homes.add_argument("--json", action="store_true")
    rotate = commands.add_parser("codex-rotate")
    rotate.add_argument("--exhausted", required=True)
    admit = commands.add_parser("probe-admit")
    admit.add_argument("--provider", required=True, choices=("claude", "codex"))
    admit.add_argument("--slot", required=True)
    admit.add_argument(
        "--kind", required=True,
        choices=("usage", "telemetry", "identity", "plan"),
    )
    admit.add_argument("--episode")
    admit.add_argument("--identity")
    admit.add_argument("--explain", action="store_true")
    record = commands.add_parser("probe-record")
    record.add_argument("--provider", required=True, choices=("claude", "codex"))
    record.add_argument("--slot", required=True)
    record.add_argument(
        "--kind", required=True,
        choices=("usage", "telemetry", "identity", "plan"),
    )
    record.add_argument("--status", required=True, choices=("ok", "429", "error"))
    record.add_argument("--resets-at")
    record.add_argument("--episode")
    record.add_argument("--identity")
    record.add_argument("--usage-json")
    args = parser.parse_args(arguments)
    if args.command == "codex-home":
        return control_codex_home()
    if args.command == "codex-homes":
        return control_codex_homes(args.json)
    if args.command == "probe-admit":
        return control_probe_admit(
            args.provider, args.slot, args.kind,
            episode=args.episode, explain=args.explain, identity=args.identity,
        )
    if args.command == "probe-record":
        return control_probe_record(
            args.provider, args.slot, args.kind, args.status, args.resets_at,
            episode=args.episode, identity=args.identity,
            usage_json=args.usage_json,
        )
    return control_codex_rotate(args.exhausted)


def main(arguments: Sequence[str], clock: Optional[Clock] = None) -> int:
    _CODEX_AUTH_EPISODE.clear()
    if arguments and arguments[0] in (
        "codex-home", "codex-homes", "codex-rotate",
        "probe-admit", "probe-record",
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
    try:
        config = ensure_config()
    except (OSError, ValueError, RuntimeError) as error:
        print("subswitchd: %s" % error, file=sys.stderr)
        return 2
    state = merge_state(load_json(STATE_PATH, {}))
    log = Log(LOG_PATH)
    scheduler_clock = clock or SYSTEM_CLOCK
    if not args.once:
        runtime = state.setdefault("daemonRuntime", {})
        starts = int(runtime.get("starts", 0)) + 1
        runtime.update({
            "startedAt": scheduler_clock.now_wall(),
            "starts": starts,
            "restarts": max(0, starts - 1),
        })
        atomic_write(STATE_PATH, json.dumps(state, indent=2, sort_keys=True) + "\n")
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
            summary = tick(
                config, state, args.dry_run, log, args.force, clock=scheduler_clock
            )
            consecutive_tick_failures = 0
            resolve_incident(
                state, "daemon", "tick", "tick-failure",
                scheduler_clock.now_wall(), log, bool(config.get("notify", True)),
            )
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
                    atomic_write(
                        STATE_PATH, json.dumps(state, indent=2, sort_keys=True) + "\n"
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
            config = ensure_config()
        except (OSError, ValueError, RuntimeError) as error:
            log.write("config reload failed; retaining prior config: %s" % error, "WARN")
    log.write("daemon stopped cleanly")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
