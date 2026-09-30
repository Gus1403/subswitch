"""Best-effort append-only wall and rebalance evidence."""

import json
import os
from pathlib import Path


def append(path, record):
    """Append one private JSON line without delaying the caller on failures."""
    try:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.fchmod(fd, 0o600)
            payload = (json.dumps(record, separators=(",", ":"), ensure_ascii=False)
                       + "\n").encode("utf-8")
            # A torn earlier write must not swallow this record: start a new line.
            size = os.fstat(fd).st_size
            if size and os.pread(fd, 1, size - 1) != b"\n":
                payload = b"\n" + payload
            written = 0
            while written < len(payload):
                count = os.write(fd, payload[written:])
                if count <= 0:
                    return False
                written += count
        finally:
            os.close(fd)
        return True
    except (OSError, TypeError, ValueError):
        return False


def read(path):
    try:
        with Path(path).open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                try:
                    event = json.loads(line)
                except (ValueError, UnicodeError):
                    continue
                if isinstance(event, dict):
                    yield event
    except OSError:
        return


def metrics(events, since):
    """Count episodes first seen inside the requested period."""
    episodes = {}
    refusals = {}
    for event in events:
        key = event.get("episode")
        if not isinstance(key, str):
            continue
        if event.get("event") == "wall-seen":
            if isinstance(event.get("at"), (float, int)) and event["at"] >= since:
                episodes.setdefault(key, {"seen": event["at"]})
            continue
        episode = episodes.get(key)
        if episode is None:
            continue
        kind = event.get("event")
        if kind == "move-dispatched":
            episode.setdefault("move", event.get("at"))
        elif kind == "progress":
            episode.setdefault("progress", event.get("at"))
        elif kind == "resolved-other" and event.get("actor") == "manual":
            episode["manual"] = True
        elif kind == "alert":
            episode["alert"] = True
        elif kind == "refused":
            code = event.get("reason")
            if isinstance(code, str) and code:
                refusals[code] = refusals.get(code, 0) + 1
    moves = [v["move"] - v["seen"] for v in episodes.values()
             if isinstance(v.get("move"), (int, float)) and v["move"] >= v["seen"]]
    progress = [v["progress"] - v["move"] for v in episodes.values()
                if isinstance(v.get("progress"), (int, float))
                and isinstance(v.get("move"), (int, float))
                and v["progress"] >= v["move"]]
    def p95(values):
        ordered = sorted(values)
        return ordered[max(0, (95 * len(ordered) + 99) // 100 - 1)] if ordered else None
    return dict(walls=len(episodes), moved=len(moves), moved_lt120=sum(x < 120 for x in moves),
                wall_move_p95=p95(moves), wall_move_max=max(moves, default=None),
                move_progress_p95=p95(progress), move_progress_max=max(progress, default=None),
                manual_moves=sum(bool(v.get("manual")) for v in episodes.values()),
                alerts=sum(bool(v.get("alert")) for v in episodes.values()),
                refusals=sorted(refusals.items(), key=lambda row: (-row[1], row[0])))
