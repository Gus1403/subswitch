"""Read-only Claude process and bounded transcript observations.

Daemon wrappers supply current readers so existing patch points remain effective.
"""

import json
import math
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from claude_observe import ClaudeWallMatch, DEFAULT_CLAUDE_WALL_SIGNATURES


def observe_claude_process_argv(
    pid: str, inventory: Optional[Dict[str, Dict[str, Any]]] = None,
    *, legacy: Any,
) -> Optional[Tuple[List[str], str]]:
    _inventory_row = legacy._inventory_row
    _claude_identity = legacy._claude_identity
    _config_dir_from_open_credentials = legacy._config_dir_from_open_credentials
    _claude_open_paths = legacy._claude_open_paths
    _linux_claude_process_argv = legacy._linux_claude_process_argv
    _macos_claude_process_argv = legacy._macos_claude_process_argv
    if inventory is not None:
        row = _inventory_row(inventory, pid)
        argv = row.get("argv") or []
        if isinstance(argv, str):
            argv = [argv]
        if not isinstance(argv, (list, tuple)):
            return None
        argv = [str(part) for part in argv]
        if not _claude_identity(argv):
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

def observe_claude_open_paths(
    pid: str, inventory: Optional[Dict[str, Dict[str, Any]]] = None,
    *, legacy: Any,
) -> List[str]:
    _inventory_row = legacy._inventory_row
    _linux_claude_open_paths = legacy._linux_claude_open_paths
    _macos_claude_open_paths = legacy._macos_claude_open_paths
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

def observe_claude_session_record_uuid(
    pid: str, row: Dict[str, Any], home: str, hit: Optional[Dict[str, Any]] = None,
    *, legacy: Any,
) -> Tuple[str, Optional[str]]:
    """Validate Claude's per-process session receipt without guessing ownership."""
    _inventory_process_start_time = legacy._inventory_process_start_time
    CLAUDE_UUID_RE = legacy.CLAUDE_UUID_RE

    record = row.get("sessionRecord") or row.get("session_record")
    if record is None:
        return "", None
    if not isinstance(record, dict):
        return "invalid-session-record", None
    session_id = str(record.get("sessionId") or "").lower()
    started = _inventory_process_start_time(pid, {pid: row})
    record_home = str(row.get("sessionRecordHome") or row.get("session_record_home") or "")
    try:
        home_matches = bool(record_home) and (
            Path(record_home).expanduser().resolve()
            == Path(home).expanduser().resolve()
        )
    except (OSError, RuntimeError, ValueError):
        home_matches = False
    try:
        starts_match = (
            started is not None
            and float(record.get("procStart")) == float(started)
        )
    except (TypeError, ValueError):
        starts_match = False
    pid_domain = str(record.get("pidDomain") or "")
    valid = bool(
        str(record.get("pid") or "") == str(pid)
        and CLAUDE_UUID_RE.fullmatch(session_id)
        and starts_match
        and home_matches
        and record.get("kind") == "interactive"
        and re.fullmatch(r"linux:[^:]+:pid:\[\d+\]", pid_domain)
        and pid_domain == str(row.get("pidDomain") or "")
    )
    if valid and hit is not None:
        session = str(hit.get("session") or "")
        window = str(hit.get("windowId") or "")
        pane = str(hit.get("pane") or "")
        if session and window and pane:
            recorded_session, separator, recorded_location = str(
                record.get("tmux") or ""
            ).rpartition(":")
            # Session names can change while immutable window/pane IDs and
            # the process generation still identify the same owner.
            valid = bool(recorded_session and separator) and (
                recorded_location == "%s.%s" % (window, pane)
            )
    return ("session-record", session_id) if valid else ("invalid-session-record", None)

def read_claude_jsonl_tail_evidence(
    path: str, signatures: Sequence[str] = DEFAULT_CLAUDE_WALL_SIGNATURES,
    *, expected_session: str = "", minimum_event_at: Optional[float] = None,
    minimum_progress_offset: Optional[int] = None,
    legacy: Any,
) -> Dict[str, Any]:
    """Read a bounded Claude transcript tail for report-only wall evidence.

    A held JSONL is an exact session receipt, but never terminal authority.
    This parser therefore returns only compact lifecycle facts: a last wall is
    reportable until a later real assistant/tool event. User metadata,
    including `/model`, is never recovery evidence.
    """
    CLAUDE_SESSION_EVIDENCE_TAIL_BYTES = legacy.CLAUDE_SESSION_EVIDENCE_TAIL_BYTES
    CLAUDE_UUID_RE = legacy.CLAUDE_UUID_RE
    iso_epoch = legacy.iso_epoch
    _claude_nearest_wall_pair = legacy._claude_nearest_wall_pair
    _claude_self_contained_wall_at = legacy._claude_self_contained_wall_at
    number = legacy.number
    _claude_visible_wall_match = legacy._claude_visible_wall_match

    try:
        with Path(path).open("rb") as stream:
            stream.seek(0, os.SEEK_END)
            size = stream.tell()
            start = max(0, size - CLAUDE_SESSION_EVIDENCE_TAIL_BYTES)
            stream.seek(start)
            if start:
                start += len(stream.readline())  # discard the partial JSONL record
            data = stream.read()
            rows = data.splitlines(keepends=True)
    except OSError:
        return {}

    expected_session = str(expected_session or "").lower()
    if not CLAUDE_UUID_RE.fullmatch(expected_session):
        return {}

    def content_text(content: Any) -> List[str]:
        """Only text blocks are wall grammar; never arbitrary event metadata."""
        blocks = content if isinstance(content, list) else [content]
        return [str(block.get("text") or "") for block in blocks
                if isinstance(block, dict) and block.get("type") == "text"
                and isinstance(block.get("text"), str)]

    def real_assistant_progress(event: Dict[str, Any], message: Dict[str, Any]) -> bool:
        """Accept a completed real answer/tool use, never thought or API noise."""
        if (
            event.get("isSidechain") is True
            or message.get("isSidechain") is True
            or event.get("isApiErrorMessage") is True
            or message.get("isApiErrorMessage") is True
            or str(message.get("role") or "") != "assistant"
            or not str(message.get("model") or "").startswith("claude-")
            or not re.fullmatch(r"msg_[A-Za-z0-9_-]+", str(message.get("id") or ""))
        ):
            return False
        content = message.get("content")
        blocks = content if isinstance(content, list) else [content]
        for block in blocks:
            if not isinstance(block, dict):
                continue
            kind = str(block.get("type") or "")
            if kind == "text" and str(block.get("text") or "").strip():
                return True
            if kind == "tool_use" and str(block.get("id") or "") and str(block.get("name") or ""):
                return True
        return False

    def real_assistant_record(event: Dict[str, Any], message: Dict[str, Any]) -> bool:
        """Identify a provider model turn, including a partial thinking turn."""
        return bool(
            event.get("isSidechain") is not True
            and message.get("isSidechain") is not True
            and event.get("isApiErrorMessage") is not True
            and message.get("isApiErrorMessage") is not True
            and message.get("role") == "assistant"
            and str(message.get("model") or "").startswith("claude-")
            and re.fullmatch(r"msg_[A-Za-z0-9_-]+", str(message.get("id") or ""))
        )

    wall: Optional[ClaudeWallMatch] = None
    wall_at: Optional[float] = None
    wall_timestamp = ""
    wall_model = ""
    wall_resets_at: Optional[float] = None
    structured_quota = False
    progress_at: Optional[float] = None
    progress_timestamp: Optional[str] = None
    latest_user_at: Optional[float] = None
    post_wall_user_record = False
    post_wall_real_assistant_record = False
    real_assistant_at: Optional[float] = None
    real_answer_at: Optional[float] = None
    real_answer_model = ""
    real_fable_answer_at: Optional[float] = None
    native_wall_text = ""
    compact_at = None
    if len(rows) > 512:
        row_offset = start + sum(len(row) for row in rows[:-512])
        rows = rows[-512:]
    else:
        row_offset = start
    for raw_bytes in rows:
        event_offset = row_offset
        row_offset += len(raw_bytes)
        if not raw_bytes.endswith(b"\n"):
            continue
        try:
            event = json.loads(raw_bytes)
        except (UnicodeError, ValueError):
            continue
        if not isinstance(event, dict):
            continue
        later_receipt = (
            minimum_progress_offset is None
            or event_offset >= minimum_progress_offset
        )
        if (event.get("type") == "system" and event.get("subtype") == "compact_boundary"
                and event.get("sessionId") == expected_session
                and event.get("isSidechain") is not True
                and isinstance(event.get("compactMetadata"), dict)):
            boundary_at = iso_epoch(event.get("timestamp"))
            if (later_receipt and boundary_at is not None
                    and (minimum_event_at is None or boundary_at >= minimum_event_at)):
                compact_at = max(compact_at or boundary_at, boundary_at)
        message = event.get("message")
        if not isinstance(message, dict):
            continue
        session_id = str(event.get("sessionId") or "").lower()
        if not session_id or (expected_session and session_id != expected_session):
            continue
        timestamp = event.get("timestamp")
        event_at = iso_epoch(timestamp)
        if event_at is None or not isinstance(timestamp, str):
            continue
        if minimum_event_at is not None and event_at < minimum_event_at:
            continue
        if event.get("type") == "user":
            content = message.get("content")
            user_text = (
                content if isinstance(content, str) else
                "".join(content_text(content)) if isinstance(content, list) else ""
            )
            local_command = user_text.lstrip().startswith("/")
            tool_result = bool(isinstance(content, list) and content and all(
                isinstance(block, dict) and block.get("type") == "tool_result"
                and block.get("tool_use_id") for block in content))
            if (not tool_result and not local_command and event.get("isMeta") is not True
                    and event.get("isSidechain") is not True
                    and message.get("role") == "user"):
                latest_user_at = max(latest_user_at or event_at, event_at)
                if wall_at is not None:
                    post_wall_user_record = True
            continue
        if event.get("type") != "assistant":
            continue
        text = "\n".join(content_text(message.get("content")))
        match = _claude_nearest_wall_pair(text.splitlines(), signatures)
        if match is None:
            for index, line in enumerate(text.splitlines()):
                match = _claude_self_contained_wall_at(
                    text.splitlines(), index, signatures,
                )
                if match is not None:
                    break
        # Claude emits the quota surface as an assistant-shaped synthetic API
        # error. A real assistant's prose/code/tool input may quote the same
        # words, but must never manufacture a newer wall from history.
        synthetic_wall = bool(
            (event.get("isApiErrorMessage") is True
             or message.get("isApiErrorMessage") is True)
            and str(message.get("model") or "") == "<synthetic>"
            and event.get("isSidechain") is not True
            and message.get("isSidechain") is not True
        )
        quota = event.get("quotaLimits")
        quota = quota if isinstance(quota, dict) else {}
        quota_kind = {"seven_day": "weekly", "five_hour": "session"}.get(
            str(quota.get("rateLimitType") or "")
        )
        quota_reset = number(quota.get("resetsAt"))
        native_quota = bool(
            synthetic_wall and message.get("role") == "assistant"
            and event.get("apiErrorStatus") == 429
            and event.get("error") == "rate_limit"
            and quota.get("status") == "rejected" and quota_kind
            and not isinstance(quota.get("resetsAt"), bool)
            and quota_reset is not None and math.isfinite(quota_reset)
            and quota_reset > event_at
        )
        textual_wall = _claude_visible_wall_match(text, signatures) if native_quota else None
        if native_quota:
            match = ClaudeWallMatch(
                "Native quota rejected: %s" % quota["rateLimitType"],
                "", quota_kind, 0,
            )
        if not synthetic_wall and _claude_visible_wall_match(text, signatures) is not None:
            # Real assistant prose may quote a quota banner while doing the
            # pending work. It cannot manufacture a new rejection, but its
            # normal completed-answer shape remains progress.
            match = None
        if match is not None:
            if synthetic_wall and (wall_at is None or event_at >= wall_at):
                wall = match
                wall_at = event_at
                wall_timestamp = timestamp
                wall_model = str(message.get("model") or "")
                wall_resets_at = quota_reset if native_quota else None
                structured_quota = native_quota
                native_wall_text = (textual_wall[0]
                                    if native_quota and textual_wall is not None else "")
                if progress_at is None or progress_at <= wall_at:
                    progress_at = None
                    progress_timestamp = None
                post_wall_user_record = False
                post_wall_real_assistant_record = False
            # A quoted quota banner is neither a wall nor substantive work.
            continue
        if real_assistant_record(event, message):
            real_assistant_at = max(real_assistant_at or event_at, event_at)
        if wall_at is not None and real_assistant_record(event, message):
            post_wall_real_assistant_record = True
        completed_answer = real_assistant_progress(event, message)
        if (later_receipt and (wall_at is None or event_at > wall_at)
                and (progress_at is None or event_at > progress_at)
                and completed_answer):
            progress_at = event_at
            progress_timestamp = timestamp
        if completed_answer and (
            real_answer_at is None or event_at >= real_answer_at
        ):
            real_answer_at = event_at
            real_answer_model = str(message.get("model") or "")
        if (completed_answer
                and "fable" in str(message.get("model") or "").lower()
                and (real_fable_answer_at is None or event_at >= real_fable_answer_at)):
            real_fable_answer_at = event_at
    historical_native_wall = None
    if (structured_quota and native_wall_text and wall_at is not None
            and progress_at is not None and progress_at > wall_at):
        # Retain the matched product banner only for historical telemetry.
        # Action capacity below keeps its existing later-user-turn contract.
        historical_native_wall = (native_wall_text, wall_at, wall_timestamp,
                                  progress_at, progress_timestamp)
    if structured_quota and post_wall_user_record:
        wall = None
        wall_at, wall_timestamp, wall_model = None, "", ""
        wall_resets_at, structured_quota = None, False
    if wall is None and progress_at is None and latest_user_at is None and compact_at is None:
        return {}
    evidence = {
        "compactAt": compact_at,
        "wallStatus": wall.banner if wall else None,
        "wallKind": wall.kind if wall else None,
        "wallTimestamp": wall_timestamp,
        "wallAt": wall_at,
        "wallModel": wall_model,
        "wallResetsAt": wall_resets_at,
        "structuredQuota": structured_quota,
        "progress": progress_at is not None,
        "progressTimestamp": progress_timestamp,
        "progressAt": progress_at,
        "realAssistantAt": real_assistant_at,
        "realAnswerAt": real_answer_at,
        "realAnswerModel": real_answer_model,
        "realFableAnswerAt": real_fable_answer_at,
        "latestUserAt": latest_user_at,
        "postWallUserRecord": post_wall_user_record,
        "postWallRealAssistantRecord": post_wall_real_assistant_record,
    }
    if historical_native_wall is not None:
        (historical_status, historical_at, historical_timestamp,
         historical_progress_at, historical_progress_timestamp) = historical_native_wall
        evidence.update({
            "historicalWallStatus": historical_status,
            "historicalWallAt": historical_at,
            "historicalWallTimestamp": historical_timestamp,
            "historicalProgressAt": historical_progress_at,
            "historicalProgressTimestamp": historical_progress_timestamp,
            "historicalStructuredQuota": True,
        })
    return evidence

def read_claude_transcript_evidence(
    hit: Dict[str, Any], signatures: Sequence[str] = DEFAULT_CLAUDE_WALL_SIGNATURES,
    *, legacy: Any,
) -> Dict[str, Any]:
    """Read one bounded exact-session receipt; callers share it within a scan."""
    _claude_jsonl_tail_evidence = legacy._claude_jsonl_tail_evidence
    number = legacy.number
    utc_stamp = legacy.utc_stamp
    path = str(hit.get("jsonlPath") or "")
    session = str(hit.get("sessionId") or "")
    evidence = _claude_jsonl_tail_evidence(
        path, signatures, expected_session=session,
        minimum_progress_offset=(
            int(offset) if (offset := number(hit.get("transcriptProgressOffset"))) is not None
            and offset >= 0 else None
        ),
    ) if path else {}
    baseline = number(hit.get("operationBaselineAt"))
    if hit.get("recoveryOperation") == "compact":
        compact_at = number(evidence.get("compactAt"))
        wall_at = number(evidence.get("wallAt"))
        evidence["progress"] = bool(
            baseline is not None and compact_at is not None
            and compact_at > baseline and (wall_at is None or compact_at > wall_at)
        )
        evidence["progressAt"] = compact_at if evidence["progress"] else None
        evidence["progressTimestamp"] = utc_stamp(compact_at) if evidence["progress"] else None
    elif hit.get("nativeWait"):
        progressed = number(evidence.get("progressAt"))
        if baseline is None or progressed is None or progressed <= baseline:
            evidence.update(progress=False, progressAt=None, progressTimestamp=None)
    return evidence
