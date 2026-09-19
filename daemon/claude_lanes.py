#!/usr/bin/python3
"""Crash-safe Claude credential lanes for Linux.

The live ``.credentials.json`` remains a home-owned document.  A lane handoff
replaces only its ``claudeAiOauth`` member while holding the same locks as
Claude Code.  Inactive OAuth records live in the private daemon store; neither
the journal nor logs contain bearer or refresh tokens.
"""
from __future__ import annotations

import contextlib
import copy
import functools
import hashlib
import hmac
import json
import os
import re
import stat
import tempfile
import threading
import time
import uuid
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple


CREDENTIAL_NAME = ".credentials.json"
REFRESH_LOCK_NAME = ".oauth_refresh.lock"
REFRESH_LOCK_STALE_SECONDS = 60.0
REFRESH_LOCK_UPDATE_SECONDS = 5.0
REFRESH_LOCK_RETRY_SECONDS = 10.0
REFRESH_LOCK_RETRY_INTERVAL_SECONDS = 0.25
STORE_DIR_NAME = "claude-store"
JOURNAL_NAME = "claude-lane-journal.json"
SCHEMA_VERSION = 1
LANE_COUNTERS = (
    "lane_shadow_would_swap",
    "lane_shadow_would_exchange",
    "lane_shadow_would_bootstrap_migrate",
    "lane_shadow_would_keepalive",
    "lane_swaps",
    "lane_migrations",
    "lane_migrate_refused_live_home",
    "lane_store_quarantined",
    "claude_store_harvests",
    "claude_store_refused_empty",
    "claude_store_refreshes",
    "claude_store_write_conflicts",
    "claude_handoff_recoveries",
    "claude_drained_entry_repaired",
    "claude_refresh_lock_contended",
    "claude_refresh_lock_broken_stale",
    "claude_refresh_lock_file_repaired",
    "claude_registry_reconciled",
    "claude_handoff_target_rejected",
)


class LaneError(RuntimeError):
    """A lane operation failed without invalidating the live credential."""


class InvalidCredential(LaneError):
    """A live or stored OAuth record is missing required material."""


class StoreWriteConflict(LaneError):
    """A stored record changed after the operation journaled its generation."""


class LandingMismatch(LaneError):
    """The installed access token did not identify as the intended account."""


class IdentityUnavailable(LaneError):
    """The provider could not currently prove the live OAuth identity."""


class EmptyOAuthRecord(InvalidCredential):
    """The CLI left an empty/partial token family after an invalid grant."""


class StoreConflict(StoreWriteConflict):
    """Compatibility name for a generation conflict at a machine boundary."""


class LaneJournalPending(LaneError):
    """Another lane operation owns the single durable recovery journal."""


class LiveHomeMigrationRefused(LaneError):
    """A non-lane home still has a live Claude process and cannot be drained."""


class InjectedCrash(RuntimeError):
    """Offline fault-injection marker used by the invariant suite."""


class RefreshLockContended(LaneError):
    """Claude Code owns a fresh refresh lock, so this tick must not write."""


def _skip_on_refresh_lock_contention(empty_result: Any) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Make a fresh CLI lock a counted no-op instead of an auth failure."""

    def decorate(operation: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(operation)
        def wrapped(*args: Any, **kwargs: Any) -> Any:
            try:
                return operation(*args, **kwargs)
            except RefreshLockContended:
                return empty_result
        return wrapped
    return decorate


class HandoffStep(Enum):
    HARVEST = "harvest"
    VERIFY_HARVEST = "verify-harvest"
    INSTALL = "install"
    VERIFY_LANDING = "verify-landing"
    COMMIT = "commit"
    PERSISTENCE = "persistence"
    ACKNOWLEDGED = "acknowledged"


def account_digest(organization_uuid: str, email: str) -> str:
    """Return the stable token-independent account identity used by the store."""

    organization = str(organization_uuid or "").strip()
    address = str(email or "").strip().lower()
    if not organization or not address:
        raise InvalidCredential("account identity requires organization UUID and email")
    return hashlib.sha256((organization + "\0" + address).encode("utf-8")).hexdigest()


def interactive_home_onboarding_complete(preferences: Any) -> bool:
    """Whether decoded home-local CLI preferences prove interactive readiness.

    This deliberately has no credential or provider meaning.  A replacement
    process needs the target's own completed-onboarding receipt; a same-PID
    OAuth exchange keeps its current interactive process and must not use it.
    """

    return isinstance(preferences, Mapping) and (
        preferences.get("hasCompletedOnboarding") is True
    )


def retained_provider_provenance(previous: Any, token_digest: str) -> Optional[Dict[str, Any]]:
    """Return complete, exact-token provider proof safe across an outage.

    A retained binding is only cache provenance: it cannot establish a new
    principal.  Revalidate the stored digest from normalized organization and
    email on every use, and require the current exact SHA-256 token digest.
    """
    if not isinstance(previous, Mapping):
        return None
    token = str(token_digest or "")
    if not re.fullmatch(r"[0-9a-f]{64}", token) or previous.get("accessTokenDigest") != token:
        return None
    try:
        digest = str(previous.get("digest") or "")
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            return None
        if account_digest(previous.get("organizationUuid"), previous.get("email")) != digest:
            return None
    except InvalidCredential:
        return None
    return {
        key: previous[key] for key in (
            "digest", "organizationUuid", "email", "credentialChangedAt",
        ) if key in previous
    }


def owned_refresh_provenance(
    previous: Any, receipt: Any, token_digest: str, now: float,
) -> Optional[Dict[str, Any]]:
    """Bridge one unknown rotated token only after our locked OAuth commit.

    The receipt is intentionally narrower than cached provider provenance: it
    names both exact access-token digests, the already proved account and the
    original account-generation clock.  It is unusable once reconciliation has
    installed the new token, so a stale/replayed receipt cannot bridge another
    credential change.
    """
    if not isinstance(previous, Mapping) or not isinstance(receipt, Mapping):
        return None
    if previous.get("status") == "identity-unknown":
        return None
    token = str(token_digest or "")
    old_token = str(previous.get("accessTokenDigest") or "")
    if not all(re.fullmatch(r"[0-9a-f]{64}", value or "") for value in (token, old_token)):
        return None
    generation = previous.get("accountIdentityChangedAt")
    status = receipt.get("status")
    transition = receipt.get("credentialTransition")
    completed = receipt.get("completedAt")
    # Receipts written before the prepared phase was introduced were already
    # acknowledged only after a locked live-token readback.  Retain that
    # narrower committed compatibility; only a new `prepared` receipt needs
    # its own pre-write timestamp.
    prepared = receipt.get("preparedAt", completed if status == "committed" else None)
    if (
        type(generation) not in (int, float)
        or status not in ("prepared", "committed")
        or transition != ("prepared" if status == "prepared" else "oauth-locked")
        or type(prepared) not in (int, float)
        or not 0 <= generation <= prepared <= now
        or (status == "committed" and (
            type(completed) not in (int, float) or not prepared <= completed <= now
        ))
        or receipt.get("fromAccessTokenDigest") != old_token
        or receipt.get("toAccessTokenDigest") != token
        or receipt.get("accountIdentityChangedAt") != generation
    ):
        return None
    try:
        digest = str(previous.get("digest") or "")
        if (
            not re.fullmatch(r"[0-9a-f]{64}", digest)
            or account_digest(previous.get("organizationUuid"), previous.get("email")) != digest
            or receipt.get("digest") != digest
            or receipt.get("organizationUuid") != previous.get("organizationUuid")
            or receipt.get("email") != previous.get("email")
        ):
            return None
    except InvalidCredential:
        return None
    result = {
        "digest": digest,
        "organizationUuid": previous["organizationUuid"],
        "email": previous["email"],
        "credentialChangedAt": float(completed if status == "committed" else prepared),
        "accountIdentityChangedAt": generation,
    }
    handoff = previous.get("handoff")
    committed = handoff.get("committedAt") if isinstance(handoff, Mapping) else None
    if (
        isinstance(handoff, Mapping)
        and handoff.get("status") == "committed"
        and handoff.get("toDigest") == digest
        and handoff.get("accessTokenDigest") == old_token
        and type(committed) in (int, float)
        and generation <= committed <= now
    ):
        handoff = copy.deepcopy(handoff)
        # Preserve the token at landing as historical handoff provenance while
        # binding its live edge to this exact locked renewal result.
        handoff.setdefault("landedAccessTokenDigest", handoff["accessTokenDigest"])
        handoff["accessTokenDigest"] = token
        result["handoff"] = handoff
    return result


def binding_account_state(previous: Any, digest: str, token: str, now: float) -> Dict[str, Any]:
    """Retain proved occupancy across a continuous token, never a changed unknown.

    credentialChangedAt remains token-specific. The separate observation time is
    state of the existing binding/claim protocol, not a process-start timestamp.
    """
    previous = previous if isinstance(previous, Mapping) else {}
    try:
        same = (previous.get("digest") == digest
                and account_digest(previous.get("organizationUuid"), previous.get("email")) == digest)
        # An unknown provider observation may retain an already proved binding
        # only while the exact credential generation remains in place.  A
        # current profile after a different token is not evidence for what an
        # old process held during the unknown interval.
        if previous.get("status") == "identity-unknown":
            same = same and previous.get("accessTokenDigest") == token
    except InvalidCredential:
        same = False
    changed = previous.get("accountIdentityChangedAt", previous.get("credentialChangedAt")) if same else None
    if type(changed) not in (int, float) or not 0 <= changed <= now:
        changed = now
    result = {"accountIdentityChangedAt": changed}
    receipt = previous.get("handoff")
    if isinstance(receipt, dict) and receipt.get("toDigest") == digest:
        receipt = copy.deepcopy(receipt)
        committed = receipt.get("committedAt")
        if (same and type(committed) in (int, float) and changed <= committed <= now
                and receipt.get("accessTokenDigest") == previous.get("accessTokenDigest")):
            # Rebind only after current-token provider proof of the same principal.
            # Keep the original landing token as immutable commit provenance.
            receipt.setdefault("landedAccessTokenDigest", receipt.get("accessTokenDigest"))
            receipt["accessTokenDigest"] = token
        result["handoff"] = receipt
    return result


def configured_lanes(config: Mapping[str, Any]) -> Tuple[Path, ...]:
    """Validate the optional N-home Linux lane configuration."""

    raw = config.get("lanes", []) if isinstance(config, Mapping) else []
    if raw in (None, []):
        return tuple()
    if not isinstance(raw, list):
        raise LaneError("claude.lanes must be a list of homes")
    result: List[Path] = []
    for value in raw:
        if not isinstance(value, str) or not value.strip():
            raise LaneError("claude.lanes entries must be non-empty paths")
        path = Path(value).expanduser()
        if not path.is_absolute():
            raise LaneError("claude.lanes entries must resolve to absolute paths")
        try:
            resolved = path.resolve(strict=True)
        except OSError as error:
            raise LaneError("claude.lanes entries must exist") from error
        if path != resolved:
            raise LaneError("claude.lanes entries must be canonical, not symlinks")
        if resolved in result:
            raise LaneError("claude.lanes entries must be distinct")
        result.append(resolved)
    return tuple(result)


def lane_mode(config: Mapping[str, Any]) -> str:
    value = str(config.get("laneMode", "shadow") or "shadow").lower()
    if value not in ("shadow", "enforce"):
        raise LaneError("claude.laneMode must be shadow or enforce")
    return value


def _read_object(path: Path) -> Dict[str, Any]:
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
            raise InvalidCredential("JSON path must be a regular non-symlink: %s" % path)
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise InvalidCredential("unreadable JSON object: %s" % path) from error
    if not isinstance(value, dict):
        raise InvalidCredential("JSON object required: %s" % path)
    return value


def validate_oauth(value: Any) -> Dict[str, Any]:
    if not isinstance(value, dict):
        raise EmptyOAuthRecord("claudeAiOauth must be an object")
    oauth = copy.deepcopy(value)
    for key in ("accessToken", "refreshToken"):
        token = oauth.get(key)
        if not isinstance(token, str) or not token:
            raise EmptyOAuthRecord("claudeAiOauth.%s must be non-empty" % key)
    return oauth


def read_lane_credential(home: Path) -> Dict[str, Any]:
    try:
        home_info = home.lstat()
    except OSError as error:
        raise InvalidCredential("lane home is unavailable: %s" % home) from error
    if (
        not stat.S_ISDIR(home_info.st_mode) or stat.S_ISLNK(home_info.st_mode)
        or home_info.st_uid != os.getuid() or stat.S_IMODE(home_info.st_mode) != 0o700
    ):
        raise InvalidCredential("lane home must be owner-owned mode 0700: %s" % home)
    path = home / CREDENTIAL_NAME
    try:
        info = path.lstat()
    except OSError as error:
        raise InvalidCredential("lane credential is unavailable: %s" % path) from error
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
        raise InvalidCredential("lane credential must be owner-owned mode 0600: %s" % path)
    payload = _read_object(path)
    validate_oauth(payload.get("claudeAiOauth"))
    return payload


def _record_payload(
    digest: str, identity: Mapping[str, Any], oauth: Mapping[str, Any],
    ownership: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    organization = str(identity.get("organizationUuid") or identity.get("org") or "")
    email = str(identity.get("email") or "")
    if account_digest(organization, email) != digest:
        raise InvalidCredential("record identity does not match its digest")
    payload = {
        "schemaVersion": SCHEMA_VERSION,
        "digest": digest,
        "organizationUuid": organization,
        "email": email,
        "claudeAiOauth": validate_oauth(dict(oauth)),
    }
    if ownership is not None:
        payload["exclusiveOwnership"] = dict(ownership)
    return payload


def read_store_record(path: Path, expected_digest: Optional[str] = None) -> Dict[str, Any]:
    try:
        directory_info = path.parent.lstat()
        file_info = path.lstat()
    except OSError as error:
        raise InvalidCredential("stored account is unavailable: %s" % path) from error
    if (
        directory_info.st_uid != os.getuid()
        or stat.S_IMODE(directory_info.st_mode) != 0o700
        or file_info.st_uid != os.getuid()
        or stat.S_IMODE(file_info.st_mode) != 0o600
    ):
        raise InvalidCredential("store directory/file modes must be 0700/0600")
    payload = _read_object(path)
    digest = str(payload.get("digest") or "")
    identity_digest = account_digest(
        str(payload.get("organizationUuid") or ""), str(payload.get("email") or "")
    )
    if not digest or digest != identity_digest or (
        expected_digest is not None and digest != expected_digest
    ):
        raise InvalidCredential("stored account digest mismatch: %s" % path)
    validate_oauth(payload.get("claudeAiOauth"))
    return payload


def _atomic_json(
    path: Path,
    payload: Mapping[str, Any],
    mode: int = 0o600,
    mtime_ns: Optional[int] = None,
    after_mtime: Optional[Callable[[], None]] = None,
    before_replace: Optional[Callable[[], None]] = None,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path.parent, 0o700)
    descriptor, temporary = tempfile.mkstemp(prefix=".%s." % path.name, dir=str(path.parent))
    try:
        os.fchmod(descriptor, mode)
        content = (json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
        os.write(descriptor, content)
        if mtime_ns is not None:
            os.utime(temporary, ns=(mtime_ns, mtime_ns))
            if after_mtime is not None:
                after_mtime()
        os.fsync(descriptor)
        os.close(descriptor)
        descriptor = -1
        if before_replace is not None:
            before_replace()
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def _file_generation(path: Path) -> Optional[str]:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _payload_generation(payload: Mapping[str, Any]) -> str:
    """Hash the exact canonical bytes `_atomic_json` will durably install."""

    raw = (json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n").encode(
        "utf-8"
    )
    return hashlib.sha256(raw).hexdigest()


def _refresh_lock_paths(homes: Iterable[Path]) -> List[Path]:
    """Return Claude Code's refresh locks in its acquisition order."""

    paths: List[Path] = []
    for home in sorted({home.resolve() for home in homes}, key=str):
        credential = home / CREDENTIAL_NAME
        paths.extend((home / REFRESH_LOCK_NAME, Path(str(credential.resolve()) + ".lock")))
    return paths


def _refresh_lock_counter(state: Optional[Dict[str, Any]], name: str) -> None:
    if state is not None:
        _counter(state, name)


def _repair_refresh_lock_files(
    paths: Iterable[Path], state: Optional[Dict[str, Any]], log: Optional[Any],
) -> None:
    """Remove old daemon file locks before Claude's mkdir protocol sees them."""

    for path in paths:
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISREG(info.st_mode):
            path.unlink()
            _refresh_lock_counter(state, "claude_refresh_lock_file_repaired")
            if log is not None:
                log.write("repaired Claude refresh lock file path=%s" % path, "WARN")


def _acquire_refresh_lock(
    path: Path, deadline: float, state: Optional[Dict[str, Any]],
    log: Optional[Any],
) -> None:
    while True:
        try:
            path.mkdir(mode=0o700)
            return
        except FileExistsError:
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            if stat.S_ISREG(info.st_mode):
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass
                else:
                    _refresh_lock_counter(state, "claude_refresh_lock_file_repaired")
                    if log is not None:
                        log.write("repaired Claude refresh lock file path=%s" % path, "WARN")
                continue
            if stat.S_ISDIR(info.st_mode):
                age = time.time() - info.st_mtime
                if age >= REFRESH_LOCK_STALE_SECONDS:
                    try:
                        path.rmdir()
                    except (FileNotFoundError, OSError):
                        pass
                    else:
                        _refresh_lock_counter(state, "claude_refresh_lock_broken_stale")
                    continue
            if time.monotonic() >= deadline:
                _refresh_lock_counter(state, "claude_refresh_lock_contended")
                raise RefreshLockContended("Claude refresh lock is contended: %s" % path)
            time.sleep(REFRESH_LOCK_RETRY_INTERVAL_SECONDS)


@contextlib.contextmanager
def oauth_locks(
    homes: Iterable[Path], *, state: Optional[Dict[str, Any]] = None,
    log: Optional[Any] = None,
) -> Iterator[None]:
    """Mirror Claude Code proper-lockfile locks (mkdir, stale break, rmdir)."""

    paths = _refresh_lock_paths(homes)
    _repair_refresh_lock_files(paths, state, log)
    acquired: List[Path] = []
    stop_heartbeat = threading.Event()

    def heartbeat() -> None:
        while not stop_heartbeat.wait(REFRESH_LOCK_UPDATE_SECONDS):
            for path in acquired:
                try:
                    os.utime(path, None)
                except FileNotFoundError:
                    pass

    worker = threading.Thread(target=heartbeat, daemon=True)
    worker.start()
    try:
        deadline = time.monotonic() + REFRESH_LOCK_RETRY_SECONDS
        for path in paths:
            _acquire_refresh_lock(path, deadline, state, log)
            acquired.append(path)
        yield
    finally:
        stop_heartbeat.set()
        worker.join(timeout=REFRESH_LOCK_UPDATE_SECONDS + 1)
        for path in reversed(acquired):
            try:
                path.rmdir()
            except FileNotFoundError:
                pass


def _durable_unlink(path: Path) -> bool:
    """Unlink one record and fsync its parent so deletion survives power loss."""

    try:
        path.unlink()
    except FileNotFoundError:
        return False
    directory = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
    return True


def _counter(state: Dict[str, Any], name: str, amount: int = 1) -> None:
    counters = state.setdefault("operationalCounters", {})
    counters[name] = int(counters.get(name, 0)) + amount


def _operation_counter_once(
    state: Dict[str, Any], operation_id: str, name: str,
) -> None:
    operations = state.setdefault("claudeLaneCounterOperations", {})
    applied = operations.setdefault(operation_id, [])
    if name in applied:
        return
    _counter(state, name)
    applied.append(name)


def ensure_lane_counters(state: Dict[str, Any]) -> None:
    counters = state.setdefault("operationalCounters", {})
    for name in LANE_COUNTERS:
        counters.setdefault(name, 0)


class LaneManager:
    """One-writer journaled handoff engine.

    ``identity_lookup(access_token, lane_slot, control_handle)`` must use the
    daemon's existing provider admission boundary and return an identity
    containing ``email`` and ``organizationUuid``. Tests inject it; this module
    never opens a network connection of its own.
    """

    def __init__(
        self,
        config_root: Path,
        state: Dict[str, Any],
        identity_lookup: Callable[..., Optional[Mapping[str, Any]]],
        log: Optional[Any] = None,
        now: Callable[[], float] = time.time,
        before_store_replace: Optional[Callable[[Path], None]] = None,
        crash_before: Optional[str] = None,
        persist_state: Optional[Callable[[Dict[str, Any]], None]] = None,
        mutation_guard: Optional[Callable[[], Any]] = None,
        migration_source_validator: Optional[
            Callable[[Path], Optional[str]]
        ] = None,
        after_locked_migration_inventory: Optional[Callable[[Path], None]] = None,
        handoff_guard: Optional[Callable[[], bool]] = None,
        handoff_sessions: Optional[list] = None,
    ) -> None:
        self.config_root = Path(config_root)
        self.store_dir = self.config_root / STORE_DIR_NAME
        self.journal_path = self.config_root / JOURNAL_NAME
        self.state = state
        self.identity_lookup = identity_lookup
        self.log = log
        self.now = now
        self.before_store_replace = before_store_replace
        self.crash_before = crash_before
        self.persist_state = persist_state
        self.mutation_guard = mutation_guard or contextlib.nullcontext
        self.migration_source_validator = migration_source_validator
        self.after_locked_migration_inventory = after_locked_migration_inventory
        self.handoff_guard = handoff_guard
        self.handoff_sessions = handoff_sessions or []
        ensure_lane_counters(state)

    def _oauth_locks(self, homes: Iterable[Path]) -> Iterator[None]:
        return oauth_locks(homes, state=self.state, log=self.log)

    def store_path(self, digest: str) -> Path:
        if len(digest) != 64 or any(character not in "0123456789abcdef" for character in digest):
            raise InvalidCredential("invalid account digest")
        return self.store_dir / (digest + ".json")

    def _write_journal(self, journal: Mapping[str, Any]) -> None:
        safe = dict(journal)
        if "claudeAiOauth" in json.dumps(safe):
            raise LaneError("journal must remain token-free")
        _atomic_json(self.journal_path, safe)

    def _require_clear_journal(self, operation: str) -> None:
        if self.journal_path.exists():
            raise LaneJournalPending(
                "%s refused while lane recovery is pending" % operation
            )

    def _phase(self, journal: Dict[str, Any], phase: str) -> None:
        if journal.get("kind") in ("exchange", "handoff") and "sessions" not in journal:
            journal["sessions"] = self.handoff_sessions
        journal["phase"] = phase
        journal["updatedAt"] = self.now()
        self._write_journal(journal)
        self._crash_if(phase)

    def _crash_if(self, boundary: str) -> None:
        crash_phase = (
            self.crash_before.value
            if isinstance(self.crash_before, HandoffStep) else self.crash_before
        )
        if crash_phase == boundary:
            raise InjectedCrash("injected crash at %s" % boundary)

    def _clear_journal(self) -> None:
        removed = _durable_unlink(self.journal_path)
        if removed:
            self._crash_if("post-journal-clear")

    def _write_store_checked(
        self, path: Path, payload: Mapping[str, Any], expected_generation: Optional[str],
    ) -> None:
        if self.before_store_replace is not None:
            self.before_store_replace(path)
        if _file_generation(path) != expected_generation:
            _counter(self.state, "claude_store_write_conflicts")
            raise StoreWriteConflict("stored account changed during handoff")
        _atomic_json(path, payload)

    def _install_oauth(self, home: Path, oauth: Mapping[str, Any]) -> None:
        try:
            payload = read_lane_credential(home)
        except EmptyOAuthRecord:
            # Historical context removed
            # member is empty/partial. The store records are the authority for
            # repairing that member; all path and mode checks still apply.
            home_info = home.lstat()
            credential_info = (home / CREDENTIAL_NAME).lstat()
            if (
                not stat.S_ISDIR(home_info.st_mode)
                or stat.S_ISLNK(home_info.st_mode)
                or home_info.st_uid != os.getuid()
                or stat.S_IMODE(home_info.st_mode) != 0o700
                or not stat.S_ISREG(credential_info.st_mode)
                or stat.S_ISLNK(credential_info.st_mode)
                or credential_info.st_uid != os.getuid()
                or stat.S_IMODE(credential_info.st_mode) != 0o600
            ):
                raise InvalidCredential("invalid lane path while repairing OAuth")
            payload = _read_object(home / CREDENTIAL_NAME)
        payload["claudeAiOauth"] = validate_oauth(dict(oauth))
        credential = home / CREDENTIAL_NAME
        previous_mtime_ns = credential.stat().st_mtime_ns
        now_ns = max(time.time_ns(), previous_mtime_ns + 1)
        _atomic_json(
            credential,
            payload,
            mtime_ns=now_ns,
            after_mtime=lambda: self._crash_if("mtime"),
            before_replace=lambda: self._crash_if("atomic-write"),
        )

    def _drain_oauth(self, home: Path) -> None:
        """Replace only the home OAuth family with an explicit empty record."""

        credential = home / CREDENTIAL_NAME
        payload = _read_object(credential)
        payload["claudeAiOauth"] = {"accessToken": "", "refreshToken": ""}
        previous_mtime_ns = credential.stat().st_mtime_ns
        _atomic_json(
            credential,
            payload,
            mtime_ns=max(time.time_ns(), previous_mtime_ns + 1),
            after_mtime=lambda: self._crash_if("migrate-mtime"),
            before_replace=lambda: self._crash_if("migrate-atomic-write"),
        )

    @staticmethod
    def _is_drained(home: Path) -> bool:
        try:
            oauth = _read_object(home / CREDENTIAL_NAME).get("claudeAiOauth")
        except InvalidCredential:
            return False
        return bool(
            isinstance(oauth, Mapping)
            and not oauth.get("accessToken")
            and not oauth.get("refreshToken")
        )

    @staticmethod
    def _identity_fields(identity: Mapping[str, Any]) -> Dict[str, str]:
        fields = {
            "organizationUuid": str(
                identity.get("organizationUuid") or identity.get("org") or ""
            ),
            "email": str(identity.get("email") or ""),
        }
        account_digest(fields["organizationUuid"], fields["email"])
        return fields

    def _lookup_identity(
        self, access_token: str, slot: str, control_handle: Any = None,
    ) -> Mapping[str, Any]:
        try:
            identity = self.identity_lookup(access_token, slot, control_handle)
        except IdentityUnavailable:
            raise
        except Exception as error:
            raise IdentityUnavailable("provider identity lookup failed") from error
        if not isinstance(identity, Mapping):
            raise IdentityUnavailable("provider identity was unavailable")
        return self._identity_fields(identity)

    def _identity_for_live(
        self, home: Path, slot: str, control_handle: Any = None,
    ) -> Mapping[str, Any]:
        oauth = validate_oauth(read_lane_credential(home).get("claudeAiOauth"))
        return self._lookup_identity(str(oauth["accessToken"]), slot, control_handle)

    def _set_roster_location(
        self, digest: str, identity: Mapping[str, Any], location: str,
        home: Optional[Path] = None, slot: Optional[str] = None,
    ) -> None:
        fields = self._identity_fields(identity)
        entry = self.state.setdefault("claudeLaneAccounts", {}).setdefault(digest, {})
        entry.update({
            "digest": digest,
            **fields,
            "location": location,
            "updatedAt": self.now(),
        })
        if home is None:
            entry.pop("home", None)
        else:
            entry["home"] = str(home.resolve())
        if slot in (None, ""):
            entry.pop("slot", None)
        else:
            entry["slot"] = str(slot)

    def _set_binding(
        self, home: Path, identity: Mapping[str, Any], slot: Optional[str] = None,
        committed_at: Optional[float] = None,
    ) -> str:
        fields = self._identity_fields(identity)
        digest = account_digest(fields["organizationUuid"], fields["email"])
        canonical = str(home.resolve())
        bindings = self.state.setdefault("claudeLaneBindings", {})
        previous = bindings.get(canonical)
        previous_digest = str(previous.get("digest") or "") \
            if isinstance(previous, Mapping) else ""
        retained = dict(previous) if (previous_digest == digest or (
            isinstance(previous, Mapping) and previous.get("status") == "identity-unknown"
            and (previous.get("handoff") or {}).get("toDigest") == digest
        )) else {}
        retained.pop("status", None)
        generation = retained.get("accountIdentityChangedAt", self.now())
        if type(committed_at) in (int, float):
            prior_generation = previous.get("accountIdentityChangedAt") if isinstance(previous, Mapping) else None
            # A later observed login/unknown interval must outlive old ACK replay.
            generation = max(committed_at, prior_generation) if type(prior_generation) in (int, float) else committed_at
        bindings[canonical] = {
            **retained,
            "accountIdentityChangedAt": generation,
            "digest": digest,
            **fields,
            "at": self.now(),
        }
        if previous_digest and previous_digest != digest:
            previous_identity = previous if isinstance(previous, Mapping) else {}
            if self.store_path(previous_digest).exists():
                self._set_roster_location(
                    previous_digest, previous_identity, "store"
                )
        self._set_roster_location(digest, fields, "lane", home, slot)
        return digest

    def _release_drained_entries(self, digest: str) -> None:
        """Keep drained-home addresses, but free every address for a lane digest."""

        for entry in (self.state.setdefault("claudeLaneDrainedHomes", {}) or {}).values():
            if not isinstance(entry, dict) or str(entry.get("digest") or "") != digest:
                continue
            for key in ("digest", "email", "organizationUuid", "operationId"):
                entry.pop(key, None)
            entry.update({"status": "free", "at": self.now()})

    def _attach_drained_entry(
        self, digest: str, identity: Mapping[str, Any], operation_id: str,
        preferred_home: Optional[Path] = None,
    ) -> None:
        """Give a stored account a free physical roster address, if one exists."""

        drained_homes = self.state.setdefault("claudeLaneDrainedHomes", {})
        preferred = str(preferred_home.resolve()) if preferred_home is not None else ""
        if preferred:
            entry = drained_homes.get(preferred)
            if not isinstance(entry, dict):
                entry = {}
                drained_homes[preferred] = entry
            candidates = [(preferred, entry)]
        else:
            candidates = []
            for raw_home, entry in drained_homes.items():
                if not isinstance(entry, dict):
                    continue
                current = str(entry.get("digest") or "")
                if current == digest or not current or entry.get("status") == "free":
                    candidates.append((str(Path(raw_home).resolve()), entry))
        if not candidates:
            return
        candidates.sort(key=lambda item: (item[0] != preferred, item[0]))
        _home, entry = candidates[0]
        entry.update({
            "digest": digest,
            **self._identity_fields(identity),
            "status": "drained",
            "operationId": operation_id,
            "at": self.now(),
        })

    def _selectable_store_record(self, digest: str) -> Dict[str, Any]:
        record = read_store_record(self.store_path(digest), digest)
        ownership = record.get("exclusiveOwnership")
        account = (self.state.get("claudeLaneAccounts") or {}).get(digest)
        if (
            not isinstance(ownership, Mapping)
            or ownership.get("state") != "store"
            or ownership.get("operationKind") not in ("migrate", "handoff")
            or not isinstance(account, Mapping)
            or account.get("location") != "store"
            or account.get("slot") not in (None, "")
        ):
            raise InvalidCredential(
                "stored account lacks journaled exclusive ownership"
            )
        drained_sources = []
        for raw_home, drained in (
            self.state.get("claudeLaneDrainedHomes") or {}
        ).items():
            if isinstance(drained, Mapping) and drained.get("digest") == digest:
                drained_sources.append((str(Path(raw_home).resolve()), drained))
        if ownership.get("operationKind") == "migrate":
            source_home = str(ownership.get("sourceHome") or "")
            try:
                canonical_source = str(Path(source_home).resolve())
            except (OSError, RuntimeError, ValueError):
                canonical_source = ""
            if not canonical_source or not any(
                home == canonical_source for home, _drained in drained_sources
            ):
                raise InvalidCredential(
                    "migration source is quarantined or no longer drained"
                )
        if any(
            drained.get("status") != "drained"
            or not self._is_drained(Path(source_home))
            for source_home, drained in drained_sources
        ):
            raise InvalidCredential(
                "migration source is quarantined or no longer drained"
            )
        return record

    def _assert_migration_source(self, home: Path) -> None:
        if self.migration_source_validator is None:
            reason = "process inventory unavailable"
        else:
            reason = self.migration_source_validator(home)
        if reason:
            _counter(self.state, "lane_migrate_refused_live_home")
            raise LiveHomeMigrationRefused(
                "migration source refused (%s): %s" % (reason, home)
            )

    def validate_drained_sources(
        self, live_homes: Iterable[str],
    ) -> Dict[str, bool]:
        """Quarantine reoccupied drained homes and restore them when clear."""

        raw_live = list(live_homes)
        unknown_live = any(str(home) == "*" for home in raw_live)
        canonical_live = set()
        for raw_home in raw_live:
            if str(raw_home) == "*":
                continue
            try:
                canonical_live.add(str(Path(raw_home).resolve()))
            except (OSError, RuntimeError, ValueError):
                unknown_live = True
        results: Dict[str, bool] = {}
        digest_conflicts: Dict[str, bool] = {}
        digest_homes: Dict[str, List[Path]] = {}
        drained_homes = self.state.setdefault("claudeLaneDrainedHomes", {})
        for raw_home, entry in list(drained_homes.items()):
            if not isinstance(entry, dict):
                continue
            home = Path(raw_home).resolve()
            canonical = str(home)
            digest = str(entry.get("digest") or "")
            conflict = (
                unknown_live or canonical in canonical_live
                or not self._is_drained(home)
            )
            results[canonical] = conflict
            if digest:
                digest_conflicts[digest] = (
                    digest_conflicts.get(digest, False) or conflict
                )
                digest_homes.setdefault(digest, []).append(home)
            previous_status = str(entry.get("status") or "")
            desired_status = "quarantined" if conflict else "drained"
            if previous_status != desired_status:
                entry["status"] = desired_status
                entry["updatedAt"] = self.now()
                if conflict:
                    _counter(self.state, "lane_store_quarantined")
        for digest, conflict in digest_conflicts.items():
            try:
                path = self.store_path(digest)
                record = read_store_record(path, digest)
            except (InvalidCredential, OSError):
                continue
            ownership = record.get("exclusiveOwnership")
            if not (
                isinstance(ownership, dict)
                and ownership.get("operationKind") in ("migrate", "handoff")
                and ownership.get("state") in ("store", "quarantined")
            ):
                continue
            desired_ownership = "quarantined" if conflict else "store"
            if (
                ownership.get("state") == desired_ownership
                and (
                    conflict
                    or ownership.get("quarantineReason")
                    not in ("drained-home-reoccupied", "")
                )
            ):
                continue
            if (
                not conflict
                and ownership.get("state") == "quarantined"
                and ownership.get("quarantineReason")
                != "drained-home-reoccupied"
            ):
                continue
            updated = copy.deepcopy(record)
            updated["exclusiveOwnership"]["state"] = desired_ownership
            updated["exclusiveOwnership"]["quarantineReason"] = (
                "drained-home-reoccupied" if conflict else ""
            )
            if not conflict:
                updated["exclusiveOwnership"].pop("quarantineReason", None)
            with self._oauth_locks(tuple(digest_homes.get(digest) or ())):
                self._write_store_checked(path, updated, _file_generation(path))
        return results

    def _capture_landing(self, journal: Dict[str, Any], home: Path) -> None:
        """Capture receipt evidence while rollback records still exist."""
        oauth = validate_oauth(read_lane_credential(home).get("claudeAiOauth"))
        journal["landedAccessTokenDigest"] = hashlib.sha256(
            str(oauth["accessToken"]).encode("utf-8")
        ).hexdigest()
        journal["committedAt"] = self.now()
        # The following commit phase durably writes these fields before unlink.

    @staticmethod
    def _commit_started(journal: Mapping[str, Any]) -> bool:
        return journal.get("phase") in {
            HandoffStep.COMMIT.value, HandoffStep.PERSISTENCE.value,
            HandoffStep.ACKNOWLEDGED.value,
        }

    def _persist_and_acknowledge(self, journal: Dict[str, Any]) -> None:
        # Never read credentials after unlink: failures here must leave the
        # Historical context removed
        home = str(journal.get("lane") or "")
        binding = (self.state.get("claudeLaneBindings") or {}).get(home) or {}
        token_digest = journal.get("landedAccessTokenDigest")
        committed_at = journal.get("committedAt")
        if (journal.get("kind") in ("handoff", "exchange")
                and binding.get("digest") == journal.get("toDigest")
                and isinstance(token_digest, str) and len(token_digest) == 64
                and all(c in "0123456789abcdef" for c in token_digest)
                and isinstance(committed_at, (int, float))
                and not isinstance(committed_at, bool)):
            # Legacy journals without precommit evidence may converge account
            # ownership, but cannot acquire same-PID continuation authority.
            previous_receipt = binding.get("handoff") or {}
            replay = previous_receipt.get("operationId") == journal["operationId"]
            if not replay:
                binding["accessTokenDigest"] = token_digest
                binding["credentialChangedAt"] = committed_at
                binding.setdefault("accountIdentityChangedAt", committed_at)
            binding["handoff"] = previous_receipt if replay else {
                "operationId": journal["operationId"], "status": "committed",
                "fromDigest": journal["fromDigest"], "toDigest": journal["toDigest"],
                "accessTokenDigest": token_digest,
                "landedAccessTokenDigest": token_digest,
                "startedAt": journal["startedAt"], "committedAt": committed_at,
                "sessions": journal.get("sessions") or [],
            }
        self._phase(journal, HandoffStep.PERSISTENCE.value)
        if self.persist_state is not None:
            self.persist_state(self.state)
        self._crash_if("post-persistence")
        self._phase(journal, HandoffStep.ACKNOWLEDGED.value)
        self._clear_journal()

    def _durable_store_unlink(self, digest: str) -> bool:
        return _durable_unlink(self.store_path(digest))

    def shadow(self, home: Path, from_email: str, to_email: str, reason: str) -> bool:
        _counter(self.state, "lane_shadow_would_swap")
        if self.log is not None:
            self.log.write(
                "SHADOW lane: would swap %s %s -> %s reason=%s"
                % (home, from_email, to_email, reason)
            )
        return False

    def _commit_migration(self, journal: Mapping[str, Any]) -> None:
        home = Path(str(journal["sourceHome"]))
        digest = str(journal["digest"])
        identity = journal["sourceIdentity"]
        self._attach_drained_entry(
            digest, identity, str(journal.get("operationId") or "legacy"), home,
        )
        self._set_roster_location(digest, identity, "store")
        _operation_counter_once(
            self.state, str(journal.get("operationId") or "legacy"),
            "lane_migrations",
        )

    def _commit_handoff(
        self, journal: Mapping[str, Any], target_identity: Mapping[str, Any],
    ) -> None:
        """Commit both the lane landing and its drained-home roster ownership."""

        operation_id = str(journal.get("operationId") or "legacy")
        from_digest = str(journal["fromDigest"])
        to_digest = str(journal["toDigest"])
        source_identity = journal.get("sourceIdentity")
        self._release_drained_entries(to_digest)
        if isinstance(source_identity, Mapping):
            self._set_roster_location(from_digest, source_identity, "store")
            self._attach_drained_entry(from_digest, source_identity, operation_id)
        self._set_binding(
            Path(str(journal["lane"])), target_identity,
            str(journal.get("slot") or ""), committed_at=journal.get("committedAt"),
        )

    @_skip_on_refresh_lock_contention("")
    def migrate(
        self,
        home: Path,
        slot: str,
        reason: str = "bootstrap",
        mode: str = "enforce",
        control_handle: Any = None,
    ) -> str:
        """Move one idle non-lane OAuth family into the exclusive store."""

        home = home.resolve()
        if mode == "shadow":
            _counter(self.state, "lane_shadow_would_bootstrap_migrate")
            if self.log is not None:
                self.log.write(
                    "SHADOW lane: would bootstrap-migrate home=%s slot=%s reason=%s"
                    % (home, slot, reason)
                )
            return ""
        if mode != "enforce":
            raise LaneError("unknown lane mode")
        self._require_clear_journal("migrate")
        journal: Optional[Dict[str, Any]] = None
        with self._oauth_locks((home,)):
            # The first call is the locked re-inventory.  The second is the
            # last-moment guard after the deterministic race seam: a process
            # that becomes visible there prevents every filesystem mutation.
            self._assert_migration_source(home)
            if self.after_locked_migration_inventory is not None:
                self.after_locked_migration_inventory(home)
            self._assert_migration_source(home)
            credential = read_lane_credential(home)
            oauth = validate_oauth(credential.get("claudeAiOauth"))
            identity = self._lookup_identity(
                str(oauth["accessToken"]), str(slot), control_handle
            )
            digest = account_digest(identity["organizationUuid"], identity["email"])
            operation_id = uuid.uuid4().hex
            store_path = self.store_path(digest)
            expected_generation = _file_generation(store_path)
            ownership = {
                "state": "store",
                "operationKind": "migrate",
                "operationId": operation_id,
                "sourceHome": str(home),
            }
            record = _record_payload(digest, identity, oauth, ownership)
            journal = {
                "schemaVersion": SCHEMA_VERSION,
                "kind": "migrate",
                "operationId": operation_id,
                "sourceHome": str(home),
                "slot": str(slot),
                "digest": digest,
                "sourceIdentity": self._identity_fields(identity),
                "sourceAccessTokenDigest": hashlib.sha256(
                    str(oauth["accessToken"]).encode("utf-8")
                ).hexdigest(),
                "storeGeneration": expected_generation,
                "resultGeneration": _payload_generation(record),
                "reason": reason,
                "startedAt": self.now(),
            }
            self._phase(journal, "migrate-store")
            self._write_store_checked(store_path, record, expected_generation)
            self._crash_if("post-migrate-store")
            self._phase(journal, "migrate-verify-store")
            migrated = read_store_record(store_path, digest)
            if _file_generation(store_path) != journal["resultGeneration"]:
                raise StoreWriteConflict("migrated store verification changed")
            if (migrated.get("exclusiveOwnership") or {}).get("operationId") != operation_id:
                raise InvalidCredential("migrated store ownership proof mismatch")
            self._phase(journal, "migrate-drain")
            self._drain_oauth(home)
            self._crash_if("post-migrate-drain")
            self._phase(journal, "migrate-verify-drain")
            if not self._is_drained(home):
                raise InvalidCredential("source home did not drain")
            self._phase(journal, HandoffStep.COMMIT.value)
            self._commit_migration(journal)
            self._persist_and_acknowledge(journal)
            return digest

    @_skip_on_refresh_lock_contention(False)
    def handoff(
        self,
        home: Path,
        from_identity: Mapping[str, Any],
        target_digest: str,
        reason: str,
        slot: str,
        mode: str = "enforce",
        control_handle: Any = None,
        expected_target_record: Optional[Mapping[str, Any]] = None,
    ) -> bool:
        home = home.resolve()
        if mode == "shadow":
            target = read_store_record(
                self.store_path(target_digest), target_digest,
            )
            fallback = str(from_identity.get("digest") or "unknown")
            return self.shadow(home, str(from_identity.get("email") or fallback),
                               str(target.get("email") or target_digest), reason)
        if mode != "enforce":
            raise LaneError("unknown lane mode")
        self._require_clear_journal("handoff")
        target = self._selectable_store_record(target_digest)
        journal: Optional[Dict[str, Any]] = None
        with self._oauth_locks((home,)):
            try:
                credential = read_lane_credential(home)
                current_oauth = validate_oauth(credential.get("claudeAiOauth"))
                verified_source = self._lookup_identity(
                    str(current_oauth["accessToken"]), slot, control_handle,
                )
                current_digest = account_digest(
                    verified_source["organizationUuid"], verified_source["email"]
                )
                if current_digest == target_digest:
                    raise LaneError("handoff requires distinct account digests")
                current_path = self.store_path(current_digest)
                expected_current = _file_generation(current_path)
                target = self._selectable_store_record(target_digest)
                if (expected_target_record is not None
                        and _payload_generation(target) != _payload_generation(expected_target_record)):
                    raise LaneError("target store generation changed after preflight")
                target_identity = self._identity_fields(target)
                operation_id = uuid.uuid4().hex
                current_record = _record_payload(
                    current_digest,
                    verified_source,
                    current_oauth,
                    {
                        "state": "store",
                        "operationKind": "handoff",
                        "operationId": operation_id,
                        "sourceHome": str(home),
                    },
                )
                journal = {
                    "schemaVersion": SCHEMA_VERSION,
                    "kind": "handoff",
                    "operationId": operation_id,
                    "lane": str(home),
                    "slot": str(slot),
                    "fromDigest": current_digest,
                    "toDigest": target_digest,
                    "sourceIdentity": self._identity_fields(verified_source),
                    "targetIdentity": target_identity,
                    "fromEmail": verified_source["email"],
                    "toEmail": target_identity["email"],
                    "reason": reason,
                    "storeGeneration": expected_current,
                    "startedAt": self.now(),
                }
                if self.handoff_guard is not None and not self.handoff_guard():
                    journal = None
                    raise LaneError("allocation admission changed before harvest")
                self._phase(journal, "harvest")
                self._write_store_checked(current_path, current_record, expected_current)
                _operation_counter_once(
                    self.state, journal["operationId"], "claude_store_harvests"
                )

                self._phase(journal, "verify-harvest")
                read_store_record(current_path, current_digest)

                self._phase(journal, "install")
                # Re-read after taking the CLI locks: a daemon keepalive may
                # have refreshed the stored token before this handoff began.
                if self.handoff_guard is not None and not self.handoff_guard():
                    raise StoreWriteConflict("allocation admission changed before install")
                target = self._selectable_store_record(target_digest)
                if (expected_target_record is not None
                        and _payload_generation(target) != _payload_generation(expected_target_record)):
                    raise StoreWriteConflict("target store generation changed before install")
                self._install_oauth(home, target["claudeAiOauth"])

                self._phase(journal, "verify-landing")
                landed = self._identity_for_live(home, slot, control_handle)
                landed_digest = account_digest(
                    str(landed.get("organizationUuid") or landed.get("org") or ""),
                    str(landed.get("email") or ""),
                )
                if landed_digest != target_digest:
                    raise LandingMismatch("lane landed on an unintended account")

                self._capture_landing(journal, home)
                self._phase(journal, "commit")
                self._durable_store_unlink(target_digest)
                self._crash_if("post-target-unlink")
                self._crash_if("post-unlink")
                _operation_counter_once(
                    self.state, journal["operationId"], "lane_swaps"
                )
                # The verified outgoing identity is the source of truth even
                # when a previous physical-lane binding was crossed/stale.
                # Commit its store address with the target's lane landing.
                self._commit_handoff(journal, target_identity)
                self._persist_and_acknowledge(journal)
                return True
            except (InvalidCredential, LandingMismatch, StoreWriteConflict) as error:
                if journal is None:
                    _counter(self.state, "claude_store_refused_empty")
                    try:
                        binding_digest = account_digest(
                            str(from_identity.get("organizationUuid") or from_identity.get("org") or ""),
                            str(from_identity.get("email") or ""),
                        )
                    except InvalidCredential:
                        binding_digest = str(from_identity.get("digest") or "unknown")
                    self.state.setdefault("claudeLaneAuthDead", {})[binding_digest] = {
                        "at": self.now(), "lane": str(home), "slot": str(slot),
                    }
                    raise EmptyOAuthRecord(str(error)) from error
                if not self._commit_started(journal):
                    self._rollback(journal, lock_held=True)
                raise

    @_skip_on_refresh_lock_contention(False)
    def exchange(
        self,
        home: Path,
        peer_home: Path,
        reason: str,
        slot: str,
        peer_slot: str,
        mode: str = "enforce",
        control_handle: Any = None,
    ) -> bool:
        """Exchange two live lane token families without requiring a store target."""

        home = home.resolve()
        peer_home = peer_home.resolve()
        if home == peer_home:
            raise LaneError("lane exchange requires distinct homes")
        if mode == "shadow":
            return self.shadow(home, str(home), str(peer_home), reason)
        if mode != "enforce":
            raise LaneError("unknown lane mode")
        self._require_clear_journal("exchange")
        journal: Optional[Dict[str, Any]] = None
        with self._oauth_locks((home, peer_home)):
            try:
                source_oauth = validate_oauth(
                    read_lane_credential(home).get("claudeAiOauth")
                )
                target_oauth = validate_oauth(
                    read_lane_credential(peer_home).get("claudeAiOauth")
                )
                source_identity = self._lookup_identity(
                    str(source_oauth["accessToken"]), slot, control_handle,
                )
                target_identity = self._lookup_identity(
                    str(target_oauth["accessToken"]), peer_slot, control_handle,
                )
                source_digest = account_digest(
                    source_identity["organizationUuid"], source_identity["email"]
                )
                target_digest = account_digest(
                    target_identity["organizationUuid"], target_identity["email"]
                )
                if source_digest == target_digest:
                    raise LaneError("exchange requires distinct account digests")
                source_path = self.store_path(source_digest)
                target_path = self.store_path(target_digest)
                source_generation = _file_generation(source_path)
                target_generation = _file_generation(target_path)
                operation_id = uuid.uuid4().hex
                journal = {
                    "schemaVersion": SCHEMA_VERSION,
                    "kind": "exchange",
                    "operationId": operation_id,
                    "lane": str(home),
                    "peerLane": str(peer_home),
                    "slot": str(slot),
                    "peerSlot": str(peer_slot),
                    "fromDigest": source_digest,
                    "toDigest": target_digest,
                    "sourceIdentity": self._identity_fields(source_identity),
                    "targetIdentity": self._identity_fields(target_identity),
                    "reason": reason,
                    "sourceStoreGeneration": source_generation,
                    "targetStoreGeneration": target_generation,
                    "startedAt": self.now(),
                }
                if self.handoff_guard is not None and not self.handoff_guard():
                    journal = None
                    raise LaneError("allocation admission changed before harvest")
                self._phase(journal, HandoffStep.HARVEST.value)
                self._write_store_checked(
                    source_path,
                    _record_payload(
                        source_digest, source_identity, source_oauth,
                        {
                            "state": "store", "operationKind": "handoff",
                            "operationId": operation_id, "sourceHome": str(home),
                        },
                    ),
                    source_generation,
                )
                self._crash_if("post-first-store-harvest")
                self._write_store_checked(
                    target_path,
                    _record_payload(
                        target_digest, target_identity, target_oauth,
                        {
                            "state": "store", "operationKind": "handoff",
                            "operationId": operation_id,
                            "sourceHome": str(peer_home),
                        },
                    ),
                    target_generation,
                )
                _operation_counter_once(
                    self.state, journal["operationId"], "claude_store_harvests"
                )
                self._phase(journal, HandoffStep.VERIFY_HARVEST.value)
                read_store_record(source_path, source_digest)
                read_store_record(target_path, target_digest)
                self._phase(journal, HandoffStep.INSTALL.value)
                if self.handoff_guard is not None and not self.handoff_guard():
                    raise StoreWriteConflict("allocation admission changed before install")
                self._install_oauth(home, target_oauth)
                self._crash_if("post-first-install")
                self._install_oauth(peer_home, source_oauth)
                self._crash_if("post-second-install")
                self._phase(journal, HandoffStep.VERIFY_LANDING.value)
                landed = self._identity_for_live(home, slot, control_handle)
                peer_landed = self._identity_for_live(
                    peer_home, peer_slot, control_handle
                )
                if (
                    account_digest(landed["organizationUuid"], landed["email"])
                    != target_digest
                    or account_digest(
                        peer_landed["organizationUuid"], peer_landed["email"]
                    ) != source_digest
                ):
                    raise LandingMismatch("lane exchange landed unintended identities")
                self._capture_landing(journal, home)
                self._phase(journal, HandoffStep.COMMIT.value)
                self._durable_store_unlink(target_digest)
                self._crash_if("post-target-unlink")
                self._durable_store_unlink(source_digest)
                self._crash_if("post-source-unlink")
                self._crash_if("post-unlink")
                _operation_counter_once(
                    self.state, journal["operationId"], "lane_swaps"
                )
                self._set_binding(home, target_identity, slot, committed_at=journal.get("committedAt"))
                self._set_binding(peer_home, source_identity, peer_slot)
                self._persist_and_acknowledge(journal)
                return True
            except (InvalidCredential, LandingMismatch, StoreWriteConflict):
                if journal is not None and not self._commit_started(journal):
                    self._rollback(journal, lock_held=True)
                raise

    def _rollback(self, journal: Mapping[str, Any], lock_held: bool = False) -> None:
        home = Path(str(journal["lane"]))
        from_digest = str(journal["fromDigest"])
        source = self.store_path(from_digest)
        if str(journal.get("kind") or "handoff") == "exchange":
            peer_home = Path(str(journal["peerLane"]))
            to_digest = str(journal["toDigest"])
            target = self.store_path(to_digest)
            if not source.exists() or not target.exists():
                raise LaneError("exchange rollback records are unavailable")
            source_record = read_store_record(source, from_digest)
            target_record = read_store_record(target, to_digest)
            lock = contextlib.nullcontext() if lock_held else self._oauth_locks((home, peer_home))
            with lock:
                self._install_oauth(home, source_record["claudeAiOauth"])
                self._install_oauth(peer_home, target_record["claudeAiOauth"])
            self._durable_store_unlink(from_digest)
            self._durable_store_unlink(to_digest)
            self._set_binding(
                home, journal["sourceIdentity"], str(journal.get("slot") or "")
            )
            self._set_binding(
                peer_home, journal["targetIdentity"],
                str(journal.get("peerSlot") or ""),
            )
            self._persist_and_acknowledge(dict(journal))
            return
        if source.exists():
            previous = read_store_record(source, from_digest)
            lock = contextlib.nullcontext() if lock_held else self._oauth_locks((home,))
            with lock:
                self._install_oauth(home, previous["claudeAiOauth"])
                read_lane_credential(home)
            self._durable_store_unlink(from_digest)
        source_identity = journal.get("sourceIdentity")
        if isinstance(source_identity, Mapping):
            self._set_binding(home, source_identity, str(journal.get("slot") or ""))
        self._persist_and_acknowledge(dict(journal))

    @_skip_on_refresh_lock_contention(False)
    def recover(
        self, control_handle: Any = None, mode: str = "enforce",
        readback_guard: Optional[Callable[[], bool]] = None,
    ) -> bool:
        """Replay or roll back one unfinished handoff in a single startup."""

        if not self.journal_path.exists():
            return False
        if mode == "shadow":
            if self.log is not None:
                self.log.write("SHADOW lane: pending journal preserved", "WARN")
            return False
        journal = _read_object(self.journal_path)
        if readback_guard is not None and journal.get("kind", "handoff") != "handoff":
            return False
        if str(journal.get("kind") or "handoff") == "keepalive":
            return self._recover_keepalive(journal)
        if str(journal.get("kind") or "handoff") == "exchange":
            return self._recover_exchange(journal, control_handle)
        if str(journal.get("kind") or "handoff") == "migrate":
            return self._recover_migrate(journal)
        home = Path(str(journal.get("lane") or ""))
        from_digest = str(journal.get("fromDigest") or "")
        to_digest = str(journal.get("toDigest") or "")
        slot = str(journal.get("slot") or "lane")
        operation_id = str(journal.get("operationId") or "legacy")
        source_exists = self.store_path(from_digest).exists()
        with self._oauth_locks((home,)):
            if readback_guard is not None and not readback_guard():
                return False
            try:
                identity = self._identity_for_live(home, slot, control_handle)
            except IdentityUnavailable:
                return False
            except InvalidCredential:
                if readback_guard is not None:
                    return False
                self._rollback(journal, lock_held=True)
                return True
            live_digest = account_digest(
                str(identity.get("organizationUuid") or identity.get("org") or ""),
                str(identity.get("email") or ""),
            )
            if readback_guard is not None and not readback_guard():
                return False
            _operation_counter_once(
                self.state, operation_id, "claude_handoff_recoveries"
            )
            if live_digest == to_digest:
                if source_exists:
                    _operation_counter_once(
                        self.state, operation_id, "claude_store_harvests"
                    )
                self._durable_store_unlink(to_digest)
                target_identity = journal.get("targetIdentity")
                if not isinstance(target_identity, Mapping):
                    # A fold-1 journal may predate complete identity fields. The
                    # locked provider proof is sufficient when the live digest
                    # already matches the journal target.
                    target_identity = identity
                self._commit_handoff(journal, target_identity)
                _operation_counter_once(self.state, operation_id, "lane_swaps")
                self._persist_and_acknowledge(journal)
                return True
            if live_digest == from_digest:
                # Harvest did not install. The live record owns the token family;
                # remove only the journal-created duplicate.
                if source_exists:
                    _operation_counter_once(
                        self.state, operation_id, "claude_store_harvests"
                    )
                self._durable_store_unlink(from_digest)
                source_identity = journal.get("sourceIdentity")
                if isinstance(source_identity, Mapping):
                    self._set_binding(home, source_identity, slot)
                self._persist_and_acknowledge(journal)
                return True
            if readback_guard is not None:
                return False
            self._rollback(journal, lock_held=True)
            return True

    @_skip_on_refresh_lock_contention(False)
    def _recover_migrate(
        self, journal: Dict[str, Any],
    ) -> bool:
        home = Path(str(journal.get("sourceHome") or "")).resolve()
        digest = str(journal.get("digest") or "")
        operation_id = str(journal.get("operationId") or "legacy")
        identity = journal.get("sourceIdentity")
        if not isinstance(identity, Mapping):
            raise InvalidCredential("migration journal has no source identity")
        path = self.store_path(digest)
        with self._oauth_locks((home,)):
            if not self._is_drained(home):
                self._assert_migration_source(home)
                if self.after_locked_migration_inventory is not None:
                    self.after_locked_migration_inventory(home)
                self._assert_migration_source(home)
            try:
                payload = read_lane_credential(home)
                oauth = validate_oauth(payload.get("claudeAiOauth"))
                token_digest = hashlib.sha256(
                    str(oauth["accessToken"]).encode("utf-8")
                ).hexdigest()
                if not hmac.compare_digest(token_digest, str(
                    journal.get("sourceAccessTokenDigest") or ""
                )):
                    raise LandingMismatch(
                        "migration source changed identity before recovery"
                    )
                try:
                    stored = read_store_record(path, digest)
                except InvalidCredential:
                    stored = None
                ownership = (
                    stored.get("exclusiveOwnership")
                    if isinstance(stored, Mapping) else None
                )
                if not (
                    isinstance(ownership, Mapping)
                    and ownership.get("operationId") == operation_id
                    and _file_generation(path) == journal.get("resultGeneration")
                ):
                    if _file_generation(path) != journal.get("storeGeneration"):
                        raise StoreWriteConflict(
                            "migration store changed before recovery"
                        )
                    record = _record_payload(
                        digest,
                        identity,
                        oauth,
                        {
                            "state": "store",
                            "operationKind": "migrate",
                            "operationId": operation_id,
                            "sourceHome": str(home),
                        },
                    )
                    self._write_store_checked(
                        path, record, journal.get("storeGeneration")
                    )
                self._phase(journal, "migrate-verify-store")
                read_store_record(path, digest)
                self._phase(journal, "migrate-drain")
                self._drain_oauth(home)
            except EmptyOAuthRecord:
                if not self._is_drained(home):
                    raise
                stored = read_store_record(path, digest)
                ownership = stored.get("exclusiveOwnership")
                if not isinstance(ownership, Mapping) or (
                    ownership.get("operationId") != operation_id
                ):
                    raise InvalidCredential(
                        "drained migration has no matching store owner"
                    )
            self._phase(journal, "migrate-verify-drain")
            if not self._is_drained(home):
                raise InvalidCredential("migration recovery did not drain source")
            self._phase(journal, HandoffStep.COMMIT.value)
            self._commit_migration(journal)
            _operation_counter_once(
                self.state, operation_id, "claude_handoff_recoveries"
            )
            self._persist_and_acknowledge(journal)
            return True

    @_skip_on_refresh_lock_contention(False)
    def _recover_exchange(
        self, journal: Dict[str, Any], control_handle: Any,
    ) -> bool:
        home = Path(str(journal.get("lane") or ""))
        peer_home = Path(str(journal.get("peerLane") or ""))
        source_digest = str(journal.get("fromDigest") or "")
        target_digest = str(journal.get("toDigest") or "")
        if not source_digest or source_digest == target_digest:
            raise LaneError("exchange journal requires distinct account digests")
        operation_id = str(journal.get("operationId") or "legacy")
        with self._oauth_locks((home, peer_home)):
            source_record: Optional[Dict[str, Any]] = None
            target_record: Optional[Dict[str, Any]] = None
            try:
                source_record = read_store_record(
                    self.store_path(source_digest), source_digest
                )
                target_record = read_store_record(
                    self.store_path(target_digest), target_digest
                )
                _operation_counter_once(
                    self.state, operation_id, "claude_store_harvests"
                )
            except InvalidCredential:
                pass
            try:
                first = self._identity_for_live(
                    home, str(journal.get("slot") or "lane"), control_handle
                )
                second = self._identity_for_live(
                    peer_home, str(journal.get("peerSlot") or "peer"), control_handle
                )
            except IdentityUnavailable:
                return False
            except InvalidCredential:
                if source_record is None or target_record is None:
                    raise
                phase = str(journal.get("phase") or "")
                completing = phase in {
                    HandoffStep.INSTALL.value,
                    HandoffStep.VERIFY_LANDING.value,
                    HandoffStep.COMMIT.value,
                    HandoffStep.PERSISTENCE.value,
                    HandoffStep.ACKNOWLEDGED.value,
                }
                self._install_oauth(
                    home,
                    (target_record if completing else source_record)["claudeAiOauth"],
                )
                self._install_oauth(
                    peer_home,
                    (source_record if completing else target_record)["claudeAiOauth"],
                )
                first = self._identity_for_live(
                    home, str(journal.get("slot") or "lane"), control_handle
                )
                second = self._identity_for_live(
                    peer_home,
                    str(journal.get("peerSlot") or "peer"),
                    control_handle,
                )
            first_digest = account_digest(first["organizationUuid"], first["email"])
            second_digest = account_digest(second["organizationUuid"], second["email"])
            _operation_counter_once(
                self.state, operation_id, "claude_handoff_recoveries"
            )
            if first_digest == target_digest and second_digest == source_digest:
                _operation_counter_once(
                    self.state, operation_id, "claude_store_harvests"
                )
            elif first_digest == source_digest and second_digest == target_digest:
                self._durable_store_unlink(source_digest)
                self._durable_store_unlink(target_digest)
                self._set_binding(
                    home, journal["sourceIdentity"],
                    str(journal.get("slot") or ""),
                )
                self._set_binding(
                    peer_home, journal["targetIdentity"],
                    str(journal.get("peerSlot") or ""),
                )
                self._persist_and_acknowledge(journal)
                return True
            elif first_digest == target_digest and second_digest == target_digest:
                source = read_store_record(self.store_path(source_digest), source_digest)
                self._install_oauth(peer_home, source["claudeAiOauth"])
            elif first_digest == source_digest and second_digest == source_digest:
                target = read_store_record(self.store_path(target_digest), target_digest)
                self._install_oauth(home, target["claudeAiOauth"])
            else:
                self._rollback(journal, lock_held=True)
                return True
            if not self._commit_started(journal):
                # Historical context removed
                # Historical context removed
                try:
                    first = self._identity_for_live(
                        home, str(journal.get("slot") or "lane"), control_handle,
                    )
                    second = self._identity_for_live(
                        peer_home, str(journal.get("peerSlot") or "peer"), control_handle,
                    )
                except IdentityUnavailable:
                    return False
                if (account_digest(first["organizationUuid"], first["email"]) != target_digest
                        or account_digest(second["organizationUuid"], second["email"]) != source_digest):
                    raise LandingMismatch("recovered exchange landed unintended identities")
                self._capture_landing(journal, home)
                # Persist token and epoch evidence before the first unlink. ACK
                # Historical context removed
                # baseline or reread a renewed token as original landing proof.
                self._phase(journal, HandoffStep.COMMIT.value)
            self._durable_store_unlink(target_digest)
            self._crash_if("post-target-unlink")
            self._durable_store_unlink(source_digest)
            self._crash_if("post-source-unlink")
            _operation_counter_once(self.state, operation_id, "lane_swaps")
            self._set_binding(
                home, journal["targetIdentity"], str(journal.get("slot") or ""),
                committed_at=journal.get("committedAt"),
            )
            self._set_binding(
                peer_home, journal["sourceIdentity"],
                str(journal.get("peerSlot") or ""),
            )
            self._persist_and_acknowledge(journal)
            return True

    def _recover_keepalive(self, journal: Dict[str, Any]) -> bool:
        digest = str(journal.get("digest") or "")
        operation_id = str(journal.get("operationId") or "legacy")
        path = self.store_path(digest)
        read_store_record(path, digest)
        if _file_generation(path) == journal.get("resultGeneration"):
            _operation_counter_once(
                self.state, operation_id, "claude_store_refreshes"
            )
        self._persist_and_acknowledge(journal)
        return True


@_skip_on_refresh_lock_contention(False)
def refresh_stored_account(
    manager: LaneManager,
    digest: str,
    runner: Callable[[Path, Dict[str, str]], int],
) -> bool:
    """Refresh one inactive record with a token-free, replayable write-back journal."""

    manager._require_clear_journal("keepalive")
    path = manager.store_path(digest)
    original_generation = _file_generation(path)
    record = read_store_record(path, digest)
    manager.config_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory(prefix=".claude-store-refresh-", dir=manager.config_root) as raw:
        temporary_home = Path(raw)
        os.chmod(temporary_home, 0o700)
        credential = temporary_home / CREDENTIAL_NAME
        _atomic_json(credential, {"claudeAiOauth": record["claudeAiOauth"]})
        environment = {"CLAUDE_CONFIG_DIR": str(temporary_home)}
        # The Claude child takes this temporary home's refresh locks itself.
        # Holding them across the launch would deadlock the refresh we asked it
        # to perform.  No session can discover this unpointed random home.
        if runner(temporary_home, environment) != 0:
            return False
        with manager._oauth_locks((temporary_home,)):
            refreshed = validate_oauth(read_lane_credential(temporary_home).get("claudeAiOauth"))
        updated = dict(record)
        updated["claudeAiOauth"] = refreshed
        result_generation = _payload_generation(updated)
        # The runner is intentionally outside the global journal. Re-check at
        # the last safe boundary so it can never replace recovery authority
        # created while the isolated child was refreshing.
        with manager.mutation_guard():
            manager._require_clear_journal("keepalive")
            journal = {
                "schemaVersion": SCHEMA_VERSION,
                "kind": "keepalive",
                "operationId": uuid.uuid4().hex,
                "digest": digest,
                "targetIdentity": {
                    "organizationUuid": str(record.get("organizationUuid") or ""),
                    "email": str(record.get("email") or ""),
                },
                "storeGeneration": original_generation,
                "resultGeneration": result_generation,
                "startedAt": manager.now(),
            }
            manager._phase(journal, "keepalive-write")
            try:
                manager._write_store_checked(path, updated, original_generation)
            except StoreWriteConflict:
                manager._persist_and_acknowledge(journal)
                raise
            manager._crash_if("post-keepalive-write")
            _operation_counter_once(
                manager.state, journal["operationId"], "claude_store_refreshes"
            )
            manager._persist_and_acknowledge(journal)
    return True
