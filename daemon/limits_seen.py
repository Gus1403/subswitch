"""Incremental, bounded count of Claude API limit errors visible in transcripts."""

import json
import os
import re
import statistics
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Sequence


LIMIT_TEXT = re.compile(
    r"(?:weekly|usage|session|monthly\s+spend|5[ -]?hour|five[ -]?hour)\s+limit|hit\s+your\s+limit"
    r"|(?:model|fable|opus).{0,60}limit|limit.{0,60}(?:model|fable|opus)",
    re.IGNORECASE,
)
MAX_FILES = 16
MAX_BYTES = 4 << 20
MAX_LINE = 1 << 18
DISCOVERY_SECONDS = 300


def _epoch(value: Any) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _day(at: float) -> str:
    return datetime.fromtimestamp(at, timezone.utc).date().isoformat()


def _text(message: Dict[str, Any]) -> str:
    content = message.get("content")
    blocks = content if isinstance(content, list) else [content]
    return "\n".join(str(block.get("text") or "") for block in blocks
                     if isinstance(block, dict) and block.get("type") == "text")


def _real_progress(event: Dict[str, Any], message: Dict[str, Any]) -> bool:
    if (event.get("isSidechain") is True or message.get("isSidechain") is True
            or event.get("isApiErrorMessage") is True
            or message.get("isApiErrorMessage") is True
            or message.get("role") != "assistant"
            or not str(message.get("model") or "").startswith("claude-")
            or not re.fullmatch(r"msg_[A-Za-z0-9_-]+", str(message.get("id") or ""))):
        return False
    content = message.get("content")
    blocks = content if isinstance(content, list) else [content]
    return any(isinstance(block, dict) and (
        (block.get("type") == "text" and bool(str(block.get("text") or "").strip()))
        or (block.get("type") == "tool_use" and block.get("id") and block.get("name")))
        for block in blocks)


def update_session_stuck_truth(state: Dict[str, Any], sessions: Sequence[Dict[str, Any]]) -> None:
    """Persist each live UUID's last rejected turn, independent of its screen.

    The ledger below starts new files at EOF to avoid counting old limits as
    today's events. Recovery reads backward in bounded windows until it finds
    the last relevant assistant event, then only reads appends on later ticks.
    """
    facts = state.setdefault("claudeStuckSessions", {})
    for session in sessions:
        uuid = str(session.get("sessionId") or "")
        path = Path(str(session.get("jsonlPath") or ""))
        if not uuid or path.name != uuid + ".jsonl":
            continue
        prior = facts.get(uuid)
        prior = prior if isinstance(prior, dict) else {}
        try:
            with path.open("rb") as handle:
                stat = os.fstat(handle.fileno())
                same_file = (prior.get("path") == str(path)
                             and prior.get("inode") == stat.st_ino
                             and 0 <= int(prior.get("offset") or 0) <= stat.st_size)
                stuck_at = prior.get("stuckAt")
                last_event = prior.get("lastEvent") if same_file else None
                def scan_from(position: int) -> tuple[list[tuple[str, float]], int]:
                    handle.seek(position)
                    if position:
                        discarded = handle.readline(MAX_LINE)
                        while discarded and not discarded.endswith(b"\n"):
                            discarded = handle.readline(MAX_LINE)
                    events: list[tuple[str, float]] = []
                    while handle.tell() < stat.st_size:
                        start = handle.tell()
                        raw = handle.readline(MAX_LINE)
                        if not raw.endswith(b"\n"):
                            if len(raw) == MAX_LINE:
                                while raw and not raw.endswith(b"\n"):
                                    raw = handle.readline(MAX_LINE)
                                continue
                            handle.seek(start)
                            break
                        try:
                            event = json.loads(raw)
                        except (ValueError, UnicodeError):
                            continue
                        if (not isinstance(event, dict) or event.get("type") != "assistant"
                                or str(event.get("sessionId") or uuid) != uuid):
                            continue
                        message = event.get("message")
                        if not isinstance(message, dict):
                            continue
                        at = _epoch(event.get("timestamp"))
                        if at is None:
                            continue
                        if ((event.get("isApiErrorMessage") is True or
                             message.get("isApiErrorMessage") is True)
                                and message.get("model") == "<synthetic>"
                                and event.get("isSidechain") is not True
                                and message.get("isSidechain") is not True
                                and LIMIT_TEXT.search(_text(message))):
                            events.append(("limit", at))
                        elif _real_progress(event, message):
                            events.append(("progress", at))
                    return events, handle.tell()

                if same_file:
                    # The exact offset is a line boundary; do not discard it.
                    events, offset = scan_from(0 if not prior.get("offset") else
                                               int(prior["offset"]) - 1)
                else:
                    window = 4 << 20
                    while True:
                        start = max(0, stat.st_size - window)
                        events, offset = scan_from(start)
                        if events or start == 0:
                            break
                        window *= 2
                for kind, at in events:
                    last_event = kind
                    if kind == "limit":
                        stuck_at = at
                    elif kind == "progress" and stuck_at is not None:
                        stuck_at = None
                facts[uuid] = {"path": str(path), "inode": stat.st_ino,
                               "offset": offset, "stuckAt": stuck_at,
                               "lastEvent": last_event}
        except OSError:
            # A temporarily missing transcript is pending, not a clearance.
            stuck_at = prior.get("stuckAt")
            last_event = prior.get("lastEvent")
        if stuck_at is not None:
            session["transcriptStuckAt"] = stuck_at
            session["transcriptRejection"] = {"at": stuck_at}
        else:
            session.pop("transcriptStuckAt", None)
            if last_event == "progress":
                session.pop("transcriptRejection", None)


def _drills(path: Path) -> tuple[set[str], set[str]]:
    uuids, cwds = set(), set()
    try:
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                try:
                    row = json.loads(line)
                except (ValueError, TypeError):
                    continue
                if not isinstance(row, dict):
                    continue
                for key in ("uuid", "sessionId", "session_id"):
                    if isinstance(row.get(key), str):
                        uuids.add(row[key])
                if isinstance(row.get("cwd"), str):
                    cwds.add(row["cwd"])
    except OSError:
        pass
    return uuids, cwds


def _is_drill(event: Dict[str, Any], path: Path, names: Dict[str, str],
              drill_uuids: set[str], drill_cwds: set[str]) -> bool:
    uuid = str(event.get("sessionId") or path.stem)
    cwd = str(event.get("cwd") or "")
    name = str(event.get("sessionName") or event.get("session") or names.get(uuid) or "")
    return bool(name.startswith("drill-") or uuid in drill_uuids
                or cwd in drill_cwds or any(part.startswith("drill-")
                                           for part in Path(cwd).parts)
                or any(part.startswith("drill-") for part in path.parts))


def _observe(event: Any, path: Path, tracker: Dict[str, Any],
             names: Dict[str, str], drill_uuids: set[str], drill_cwds: set[str]) -> None:
    if not isinstance(event, dict) or event.get("type") != "assistant":
        return
    message = event.get("message")
    if not isinstance(message, dict) or message.get("role") != "assistant":
        return
    at = _epoch(event.get("timestamp"))
    if at is None or _is_drill(event, path, names, drill_uuids, drill_cwds):
        return
    if at < float(tracker.get("windowStart") or 0):
        return
    uuid = str(event.get("sessionId") or path.stem)
    days = tracker.setdefault("days", {})
    pending = tracker.setdefault("pending", {})
    if ((event.get("isApiErrorMessage") is True or
         message.get("isApiErrorMessage") is True)
            and str(message.get("model") or "") == "<synthetic>"
            and event.get("isSidechain") is not True
            and message.get("isSidechain") is not True
            and LIMIT_TEXT.search(_text(message))):
        day = _day(at)
        items = days.setdefault(day, [])
        items.append({"at": at, "recoverySeconds": None})
        pending.setdefault(uuid, []).append([day, len(items) - 1])
    elif _real_progress(event, message):
        for day, index in pending.pop(uuid, []):
            try:
                item = days[day][index]
            except (KeyError, IndexError, TypeError):
                continue
            if at >= item["at"]:
                item["recoverySeconds"] = round(at - item["at"])


def _discover(root: Path, tracker: Dict[str, Any], now: float) -> None:
    previous = tracker.get("discoveredAt")
    if previous is not None and now - float(previous) < DISCOVERY_SECONDS:
        return
    yesterday = datetime.fromtimestamp(now - 86400, timezone.utc)
    floor = datetime(yesterday.year, yesterday.month, yesterday.day,
                     tzinfo=timezone.utc).timestamp()
    cold = tracker.get("discoveredAt") is None and not tracker.get("queue") \
        and not tracker.get("offsets")
    tracker.setdefault("windowStart", now if cold else floor)
    queued = set(tracker.get("queue") or [])
    offsets = tracker.setdefault("offsets", {})
    changed = []
    try:
        for path in root.rglob("*.jsonl"):
            try:
                stat = path.stat()
            except OSError:
                continue
            if cold:
                offsets[str(path)] = {"inode": stat.st_ino, "offset": stat.st_size,
                                      "skipping": False, "mtime": stat.st_mtime}
                continue
            if stat.st_mtime >= floor and str(path) not in queued:
                if str(path) in offsets:
                    continue
                changed.append((stat.st_mtime, str(path)))
    except OSError:
        return
    changed.sort(reverse=True)
    tracker.setdefault("queue", []).extend(path for _, path in changed)
    tracker["discoveredAt"] = now


def _queue_changed(tracker: Dict[str, Any]) -> None:
    """Notice appends to known files without rewalking the project tree."""
    queue = tracker.setdefault("queue", [])
    queued = set(queue)
    for key, prior in tracker.setdefault("offsets", {}).items():
        if key in queued:
            continue
        try:
            stat = Path(key).stat()
        except OSError:
            continue
        if (stat.st_ino != prior.get("inode")
                or stat.st_size != prior.get("offset")):
            queue.append(key)
            queued.add(key)


def _scan(tracker: Dict[str, Any], names: Dict[str, str],
          drill_uuids: set[str], drill_cwds: set[str]) -> None:
    queue = tracker.setdefault("queue", [])
    offsets = tracker.setdefault("offsets", {})
    remaining = MAX_BYTES
    for _ in range(min(MAX_FILES, len(queue))):
        if remaining <= 0:
            break
        path = Path(queue.pop(0))
        key = str(path)
        try:
            stat = path.stat()
            prior = offsets.get(key) or {}
            position = (int(prior.get("offset") or 0)
                        if prior.get("inode") == stat.st_ino and
                        int(prior.get("offset") or 0) <= stat.st_size else 0)
            skipping = bool(prior.get("skipping")) if position else False
            with path.open("rb") as handle:
                handle.seek(position)
                while remaining > 0 and handle.tell() < stat.st_size:
                    line_start = handle.tell()
                    line = handle.readline(min(MAX_LINE, remaining))
                    if not line:
                        break
                    remaining -= len(line)
                    complete = line.endswith(b"\n")
                    if skipping:
                        skipping = not complete
                    elif not complete:
                        if len(line) < MAX_LINE:
                            handle.seek(line_start)
                            break  # The row is incomplete or this tick's budget ended.
                        skipping = True  # Oversize JSONL row; never retain its body.
                    else:
                        try:
                            _observe(json.loads(line), path, tracker, names,
                                     drill_uuids, drill_cwds)
                        except (ValueError, UnicodeError):
                            pass
                position = handle.tell()
            offsets[key] = {"inode": stat.st_ino, "offset": position,
                            "skipping": skipping, "mtime": stat.st_mtime}
            if (position < stat.st_size and
                    (remaining == 0 or position > int(prior.get("offset") or 0)
                     or stat.st_mtime != prior.get("mtime"))):
                queue.append(key)
        except OSError:
            continue
    # Retain the cold-start baselines for the real shared corpus.
    if len(offsets) > 25000:
        floor = max((value.get("mtime", 0) for value in offsets.values()), default=0) - 172800
        for key in list(offsets):
            if offsets[key].get("mtime", 0) < floor and key not in queue:
                offsets.pop(key, None)


def _median(items: list[dict]) -> int | float | None:
    values = [item["recoverySeconds"] for item in items
              if item.get("recoverySeconds") is not None]
    return statistics.median(values) if values else None


def update_limits_seen(state: Dict[str, Any], now: float, projects: Path,
                       output: Path, drills: Path,
                       sessions: Sequence[Dict[str, Any]] = (),
                       registry: Path | None = None) -> None:
    """Advance at most 16 changed files and 4 MiB, then update daily counters."""
    tracker = state.setdefault("limitsSeen", {})
    names = {str(record.get("sessionId")): str(record.get("session") or "")
             for record in (state.get("claudePanes") or {}).values()
             if isinstance(record, dict) and record.get("sessionId")}
    names.update({str(entry.get("sessionId")): str(entry.get("session") or "")
                  for entry in sessions if isinstance(entry, dict)
                  and entry.get("sessionId") and entry.get("session")})
    registry = registry or Path.home() / ".config" / "forge" / "registry.tsv"
    try:
        with registry.open(encoding="utf-8") as handle:
            for line in handle:
                fields = line.rstrip("\n").split("\t")
                if len(fields) >= 4 and fields[0] and fields[3]:
                    names.setdefault(fields[3].strip(), fields[0])
    except OSError:
        pass
    drill_uuids, drill_cwds = _drills(drills)
    _discover(projects, tracker, now)
    _queue_changed(tracker)
    _scan(tracker, names, drill_uuids, drill_cwds)
    today = _day(now)
    if _day(now - 86400) >= _day(float(tracker.get("windowStart") or 0)):
        tracker.setdefault("days", {}).setdefault(_day(now - 86400), [])
    today_items = tracker.setdefault("days", {}).get(today, [])
    counters = state.setdefault("operationalCounters", {})
    counters["limitsSeenToday"] = len(today_items)
    counters["limitsSeenMedianRecoverySeconds"] = _median(today_items)
    if tracker.get("queue"):
        return
    written = set(tracker.get("writtenDays") or [])
    if output.exists():
        try:
            with output.open(encoding="utf-8") as handle:
                for line in handle:
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(row, dict) and isinstance(row.get("day"), str):
                        written.add(row["day"])
        except OSError:
            return
    for day, items in sorted(tracker["days"].items()):
        if day >= today or day in written:
            continue
        record = {"day": day, "count": len(items),
                  "recoverySeconds": [item.get("recoverySeconds") for item in items],
                  "medianRecoverySeconds": _median(items)}
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, separators=(",", ":")) + "\n")
        written.add(day)
    tracker["writtenDays"] = sorted(written)
    next_floor = datetime.fromtimestamp(now - 86400, timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0).timestamp()
    tracker["windowStart"] = max(float(tracker.get("windowStart") or 0), next_floor)
