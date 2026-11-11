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
    "claude_store_harvests",
    "claude_store_refused_empty",
    "claude_store_refreshes",
    "claude_store_write_conflicts",
    "claude_drained_entry_repaired",
    "claude_refresh_lock_contended",
    "claude_refresh_lock_broken_stale",
    "claude_refresh_lock_file_repaired",
    "claude_registry_reconciled",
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
    """Bridge one unknown rotated token from its atomic credential receipt.

    ``receipt`` is the token-free top-level member written in the same atomic
    .credentials.json replacement as the new OAuth record. The caller reads
    both from one atomic document snapshot. It names both exact access-token digests,
    the already proved account, and the original account-generation clock.
    """
    if not isinstance(previous, Mapping) or not isinstance(receipt, Mapping):
        return None
    token = str(token_digest or "")
    old_token = str(previous.get("accessTokenDigest") or "")
    if not all(re.fullmatch(r"[0-9a-f]{64}", value or "") for value in (token, old_token)):
        return None
    generation = previous.get("accountIdentityChangedAt")
    completed = receipt.get("completedAt")
    if (
        type(generation) not in (int, float)
        or type(completed) not in (int, float)
        or not 0 <= generation <= completed <= now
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
        "credentialChangedAt": float(completed),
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


    def _persist_and_acknowledge(self, journal: Dict[str, Any]) -> None:
        self._phase(journal, HandoffStep.PERSISTENCE.value)
        if self.persist_state is not None:
            self.persist_state(self.state)
        self._crash_if("post-persistence")
        self._phase(journal, HandoffStep.ACKNOWLEDGED.value)
        self._clear_journal()

    @_skip_on_refresh_lock_contention(False)
    def recover(
        self, control_handle: Any = None, mode: str = "enforce",
        readback_guard: Optional[Callable[[], bool]] = None,
    ) -> bool:
        """Replay a private keepalive journal; leave old lane journals untouched."""
        if not self.journal_path.exists():
            return False
        journal = _read_object(self.journal_path)
        if journal.get("kind") != "keepalive":
            return False
        return self._recover_keepalive(journal)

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
