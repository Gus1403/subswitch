"""Wake the daemon for exact Claude transcript quota errors.

Only the daemon thread runs policy or acts. This thread reads append-only JSONL
and supplies pane IDs; the ordinary scoped tick rechecks every action guard.
"""

from collections import deque
import copy
import ctypes
import hashlib
import json
import os
from pathlib import Path
import select
import statistics
import sys
import threading
import time
from typing import Any, Callable


SCOPE_PREFIX = "@wall-events:"
MAX_TARGETS = 512
MAX_LINE = 1024 * 1024
MAX_SEEN = 2048
MAX_LATENCIES = 64
INOTIFY_MASK = 0x00000002 | 0x00000004 | 0x00000100 | 0x00000080 | 0x00000400 | 0x00000800


class ClaudeWallEvents:
    def __init__(self, recognize: Callable[..., dict], log: Any, *, interval: float = 2.0):
        self.recognize = recognize
        self.log = log
        self.interval = interval
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._targets: dict[Path, tuple[str, str]] = {}
        self._offsets: dict[Path, tuple[int, int, int, int, bytes]] = {}
        self._pending: dict[str, tuple[str, float]] = {}
        self._seen: set[tuple[str, bytes]] = set()
        self._seen_order: deque[tuple[str, bytes]] = deque()
        self._seen_count = 0
        self._errors = 0
        self._logged_errors: set[str] = set()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="claude-wall-events", daemon=True)
        self._thread.start()

    def is_alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=3)

    def update_from_state(self, state: dict) -> None:
        """Track only exact UUID files retained by the latest managed pane scan."""
        targets: dict[Path, tuple[str, str]] = {}
        panes = state.get("claudePanes") or {}
        scan = state.get("claudePaneScan") or {}
        if not isinstance(panes, dict) or not isinstance(scan, dict):
            return
        live = set(scan.get("capturedPanes") or [])
        for pane in live:
            row = panes.get(pane) or {}
            if not isinstance(row, dict):
                continue
            uuid = str(row.get("sessionId") or "").lower()
            path = Path(str(row.get("jsonlPath") or ""))
            if (len(targets) >= MAX_TARGETS or not uuid or not path.is_absolute()
                    or path.name.lower() != uuid + ".jsonl"):
                continue
            targets[path] = (str(pane), uuid)
        with self._lock:
            for path in set(self._offsets) - set(targets):
                self._offsets.pop(path, None)
            for path in set(targets) - set(self._targets):
                try:
                    stat = path.stat()
                    with path.open("rb") as source:
                        head = source.read(512)
                    prefix = hashlib.blake2b(head[:min(stat.st_size, 512)], digest_size=8).digest()
                    self._offsets[path] = (stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, prefix)
                except FileNotFoundError:
                    self._offsets[path] = (0, 0, 0, 0, b"")
                except OSError as error:
                    self._error(type(error).__name__, error)
                    self._offsets[path] = (0, 0, 0, 0, b"")
            self._targets = targets

    def wait(self, timeout: float) -> bool:
        return self._wake.wait(timeout)

    def drain(self) -> tuple[dict[str, tuple[str, float]], int, int]:
        with self._lock:
            pending, seen, errors = self._pending, self._seen_count, self._errors
            self._pending, self._seen_count, self._errors = {}, 0, 0
            self._wake.clear()
            return pending, seen, errors

    def _error(self, kind: str, error: BaseException) -> None:
        self._errors += 1
        self._wake.set()
        if kind not in self._logged_errors:
            self._logged_errors.add(kind)
            self.log.write("Claude wall event watcher %s: %s" % (kind, error), "WARN")

    def _remember(self, key: tuple[str, bytes]) -> bool:
        if key in self._seen:
            return False
        self._seen.add(key)
        self._seen_order.append(key)
        while len(self._seen_order) > MAX_SEEN:
            self._seen.remove(self._seen_order.popleft())
        return True

    def scan_once(self) -> None:
        """A bounded poll also closes gaps after inotify overflow or restart."""
        with self._lock:
            targets = tuple(self._targets.items())
        for path, (pane, uuid) in targets:
            try:
                with path.open("rb") as source:
                    stat = os.fstat(source.fileno())
                    head = source.read(512)
                    with self._lock:
                        old_inode, offset, old_mtime, old_ctime, old_prefix = self._offsets.get(
                            path, (stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns,
                                   hashlib.blake2b(head[:min(stat.st_size, 512)], digest_size=8).digest()))
                    prefix_changed = (hashlib.blake2b(
                        head[:min(offset, 512)], digest_size=8).digest() != old_prefix)
                    replaced = (stat.st_ino != old_inode or stat.st_size < offset
                                or prefix_changed
                                or (stat.st_size == offset and
                                    (stat.st_mtime_ns != old_mtime
                                     or stat.st_ctime_ns != old_ctime)))
                    if replaced:
                        offset = 0
                    source.seek(offset)
                    while source.tell() < stat.st_size:
                        raw = source.readline(MAX_LINE + 1)
                        if not raw.endswith(b"\n"):
                            if len(raw) <= MAX_LINE:
                                break  # incomplete append; retry from this byte
                            while raw and not raw.endswith(b"\n"):
                                raw = source.readline(MAX_LINE + 1)
                            offset = source.tell()
                            continue
                        offset = source.tell()
                        if b'"isApiErrorMessage"' not in raw or b'"assistant"' not in raw:
                            continue
                        try:
                            row = json.loads(raw)
                        except (UnicodeError, ValueError):
                            continue
                        if (not isinstance(row, dict) or row.get("type") != "assistant"
                                or str(row.get("sessionId") or "").lower() != uuid):
                            continue
                        message = row.get("message") or {}
                        if (not isinstance(message, dict)
                                or not (row.get("isApiErrorMessage") is True
                                        or message.get("isApiErrorMessage") is True)):
                            continue
                        # The existing bounded transcript reader owns the
                        # synthetic/native/textual wall grammar and exclusions.
                        receipt = self.recognize(str(path), expected_session=uuid)
                        if receipt.get("wallTimestamp") != row.get("timestamp"):
                            continue
                        at = receipt.get("wallAt")
                        if not isinstance(at, (int, float)):
                            continue
                        with self._lock:
                            key = (uuid, hashlib.sha256(raw).digest())
                            if self._remember(key):
                                self._seen_count += 1
                                old = self._pending.get(pane)
                                if old is None or at < old[1]:
                                    self._pending[pane] = (uuid, float(at))
                                self._wake.set()
                    with self._lock:
                        if path in self._targets:
                            prefix = hashlib.blake2b(
                                head[:min(offset, 512)], digest_size=8).digest()
                            self._offsets[path] = (stat.st_ino, offset, stat.st_mtime_ns, stat.st_ctime_ns, prefix)
            except FileNotFoundError:
                with self._lock:
                    self._offsets[path] = (0, 0, 0, 0, b"")
            except Exception as error:
                with self._lock:
                    self._error(type(error).__name__, error)

    def _inotify(self, directories: set[Path]) -> int | None:
        if not sys.platform.startswith("linux") or not directories:
            return None
        libc = ctypes.CDLL(None, use_errno=True)
        fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        if fd < 0:
            raise OSError(ctypes.get_errno(), "inotify_init1")
        try:
            for directory in directories:
                wd = libc.inotify_add_watch(fd, os.fsencode(directory), INOTIFY_MASK)
                if wd < 0:
                    raise OSError(ctypes.get_errno(), "inotify_add_watch")
            return fd
        except BaseException:
            os.close(fd)
            raise

    def _run(self) -> None:
        fd = None
        watched: set[Path] = set()
        next_scan_at = 0.0
        while not self._stop.is_set():
            try:
                with self._lock:
                    directories = {path.parent for path in self._targets}
                if directories != watched:
                    if fd is not None:
                        os.close(fd)
                    fd = None
                    watched = directories
                    try:
                        fd = self._inotify(directories)
                    except OSError as error:
                        with self._lock:
                            self._error("inotify", error)
                if fd is not None:
                    readable, _, _ = select.select(
                        [fd], [], [], max(0.0, next_scan_at - time.monotonic()))
                    if readable:
                        os.read(fd, 65536)
                remaining = next_scan_at - time.monotonic()
                if remaining > 0 and self._stop.wait(remaining):
                    break
                self.scan_once()
                next_scan_at = time.monotonic() + self.interval
            except Exception as error:
                with self._lock:
                    self._error("watch-loop:" + type(error).__name__, error)
                if fd is not None:
                    os.close(fd)
                    fd = None
                watched = set()
                self._stop.wait(self.interval)
        if fd is not None:
            os.close(fd)


def run_pending_pass(watcher: ClaudeWallEvents, config: dict, state: dict,
                     log: Any, tick: Callable[..., dict], reload_state: Callable,
                     *, dry_run: bool, clock: Any, inventory_source: Callable,
                     persist_metrics: Callable[[], None] | None = None) -> bool:
    pending, seen, errors = watcher.drain()
    if not pending:
        if seen or errors:
            counters = state.setdefault("operationalCounters", {})
            counters["claude_wall_events_seen"] = int(counters.get("claude_wall_events_seen", 0)) + seen
            counters["claude_wall_event_errors"] = int(counters.get("claude_wall_event_errors", 0)) + errors
            if persist_metrics is not None:
                persist_metrics()
        return False
    panes = sorted(pending)
    scoped = copy.deepcopy(config)
    scoped["_resumeSubject"] = SCOPE_PREFIX + ",".join(panes)
    before = {key: row.get("launchDispatchedAt") for key, row in
              (state.get("claudeReplacementReservations") or {}).items()
              if isinstance(row, dict)}
    reload_state(state)
    counters = state.setdefault("operationalCounters", {})
    counters["claude_wall_events_seen"] = int(counters.get("claude_wall_events_seen", 0)) + seen
    counters["claude_wall_event_errors"] = int(counters.get("claude_wall_event_errors", 0)) + errors
    result = tick(scoped, state, dry_run, log, clock=clock,
                  inventory_source=inventory_source,
                  notifications_enabled=bool(config.get("notify", True)) and not dry_run,
                  bootstrap_probes=False)
    counters = state.setdefault("operationalCounters", {})
    counters["claude_wall_event_passes"] = int(counters.get("claude_wall_event_passes", 0)) + 1
    samples = state.setdefault("claudeWallEventDispatchSeconds", [])
    for key, row in (state.get("claudeReplacementReservations") or {}).items():
        if not isinstance(row, dict) or row.get("launchDispatchedAt") == before.get(key):
            continue
        event = pending.get(str(row.get("pane") or ""))
        dispatched = row.get("launchDispatchedAt")
        if (event and str(row.get("sessionId") or "").lower() == event[0]
                and isinstance(dispatched, (int, float)) and dispatched >= event[1]):
            samples.append(round(float(dispatched) - event[1], 3))
    del samples[:-MAX_LATENCIES]
    state["claudeWallEventDispatchMedianSeconds"] = (
        statistics.median(samples) if samples else None)
    log.write("Claude wall event pass panes=%d seen=%d moved=%d errors=%d" % (
        len(panes), seen, len(result.get("resumeMoved") or []), errors), "INFO")
    if persist_metrics is not None:
        persist_metrics()
    return True
