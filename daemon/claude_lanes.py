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
import fcntl
import hashlib
import json
import os
import stat
import tempfile
import time
import uuid
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple


CREDENTIAL_NAME = ".credentials.json"
REFRESH_LOCK_NAME = ".oauth_refresh.lock"
STORE_DIR_NAME = "claude-store"
JOURNAL_NAME = "claude-lane-journal.json"
SCHEMA_VERSION = 1
LANE_COUNTERS = (
    "lane_shadow_would_swap",
    "lane_swaps",
    "claude_store_harvests",
    "claude_store_refused_empty",
    "claude_store_refreshes",
    "claude_store_write_conflicts",
    "claude_handoff_recoveries",
)


class LaneError(RuntimeError):
    """A lane operation failed without invalidating the live credential."""


class InvalidCredential(LaneError):
    """A live or stored OAuth record is missing required material."""


class StoreWriteConflict(LaneError):
    """A stored record changed after the operation journaled its generation."""


class LandingMismatch(LaneError):
    """The installed access token did not identify as the intended account."""


class EmptyOAuthRecord(InvalidCredential):
    """The CLI left an empty/partial token family after an invalid grant."""


class StoreConflict(StoreWriteConflict):
    """Compatibility name for a generation conflict at a machine boundary."""


class InjectedCrash(RuntimeError):
    """Offline fault-injection marker used by the invariant suite."""


class HandoffStep(Enum):
    HARVEST = "harvest"
    VERIFY_HARVEST = "verify-harvest"
    INSTALL = "install"
    VERIFY_LANDING = "verify-landing"
    COMMIT = "commit"


def account_digest(organization_uuid: str, email: str) -> str:
    """Return the stable token-independent account identity used by the store."""

    organization = str(organization_uuid or "").strip()
    address = str(email or "").strip().lower()
    if not organization or not address:
        raise InvalidCredential("account identity requires organization UUID and email")
    return hashlib.sha256((organization + "\0" + address).encode("utf-8")).hexdigest()


def configured_lanes(config: Mapping[str, Any]) -> Tuple[Path, ...]:
    """Validate the optional, exactly-two Linux lane configuration."""

    raw = config.get("lanes", []) if isinstance(config, Mapping) else []
    if raw in (None, []):
        return tuple()
    if not isinstance(raw, list) or len(raw) != 2:
        raise LaneError("claude.lanes must be empty or contain exactly two homes")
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
) -> Dict[str, Any]:
    organization = str(identity.get("organizationUuid") or identity.get("org") or "")
    email = str(identity.get("email") or "")
    if account_digest(organization, email) != digest:
        raise InvalidCredential("record identity does not match its digest")
    return {
        "schemaVersion": SCHEMA_VERSION,
        "digest": digest,
        "organizationUuid": organization,
        "email": email,
        "claudeAiOauth": validate_oauth(dict(oauth)),
    }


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


def _atomic_json(path: Path, payload: Mapping[str, Any], mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path.parent, 0o700)
    descriptor, temporary = tempfile.mkstemp(prefix=".%s." % path.name, dir=str(path.parent))
    try:
        os.fchmod(descriptor, mode)
        content = (json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
        os.write(descriptor, content)
        os.fsync(descriptor)
        os.close(descriptor)
        descriptor = -1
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


@contextlib.contextmanager
def oauth_locks(homes: Iterable[Path]) -> Iterator[None]:
    """Hold Claude's current and legacy credential locks in canonical order."""

    descriptors: List[int] = []
    paths: List[Path] = []
    for home in homes:
        canonical = home.resolve()
        credential = canonical / CREDENTIAL_NAME
        paths.extend((canonical / REFRESH_LOCK_NAME, Path(str(credential.resolve()) + ".lock")))
    try:
        for path in sorted(set(paths), key=str):
            descriptor = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
            os.fchmod(descriptor, 0o600)
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            descriptors.append(descriptor)
        yield
    finally:
        for descriptor in reversed(descriptors):
            try:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            finally:
                os.close(descriptor)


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

    ``identity_lookup(access_token, lane_slot)`` must use the daemon's existing
    provider admission boundary and return an identity containing ``email`` and
    ``organizationUuid``.  Tests inject it; this module never opens a network
    connection of its own.
    """

    def __init__(
        self,
        config_root: Path,
        state: Dict[str, Any],
        identity_lookup: Callable[[str, str], Optional[Mapping[str, Any]]],
        log: Optional[Any] = None,
        now: Callable[[], float] = time.time,
        before_store_replace: Optional[Callable[[Path], None]] = None,
        crash_before: Optional[str] = None,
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
        ensure_lane_counters(state)

    def store_path(self, digest: str) -> Path:
        if len(digest) != 64 or any(character not in "0123456789abcdef" for character in digest):
            raise InvalidCredential("invalid account digest")
        return self.store_dir / (digest + ".json")

    def _write_journal(self, journal: Mapping[str, Any]) -> None:
        safe = dict(journal)
        if "claudeAiOauth" in json.dumps(safe):
            raise LaneError("journal must remain token-free")
        _atomic_json(self.journal_path, safe)

    def _phase(self, journal: Dict[str, Any], phase: str) -> None:
        journal["phase"] = phase
        journal["updatedAt"] = self.now()
        self._write_journal(journal)
        crash_phase = (
            self.crash_before.value
            if isinstance(self.crash_before, HandoffStep) else self.crash_before
        )
        if crash_phase == phase:
            raise InjectedCrash("injected crash before %s" % phase)

    def _clear_journal(self) -> None:
        try:
            self.journal_path.unlink()
        except FileNotFoundError:
            return
        directory = os.open(self.config_root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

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
        payload = read_lane_credential(home)
        payload["claudeAiOauth"] = validate_oauth(dict(oauth))
        credential = home / CREDENTIAL_NAME
        previous_mtime_ns = credential.stat().st_mtime_ns
        _atomic_json(credential, payload)
        now_ns = max(time.time_ns(), previous_mtime_ns + 1)
        os.utime(credential, ns=(now_ns, now_ns))

    def _identity_for_live(self, home: Path, slot: str) -> Mapping[str, Any]:
        oauth = validate_oauth(read_lane_credential(home).get("claudeAiOauth"))
        identity = self.identity_lookup(str(oauth["accessToken"]), slot)
        if not isinstance(identity, Mapping):
            raise LandingMismatch("landing identity was not available through provider gate")
        account_digest(
            str(identity.get("organizationUuid") or identity.get("org") or ""),
            str(identity.get("email") or ""),
        )
        return identity

    def shadow(self, home: Path, from_email: str, to_email: str, reason: str) -> bool:
        _counter(self.state, "lane_shadow_would_swap")
        if self.log is not None:
            self.log.write(
                "SHADOW lane: would swap %s %s -> %s reason=%s"
                % (home, from_email, to_email, reason)
            )
        return False

    def handoff(
        self,
        home: Path,
        from_identity: Mapping[str, Any],
        target_digest: str,
        reason: str,
        slot: str,
        mode: str = "enforce",
    ) -> bool:
        home = home.resolve()
        current_digest = account_digest(
            str(from_identity.get("organizationUuid") or from_identity.get("org") or ""),
            str(from_identity.get("email") or ""),
        )
        target = read_store_record(self.store_path(target_digest), target_digest)
        if mode == "shadow":
            return self.shadow(home, str(from_identity.get("email") or current_digest),
                               str(target.get("email") or target_digest), reason)
        if mode != "enforce":
            raise LaneError("unknown lane mode")
        if self.journal_path.exists():
            self.recover()
        try:
            credential = read_lane_credential(home)
            current_oauth = validate_oauth(credential.get("claudeAiOauth"))
        except InvalidCredential as error:
            _counter(self.state, "claude_store_refused_empty")
            self.state.setdefault("claudeLaneAuthDead", {})[current_digest] = {
                "at": self.now(), "lane": str(home), "slot": str(slot),
            }
            raise EmptyOAuthRecord(str(error)) from error
        current_record = _record_payload(current_digest, from_identity, current_oauth)
        current_path = self.store_path(current_digest)
        expected_current = _file_generation(current_path)
        journal: Dict[str, Any] = {
            "schemaVersion": SCHEMA_VERSION,
            "operationId": uuid.uuid4().hex,
            "lane": str(home),
            "slot": str(slot),
            "fromDigest": current_digest,
            "toDigest": target_digest,
            "fromEmail": str(from_identity.get("email") or ""),
            "toEmail": str(target.get("email") or ""),
            "reason": reason,
            "storeGeneration": expected_current,
            "startedAt": self.now(),
        }
        with oauth_locks((home,)):
            try:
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
                target = read_store_record(self.store_path(target_digest), target_digest)
                self._install_oauth(home, target["claudeAiOauth"])

                self._phase(journal, "verify-landing")
                landed = self._identity_for_live(home, slot)
                landed_digest = account_digest(
                    str(landed.get("organizationUuid") or landed.get("org") or ""),
                    str(landed.get("email") or ""),
                )
                if landed_digest != target_digest:
                    raise LandingMismatch("lane landed on an unintended account")

                self._phase(journal, "commit")
                self.store_path(target_digest).unlink()
                _operation_counter_once(
                    self.state, journal["operationId"], "lane_swaps"
                )
                bindings = self.state.setdefault("claudeLaneBindings", {})
                bindings[str(home)] = {
                    "digest": target_digest,
                    "email": target.get("email") or "",
                    "organizationUuid": target.get("organizationUuid") or "",
                    "at": self.now(),
                }
                self._clear_journal()
                return True
            except (InvalidCredential, LandingMismatch, StoreWriteConflict):
                self._rollback(journal, lock_held=True)
                raise

    def _rollback(self, journal: Mapping[str, Any], lock_held: bool = False) -> None:
        home = Path(str(journal["lane"]))
        from_digest = str(journal["fromDigest"])
        source = self.store_path(from_digest)
        if source.exists():
            previous = read_store_record(source, from_digest)
            lock = contextlib.nullcontext() if lock_held else oauth_locks((home,))
            with lock:
                self._install_oauth(home, previous["claudeAiOauth"])
                read_lane_credential(home)
            source.unlink()
        self._clear_journal()

    def recover(self) -> bool:
        """Replay or roll back one unfinished handoff in a single startup."""

        if not self.journal_path.exists():
            return False
        journal = _read_object(self.journal_path)
        home = Path(str(journal.get("lane") or ""))
        from_digest = str(journal.get("fromDigest") or "")
        to_digest = str(journal.get("toDigest") or "")
        slot = str(journal.get("slot") or "lane")
        operation_id = str(journal.get("operationId") or "legacy")
        source_exists = self.store_path(from_digest).exists()
        _operation_counter_once(
            self.state, operation_id, "claude_handoff_recoveries"
        )
        # The live lane is always the first authority: if it is structurally
        # invalid, recover the harvested prior record.  If it is valid, use the
        # provider-gated identity proof to decide whether install landed.
        try:
            identity = self._identity_for_live(home, slot)
            live_digest = account_digest(
                str(identity.get("organizationUuid") or identity.get("org") or ""),
                str(identity.get("email") or ""),
            )
        except (InvalidCredential, LandingMismatch):
            live_digest = ""
        if live_digest == to_digest:
            if source_exists:
                _operation_counter_once(
                    self.state, operation_id, "claude_store_harvests"
                )
            try:
                self.store_path(to_digest).unlink()
            except FileNotFoundError:
                pass
            target_identity = {
                "digest": to_digest,
                "email": journal.get("toEmail") or "",
                "at": self.now(),
            }
            self.state.setdefault("claudeLaneBindings", {})[str(home)] = target_identity
            _operation_counter_once(self.state, operation_id, "lane_swaps")
            self._clear_journal()
            return True
        if live_digest == from_digest:
            # Harvest did not install.  The live record owns the token family;
            # remove only the journal-created duplicate.
            if source_exists:
                _operation_counter_once(
                    self.state, operation_id, "claude_store_harvests"
                )
            try:
                self.store_path(from_digest).unlink()
            except FileNotFoundError:
                pass
            self._clear_journal()
            return True
        self._rollback(journal)
        return True


def refresh_stored_account(
    manager: LaneManager,
    digest: str,
    runner: Callable[[Path, Dict[str, str]], int],
) -> bool:
    """Refresh one inactive record without making it selectable by sessions."""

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
        with oauth_locks((temporary_home,)):
            refreshed = validate_oauth(read_lane_credential(temporary_home).get("claudeAiOauth"))
        updated = dict(record)
        updated["claudeAiOauth"] = refreshed
        manager._write_store_checked(path, updated, original_generation)
    _counter(manager.state, "claude_store_refreshes")
    return True


def bind_pane_digest(state: Dict[str, Any], pane: str, home: str, observed_at: float) -> Optional[str]:
    """Freeze the account live at hit time into the pane's durable binding."""

    binding = (state.get("claudeLaneBindings") or {}).get(str(Path(home).resolve()))
    digest = binding.get("digest") if isinstance(binding, dict) else None
    if not isinstance(digest, str) or not digest:
        return None
    pane_state = state.setdefault("claudePanes", {}).setdefault(str(pane), {})
    pane_state["accountDigest"] = digest
    pane_state["accountDigestObservedAt"] = observed_at
    return digest
