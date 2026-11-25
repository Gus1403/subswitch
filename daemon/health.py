"""Read-only operational health derived from daemon evidence, never provider probes."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from typing import Any

if __package__:
    from .rollout import due as rollout_due
else:
    from rollout import due as rollout_due

# Quota and login incidents remain with their existing provider/operator owner.
ENGINEERING_KINDS = frozenset({
    "tick-failure", "identity-collision", "lane-drained-home-reoccupied",
    "resume-failed", "walled-no-target", "token-refresh-risk",
    "notification-recipient-unsupported",
})


def number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


@dataclass
class Liveness:
    # None means collection failed, never an empty set.
    panes: set[str] | None
    births: dict[str, tuple[str, float | None]]
    config_homes: set[str] | None
    codex_homes: set[str] | None = None


def _recorded_processes(state: dict, issue: dict) -> list[tuple[str, float | None]]:
    """Return all agent generations recorded for this issue's exact subject."""
    def record(source: str, identifier: str):
        mapping = state.get(source)
        return mapping.get(identifier) if isinstance(mapping, dict) else None

    key = str(issue.get("key") or "")
    pane = str(issue.get("pane") or "")
    records = []
    if key.startswith("claude-replacement:"):
        attempt = record("claudeReplacementReservations", key.split(":", 1)[1])
        if isinstance(attempt, dict):
            records.extend((attempt.get(prefix + "AgentPid"), attempt.get(prefix + "AgentStartedAt"))
                           for prefix in ("original", "replacement"))
    elif key.startswith("claude-wall-recovery:"):
        source = record("claudePanes", pane)
        obligation = source.get("wallRecoveryObligation") if isinstance(source, dict) else None
        if isinstance(obligation, dict):
            records.append((obligation.get("agentPid"), obligation.get("agentStartedAt")))
    elif key.startswith("claude-transcript-wall:"):
        source = record("claudePanes", pane)
        receipt = source.get("transcriptWall") if isinstance(source, dict) else None
        if isinstance(receipt, dict):
            records.append((receipt.get("agentPid"), receipt.get("agentStartedAt")))
    elif key.startswith("quota-wait:"):
        source = record("claudeQuotaWaits", pane)
        if isinstance(source, dict):
            records.append((source.get("agentPid"), source.get("agentStartedAt")))
    elif key.startswith("nudge:"):
        source = record("claudeNudgeReservations", key.split(":", 1)[1])
        if isinstance(source, dict):
            records.append((source.get("dispatchAgentPid"), source.get("dispatchAgentStartedAt")))
    elif key.startswith("codex-resume:"):
        source = record("panes", pane)
        if isinstance(source, dict):
            observation = source.get("resumeObservation")
            if isinstance(observation, dict):
                records.extend((observation.get(prefix + "AgentPid"),
                                observation.get(prefix + "AgentStartedAt"))
                               for prefix in ("source", "destination"))
    # A missing generation is unknown evidence, not permission to discard a
    # pending replacement or resume after its one known process exits.
    return [(str(pid) if pid else "", number(birth)) for pid, birth in records]


def collect_liveness(state: dict, issues: list[dict]) -> Liveness:
    """Read current host evidence through the daemon's existing inventory helpers."""
    # subswitchd's sibling imports are intentionally top-level for its script
    # entrypoint. Reuse them here without moving or duplicating the scanner.
    sibling = str(Path(__file__).resolve().parent)
    if sibling not in sys.path:
        sys.path.insert(0, sibling)
    import subswitchd as daemon
    try:
        completed = subprocess.run(daemon.tmux_argv_scan_claude_panes(),
                                   capture_output=True, text=True, timeout=10)
        panes = ({line.split("\t", 1)[0] for line in completed.stdout.splitlines()}
                 if completed.returncode == 0 else None)
    except (OSError, subprocess.TimeoutExpired):
        panes = None
    births = {}
    for issue in issues:
        for pid, _ in _recorded_processes(state, issue):
            if pid and pid not in births:
                births[pid] = daemon._direct_process_birth(pid)
    homes = None
    complete_inventory = None
    # A process that ends mid-scan can make one census incomplete; retry a few
    # times before reporting the census as unknown (which keeps issues red).
    for attempt in range(3):
        if attempt:
            time.sleep(0.5)
        complete = [True]
        try:
            inventory = daemon._system_claude_inventory_source(completeness=complete)
            candidate = daemon._live_claude_homes_from_inventory(inventory)
        except (OSError, ValueError, TypeError):
            continue
        if complete[0] and "*" not in candidate:
            homes = candidate
            complete_inventory = inventory
            break
    codex_homes = None
    if complete_inventory is not None:
        try:
            codex_homes = set()
            for row in complete_inventory.values():
                if not isinstance(row, dict):
                    continue
                argv = row.get("argv") or []
                if isinstance(argv, str):
                    argv = [argv]
                executable = str(row.get("executable") or (argv[0] if argv else ""))
                if not daemon._codex_identity([str(value) for value in argv], executable):
                    continue
                environment = row.get("environment") or []
                if isinstance(environment, str):
                    environment = [environment]
                configured = next((str(value).split("=", 1)[1]
                                   for value in environment
                                   if str(value).startswith("CODEX_HOME=")), "~/.codex")
                home_path = Path(configured or "~/.codex").expanduser()
                if not home_path.is_absolute():
                    cwd = row.get("cwd")
                    if not isinstance(cwd, str) or not Path(cwd).is_absolute():
                        codex_homes = None
                        break
                    home_path = Path(cwd) / home_path
                codex_homes.add(str(home_path.resolve()))
        except (OSError, ValueError, TypeError, AttributeError):
            codex_homes = None
    return Liveness(panes, births, homes, codex_homes)


def retire_gone(issues: list[dict], state: dict, live: Liveness) -> tuple[list[dict], list[dict]]:
    active, retired = [], []
    bindings = state.get("claudeLaneBindings") or {}
    for issue in issues:
        evidence = []
        processes = []
        pane = str(issue.get("pane") or "")
        if (issue.get("kind") == "claude-wall-rotation-stalled"
                and pane and live.panes is not None and pane not in live.panes):
            evidence = ["pane-absent"]
        elif (issue.get("kind") in ("claude-wall-recovery-pending",
                                    "claude-wall-recovery-evidence-stale")
              and pane and live.panes is not None and pane in live.panes):
            recorded = _recorded_processes(state, issue)
            if len(recorded) == 1 and recorded[0][0]:
                pid, expected = recorded[0]
                status, birth = live.births.get(pid, ("unknown", None))
                processes.append({"pid": pid, "expectedBirth": expected,
                                  "status": status, "observedBirth": birth})
                if status == "absent":
                    evidence = ["pid-absent"]
                elif status == "present" and expected is not None and birth != expected:
                    evidence = ["birth-mismatch"]
        elif pane and live.panes is not None and pane not in live.panes:
            recorded = _recorded_processes(state, issue)
            if recorded:
                evidence.append("pane-absent")
            for pid, expected in recorded:
                status, birth = live.births.get(pid, ("unknown", None))
                processes.append({"pid": pid, "expectedBirth": expected,
                                  "status": status, "observedBirth": birth})
                if status == "absent":
                    evidence.append("pid-absent")
                elif status == "present" and expected is not None and birth != expected:
                    evidence.append("birth-mismatch")
                else:
                    evidence = []
                    break
        elif (issue.get("kind") == "claude-capacity-evidence-stale"
              and issue.get("provider") == "claude"):
            home = str(issue.get("subject") or "")
            try:
                if not home or not Path(home).is_absolute():
                    raise ValueError("capacity subject is not an absolute home")
                canonical = str(Path(home).resolve())
                bound = (not isinstance(bindings, dict) or any(
                    str(Path(str(key)).expanduser().resolve()) == canonical
                    for key in bindings))
            except (OSError, ValueError, RuntimeError):
                canonical = ""
                bound = True
            if (canonical and not bound
                    and live.config_homes is not None
                    and canonical not in live.config_homes):
                evidence = ["home-unbound", "home-process-absent"]
        if evidence:
            retired.append({"key": issue["key"], "kind": issue["kind"],
                            "reason": "subject-gone", "pane": pane or None,
                            "subject": issue.get("subject"),
                            "evidence": evidence, "processes": processes})
        else:
            active.append(issue)
    return active, retired


def _current_bound_wall_limit_at(state: dict, home: str, latch: dict,
                                 now: float, max_age: float) -> float | None:
    """Use only a current same-credential direct limit as capacity evidence."""
    digest = str(latch.get("accountDigest") or "")
    binding = (state.get("claudeLaneBindings") or {}).get(home) or {}
    account = (state.get("claudeLaneAccounts") or {}).get(digest) or {}
    slot = str(account.get("slot") or "")
    profile = ((state.get("claudeLaneVerifiedProfiles") or {}).get(slot)
               or (state.get("claudeVerifiedProfiles") or {}).get(slot) or {})
    if (len(digest) != 64 or binding.get("digest") != digest
            or account.get("home") != home or profile.get("digest") != digest):
        return None
    entry = ((state.get("probeLedger") or {}).get("claude") or {}).get(slot) or {}
    observed = number(entry.get("observed_at"))
    hit_at = number(latch.get("observedAt"))
    changed_at = number(binding.get("credentialChangedAt"))
    duration = number(entry.get("direct_original_duration"))
    # A direct read is scheduled at its minimum interval, not guaranteed to
    # finish on that second. Allow one health tick of scheduling margin.
    freshness = max_age if duration is None else min(3600.0, duration) + max_age
    # A later throttled or failed attempt updates the last-call outcome but
    # does not replace the windows or clock of the prior successful read.
    if (observed is None or hit_at is None or observed <= hit_at
            or (changed_at is not None and observed < changed_at)
            or not 0 <= now - observed <= freshness
            or entry.get("source") != "direct"
            or entry.get("direct_reason") != "success"):
        return None
    windows = entry.get("windows") or []
    by_name = {str(item.get("name") or "").lower(): item
               for item in windows if isinstance(item, dict)}
    kind = str(latch.get("wallKind") or "").lower()
    name = ("scoped:fable" if "fable" in kind else
            "fivehour" if kind == "usage-limit-dialog" or "session" in kind
            else "sevenday")
    window = by_name.get(name) or {}
    used = number(window.get("used_percent", window.get("usedPercent")))
    reset = number(window.get("resets_at", window.get("resetsAt")))
    return observed if used is not None and used >= 100 and reset is not None and reset > now else None


def replacement_external_progress_is_complete(attempt: dict, now: float,
                                              allow_moved: bool = False) -> bool:
    """Validate delivery-only external progress; never authorize cleanup or input."""
    observed = attempt.get("handoffReconciliation")
    proof = attempt.get("progressObservation")
    if not isinstance(observed, dict) or not (
        observed.get("status") == "external-progress-observed"
        and observed.get("automaticRecovery") is False
        and str(observed.get("sessionId") or "") == str(attempt.get("sessionId") or "")
        and str(attempt.get("sessionId") or "")
        and number(observed.get("agentStartedAt")) is not None
        and str(observed.get("agentPid") or "")
        and str(observed.get("model") or "").startswith("claude-")
        and str(observed.get("messageId") or "").startswith("msg_")
        and number(observed.get("progressAt")) is not None
        and number(observed.get("observedAt")) is not None
        and isinstance(proof, dict)
        and proof.get("status") == "prepared"
        and str(proof.get("sessionId") or "") == str(attempt.get("sessionId") or "")
        and isinstance(proof.get("transcriptPath"), str) and proof["transcriptPath"]
        and number(proof.get("device")) is not None
        and number(proof.get("inode")) is not None
        and number(proof.get("offset")) is not None
        and number(proof.get("startedAt")) is not None
    ):
        return False
    transcript = observed.get("transcript")
    offset = number(transcript.get("offset")) if isinstance(transcript, dict) else None
    progress_at = number(observed.get("progressAt"))
    observed_at = number(observed.get("observedAt"))
    started_at = number(proof.get("startedAt")) if isinstance(proof, dict) else None
    expected_model = str(attempt.get("expectedModel") or "")
    same_holder = (
        str(observed.get("agentPid") or "") == str(attempt.get("replacementAgentPid") or "")
        and number(attempt.get("replacementAgentStartedAt")) is not None
        and number(observed.get("agentStartedAt")) == number(attempt.get("replacementAgentStartedAt"))
        and transcript.get("path") == proof["transcriptPath"]
        and number(transcript.get("device")) == number(proof.get("device"))
        and number(transcript.get("inode")) == number(proof.get("inode"))
    ) if isinstance(transcript, dict) else False
    target_home = (str((Path.home() / ".claude").resolve())
                   if attempt.get("targetHome") == "active-global"
                   else str(attempt.get("targetHome") or ""))
    moved_holder = (
        allow_moved and isinstance(transcript, dict)
        and isinstance(observed.get("holderHome"), str)
        and observed["holderHome"]
        and (observed["holderHome"] != target_home
             or str(observed.get("agentPid") or "") != str(attempt.get("replacementAgentPid") or ""))
        and isinstance(transcript.get("path"), str)
        and Path(transcript["path"]).is_relative_to(Path(observed["holderHome"]))
        and number(observed.get("byteGrowth")) is not None
        and observed["byteGrowth"] > 0
    )
    return bool(
        isinstance(transcript, dict)
        and isinstance(transcript.get("path"), str) and transcript["path"]
        and number(transcript.get("device")) is not None
        and number(transcript.get("inode")) is not None
        and offset is not None and offset >= 0
        and offset == number(proof.get("offset"))
        and (same_holder or moved_holder)
        and progress_at is not None and started_at is not None and progress_at >= started_at
        and observed_at is not None and observed_at >= progress_at and observed_at <= now + 60
        and progress_at <= now + 60
        and (not expected_model.startswith("claude-") or observed.get("model") == expected_model)
    )


def retire_replaced_elsewhere(issues: list[dict], state: dict, now: float) -> tuple[list[dict], list[dict]]:
    """Retire only a live UUID holder with a later exact Claude transcript row."""
    reservations = state.get("claudeReplacementReservations") or {}
    candidates = []
    for item in issues:
        key = str(item.get("key") or "")
        attempt = reservations.get(key.split(":", 1)[1]) if key.startswith("claude-replacement:") else None
        proof = attempt.get("progressObservation") if isinstance(attempt, dict) else None
        if (isinstance(proof, dict) and proof.get("transcriptPath")
                and number(proof.get("startedAt")) is not None
                and attempt.get("sessionId") and attempt.get("targetHome")):
            candidates.append(key)
    if not candidates:
        return issues, []
    sibling = str(Path(__file__).resolve().parent)
    if sibling not in sys.path:
        sys.path.insert(0, sibling)
    import subswitchd as daemon
    try:
        inventory = daemon._system_claude_inventory_source()
    except (OSError, ValueError, TypeError):
        return issues, []
    active, retired = [], []
    for issue in issues:
        key = str(issue.get("key") or "")
        if key not in candidates:
            active.append(issue)
            continue
        attempt = reservations.get(key.split(":", 1)[1]) if key.startswith("claude-replacement:") else None
        proof = attempt.get("progressObservation") if isinstance(attempt, dict) else None
        if not isinstance(proof, dict):
            active.append(issue)
            continue
        # Known concurrent UUID holders are ambiguous. A globally incomplete
        # inventory does not by itself negate the direct live proof below,
        # but every holder actually found must agree on a sole claimant.
        evidence = daemon._read_claude_replacement_progress_evidence(
            attempt, now, inventory)
        started = number(proof.get("startedAt"))
        if evidence is None or started is None or number(evidence.get("progressAt")) is None \
                or evidence["progressAt"] <= started \
                or (evidence.get("holderHome") == daemon._claude_reservation_home(attempt)
                    and str(evidence.get("agentPid") or "")
                    == str(attempt.get("replacementAgentPid") or "")) \
                or number(evidence.get("byteGrowth")) is None \
                or evidence["byteGrowth"] <= 0:
            active.append(issue)
            continue
        pid = str(evidence["agentPid"])
        birth = number(evidence["agentStartedAt"])
        status, observed_birth = daemon._direct_process_birth(pid)
        if status != "present" or birth is None or number(observed_birth) != birth:
            active.append(issue)
            continue
        retired.append({"key": key, "kind": issue.get("kind"),
                        "reason": "session-continued-elsewhere",
                        "sessionId": evidence["sessionId"],
                        "holderPid": pid, "holderBirth": birth,
                        "home": evidence["holderHome"],
                        "transcriptPath": evidence["transcript"]["path"],
                        "byteGrowth": evidence["byteGrowth"],
                        "progressAt": evidence["progressAt"],
                        "evidence": ["live-pid-birth", "exact-uuid", "later-transcript-bytes"]})
    return active, retired


def assess(state: dict, journal: dict | None, now: float, state_mtime: float,
           max_age: float = 300, capacity: list[dict] | None = None,
           config: dict | None = None) -> list[dict]:
    """Report facts with stable generation keys; no inferred account death."""
    issues = []
    updated = number(state.get("updatedAt"))
    if updated is None:
        updated = state_mtime
    if updated > now + 60 or now - updated > max_age:
        issues.append({"key": "tick-stale", "kind": "tick-stale", "owner": "engineering",
                       "observedAt": updated, "ageSeconds": now - updated})
    # Presence is evidence. An empty durable journal can still block launches;
    # absence is the distinct healthy state.
    if journal is not None:
        started = number(journal.get("startedAt"))
        if started is None:
            issues.append({"key": "journal:unknown", "kind": "handoff-pending",
                           "owner": "engineering", "phase": "unknown"})
        elif now - started > max_age:
            issues.append({"key": "journal:" + str(journal.get("operationId", "unknown")),
                           "kind": "handoff-pending", "owner": "engineering",
                           "phase": journal.get("phase"), "ageSeconds": now - started})
    replacements = state.get("claudeReplacementReservations")
    for key, attempt in (replacements.items() if isinstance(replacements, dict) else ()):
        if not isinstance(attempt, dict) or not (attempt.get("handoffPending")
                or attempt.get("handoffStatus") in ("text-prepared", "text-written", "submitting", "sent")):
            continue
        abandoned_at = number(attempt.get("handoffAbandonedAt"))
        if abandoned_at is not None and 0 < abandoned_at <= now:
            continue
        proof = attempt.get("progressObservation")
        if isinstance(proof, dict) and proof.get("status") == "confirmed":
            continue
        if replacement_external_progress_is_complete(attempt, now):
            # This only retires the live-continuation alert. The durable
            # attempt remains explicitly unconfirmed/unsent and has not
            # earned automatic completion or capacity credit.
            continue
        started = number(proof.get("startedAt")) if isinstance(proof, dict) else None
        if started is None or now - started > max_age or started > now + 60:
            issues.append({"key": "claude-replacement:" + str(key),
                           "kind": "continuation-unconfirmed", "owner": "engineering",
                           "provider": "claude", "pane": attempt.get("paneId"),
                           "sessionId": attempt.get("sessionId"),
                           "phase": attempt.get("handoffStatus"), "observedAt": started})
    quota_waits = state.get("claudeQuotaWaits", {})
    if isinstance(quota_waits, dict):
        for pane, observation in sorted(quota_waits.items()):
            if not isinstance(observation, dict):
                continue
            observed = number(observation.get("observedAt"))
            if observed is None:
                issues.append({"key": "quota-wait:" + str(pane),
                               "kind": "quota-wait-observation-unknown",
                               "owner": "capacity", "pane": str(pane)})
                continue
            kind = "quota-waiting" if 0 <= now - observed <= max_age else "quota-wait-observation-stale"
            issues.append({"key": "quota-wait:" + str(pane), "kind": kind,
                           "owner": "capacity", "pane": str(pane),
                           "provider": "claude", "subject": observation.get("home"),
                           "observedAt": observed, "ageSeconds": now - observed})
    # The daemon's stuck record carries the wall fingerprint and the same
    # bounded 10-minute window used by its stuck heartbeat. A fresh complete
    # pane census proves the recorded pane still exists and was captured.
    scan = state.get("claudePaneScan") or {}
    listed = scan.get("panes") if isinstance(scan, dict) else None
    captured = scan.get("capturedPanes") if isinstance(scan, dict) else None
    scan_at = number(scan.get("at")) if isinstance(scan, dict) else None
    if (isinstance(listed, list) and isinstance(captured, list)
            and scan.get("listed") is True and scan_at is not None
            and 0 <= now - scan_at <= max_age):
        walls = ((state.get("providers") or {}).get("claude") or {}).get("walled") or {}
        for record in (state.get("stuckPanes") or {}).values():
            if not isinstance(record, dict) or record.get("provider") != "claude" \
                    or record.get("wallCurrent") is not True:
                continue
            pane = str(record.get("pane") or "")
            home = str(record.get("home") or "")
            since = number(record.get("stuckSince"))
            pane_state = (state.get("claudePanes") or {}).get(pane) or {}
            moved_at = number(pane_state.get("lastResumeAt")) if isinstance(pane_state, dict) else None
            if (pane not in listed or pane not in captured or home not in walls
                    or not isinstance(pane_state, dict)
                    or pane_state.get("boundHome") != home
                    or number(pane_state.get("lastCaptureAt")) != scan_at
                    or since is None or not 600 <= now - since
                    or (moved_at is not None and moved_at >= since)):
                continue
            issues.append({"key": "claude-wall-stuck:" + pane,
                           "kind": "claude-wall-rotation-stalled", "owner": "engineering",
                           "provider": "claude", "pane": pane, "subject": home,
                           "observedAt": since, "ageSeconds": now - since})
    reservations = state.get("claudeNudgeReservations", {})
    if isinstance(reservations, dict):
        for key, attempt in sorted(reservations.items()):
            if not isinstance(attempt, dict) or attempt.get("status") != "sent":
                continue
            dispatched = number(attempt.get("dispatchedAt"))
            if dispatched is None or now - dispatched <= max_age or number(attempt.get("progressObservedAt")) is not None:
                continue
            issues.append({"key": "nudge:" + str(key), "kind": "continuation-unconfirmed",
                           "owner": "engineering", "pane": attempt.get("pane"),
                           "sessionId": attempt.get("dispatchSessionId"),
                           "ageSeconds": now - dispatched})
    for pane, record in (state.get("panes") if isinstance(state.get("panes"), dict) else {}).items():
        attempt = record.get("resumeObservation") if isinstance(record, dict) else None
        if not isinstance(attempt, dict) or attempt.get("status") not in ("source-exit-pending", "prepared", "dispatched", "failed"):
            continue
        dispatched = number(attempt.get("dispatchedAt") or attempt.get("startedAt"))
        if dispatched is None or now - dispatched > max_age:
            issues.append({"key": "codex-resume:" + str(pane), "kind": "continuation-unconfirmed",
                           "owner": "engineering", "pane": pane, "sessionId": attempt.get("sessionId")})
    misses = state.get("wallMissCaptures", {})
    if isinstance(misses, dict):
        for key, miss in misses.items():
            if not isinstance(miss, dict):
                continue
            last = number(miss.get("lastAt"))
            count = number(miss.get("count"))
            if last is not None and 0 <= now - last <= max_age and count is not None and count >= 3:
                issues.append({"key": "grammar:" + str(key), "kind": "wall-grammar-unrecognized", "owner": "engineering", "pane": miss.get("pane"), "observedAt": last})
    # Each 429 event is persisted atomically with its hold. A fresh daemon
    # tick after a full quiet hour, using this same event ledger, is positive
    # evidence that the provider has produced no newer 429. A stopped daemon
    # cannot clear the alert by passage of time alone.
    events = state.get("operationalEvents", [])
    if not isinstance(events, list):
        issues.append({"key": "state:operationalEvents", "kind": "state-unreadable",
                       "owner": "engineering", "field": "operationalEvents"})
        events = []
    latest_429 = {}
    for event in events:
        if not isinstance(event, dict) or event.get("type") != "http_429":
            continue
        observed = number(event.get("at"))
        provider = event.get("provider")
        if (observed is not None and observed <= now
                and provider in ("claude", "codex")
                and observed >= number(latest_429.get(provider, {}).get("at") or 0)):
            latest_429[provider] = event
    for provider, event in latest_429.items():
        observed = number(event.get("at"))
        if (isinstance(event.get("subject"), dict)
                and config is not None and capacity is not None
                and now - observed < 3600):
            # Current subject-aware events need live holder and bound capacity
            # evidence, which run() collects after this pure assessment.
            continue
        tick_at = number(state.get("updatedAt"))
        quiet_tick = bool(
            tick_at is not None and tick_at >= observed + 3600
            and 0 <= now - tick_at <= max_age
        )
        if now - observed < 3600 or not quiet_tick:
            issues.append({"key": "http-429:" + str(event.get("id") or observed),
                           "kind": "provider-throttled", "owner": "capacity",
                           "provider": provider, "observedAt": observed})
    # A confirmed wall creates a per-session engineering obligation. Capacity
    # classification can coexist, but it cannot hide an unrecovered Fable
    # conversation merely because monitors or a busy guard blocked action.
    obligation_keys = set()
    for pane, pane_state in (state.get("claudePanes") if isinstance(state.get("claudePanes"), dict) else {}).items():
        obligation = pane_state.get("wallRecoveryObligation") if isinstance(pane_state, dict) else None
        if not isinstance(obligation, dict) or obligation.get("status") != "open":
            continue
        identity = (
            str(obligation.get("sessionId") or ""),
            str(obligation.get("agentPid") or ""),
            number(obligation.get("agentStartedAt")),
        )
        if identity in obligation_keys:
            continue
        obligation_keys.add(identity)
        observed = number(obligation.get("observedAt"))
        if observed is None:
            observed = number(obligation.get("hitAt"))
        issue = {"key": "claude-wall-recovery:" + ":".join(identity[:2]),
                 "owner": "engineering", "pane": str(pane),
                 "sessionId": obligation.get("sessionId"),
                 "subject": pane_state.get("boundHome"),
                 "reason": obligation.get("reason")}
        if observed is None or not 0 <= now - observed <= max_age:
            issue.update({"kind": "claude-wall-recovery-evidence-stale",
                          "observedAt": observed,
                          "ageSeconds": None if observed is None else now - observed})
        else:
            issue.update({"kind": "claude-wall-recovery-pending", "observedAt": observed})
        issues.append(issue)
    # JSONL receipts are intentionally report-only. They expose a walled
    # exact session after terminal scrolling, but never become a second
    # recovery actor or evidence that a keystroke was safe.
    transcript_keys = set()
    for pane, pane_state in (state.get("claudePanes") if isinstance(state.get("claudePanes"), dict) else {}).items():
        evidence = pane_state.get("transcriptWall") if isinstance(pane_state, dict) else None
        if not isinstance(evidence, dict):
            continue
        observed = number(evidence.get("observedAt"))
        identity = str(evidence.get("sessionId") or pane)
        if identity in transcript_keys:
            continue
        transcript_keys.add(identity)
        issue = {"key": "claude-transcript-wall:" + identity,
                 "owner": "engineering", "pane": str(pane),
                 "sessionId": evidence.get("sessionId"), "subject": evidence.get("home"),
                 "observedAt": observed, "source": "transcript-receipt"}
        if observed is None:
            issue.update({"kind": "claude-wall-evidence-unknown",
                          "ageSeconds": None})
        elif not 0 <= now - observed <= max_age:
            issue.update({"kind": "claude-wall-evidence-stale",
                          "ageSeconds": now - observed})
        else:
            issue["kind"] = "claude-wall-unresolved"
        issues.append(issue)
    providers = state.get("providers")
    claude_provider = providers.get("claude") if isinstance(providers, dict) else None
    if isinstance(providers, dict) and "claude" in providers and not isinstance(claude_provider, dict):
        issues.append({"key": "state:providers.claude", "kind": "state-unreadable",
                       "owner": "engineering", "subject": "providers.claude"})
    durable_walls = (
        claude_provider.get("walled", {})
        if isinstance(claude_provider, dict) else {}
    )
    if not isinstance(durable_walls, dict):
        issues.append({"key":"state:providers.claude.walled", "kind":"state-unreadable",
                       "owner":"engineering", "subject":"providers.claude.walled"})
    durable_wall_homes = set()
    if isinstance(durable_walls, dict):
        for home, latch in durable_walls.items():
            if not isinstance(latch, dict):
                continue
            durable_wall_homes.add(str(home))
            direct_observed = _current_bound_wall_limit_at(
                state, str(home), latch, now, max_age,
            )
            observed = (direct_observed if direct_observed is not None
                        else number(latch.get("observedAt")))
            issue = {"key": "claude-wall:" + str(home), "owner": "capacity",
                     "provider": "claude", "subject": str(home), "observedAt": observed}
            if direct_observed is None and (observed is None or not 0 <= now - observed <= max_age):
                issue.update({"kind": "claude-capacity-evidence-stale",
                              "ageSeconds": None if observed is None else now - observed})
            else:
                issue["kind"] = "claude-capacity-exhausted"
            (issues if issue["kind"] == "claude-capacity-evidence-stale"
             else capacity if capacity is not None else []).append(issue)
    incidents = state.get("incidents", {})
    if isinstance(incidents, dict):
        for key, incident in sorted(incidents.items()):
            if not isinstance(incident, dict) or incident.get("status") != "open":
                continue
            kind = incident.get("kind")
            if kind == "walled-account" and incident.get("provider") == "claude":
                if str(incident.get("subject") or "") in durable_wall_homes:
                    continue
                observed = number(incident.get("updatedAt"))
                issue = {"key": str(key) + ":" + str(incident.get("generation", 0)),
                         "owner": "capacity", "provider": incident.get("provider"),
                         "subject": incident.get("subject"), "observedAt": observed}
                if observed is None or not 0 <= now - observed <= max_age:
                    issue.update({"kind": "claude-capacity-evidence-stale",
                                  "ageSeconds": None if observed is None else now - observed})
                else:
                    issue["kind"] = "claude-capacity-exhausted"
                (issues if issue["kind"] == "claude-capacity-evidence-stale"
                 else capacity if capacity is not None else []).append(issue)
                continue
            if kind not in ENGINEERING_KINDS:
                continue
            observed = number(incident.get("updatedAt"))
            opened = number(incident.get("openedAt"))
            # Historical open records are not evidence of a current outage.
            if observed is None or not 0 <= now - observed <= max_age:
                continue
            if opened is None or now - opened < max_age:
                continue
            issues.append({"key": str(key) + ":" + str(incident.get("generation", 0)),
                           "kind": kind, "owner": "engineering", "provider": incident.get("provider"),
                           "subject": incident.get("subject"), "observedAt": observed})
    # The daemon's own allocation view already applies configured homes,
    # current observations, wall latches, exhausted slots and model thresholds.
    # A fleet with no eligible destination is an outage only when every bound
    # account has affirmative exhaustion evidence; unknown capacity is reported
    # by its existing stale/unknown paths instead of guessed dead here.
    if config is not None:
        try:
            sibling = str(Path(__file__).resolve().parent)
            if sibling not in sys.path:
                sys.path.insert(0, sibling)
            import subswitchd as daemon
            bound = state.get("claudeLaneBindings") or {}
            snapshot = daemon._persisted_provider_snapshot(state, "claude", "")
            configured = daemon.resolve_claude_homes(config.get("claude") or {})
            accounts = {item.account_id: item for item in snapshot.accounts}
            walled = ((state.get("providers") or {}).get("claude") or {}).get("walled") or {}
            bound_slots = [(str(index), home) for index, home in enumerate(configured, 1)
                           if isinstance(bound, dict) and home in bound]
            eligible = set(daemon._coord_usable_homes(
                "claude", config, state, {"claude": snapshot}, now))
            freshness = daemon.observation_freshness_seconds(config, "claude")
            def current(value: Any) -> bool:
                observed = number(value)
                return observed is not None and 0 <= now - observed <= freshness
            def exhausted_now(slot: str, home: str) -> bool:
                account = accounts.get(slot)
                latch = walled.get(home) if isinstance(walled, dict) else None
                binding = bound.get(home) if isinstance(bound, dict) else None
                changed_at = number(binding.get("credentialChangedAt")) if isinstance(binding, dict) else None
                same_identity = bool(
                    isinstance(binding, dict) and isinstance(latch, dict)
                    and len(str(latch.get("accountDigest") or "")) == 64
                    and binding.get("digest") == latch.get("accountDigest"))
                return bool(
                    (account and account.limit_observed and current(account.observed_at)
                     and current(account.probe_succeeded_at)
                     and "fable" not in str(account.limit_kind or "").lower()
                     and (changed_at is None or account.observed_at >= changed_at))
                    or (same_identity and "fable" not in str(latch.get("wallKind") or "").lower() and (
                        current(latch.get("observedAt"))
                        or _current_bound_wall_limit_at(state, home, latch, now, max_age) is not None))
                )
            if (bound_slots and all(
                    exhausted_now(slot, home) for slot, home in bound_slots)
                    and not eligible.intersection(home for _, home in bound_slots)):
                issues.append({"key": "claude:fleet-capacity", "kind": "claude-fleet-exhausted",
                               "owner": "capacity", "provider": "claude",
                               "subjects": [home for _, home in bound_slots]})
        except (OSError, ValueError, TypeError, AttributeError, ImportError):
            issues.append({"key": "claude-fleet-capacity-unreadable",
                           "kind": "state-unreadable", "owner": "engineering",
                           "subject": "claude-capacity"})
    return issues


def atomic_json(path: Path, value: dict) -> None:
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=path.name + ".tmp-", dir=path.parent,
    )
    temporary = Path(temporary_name)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            descriptor = -1
            json.dump(value, stream, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        if descriptor != -1:
            os.close(descriptor)
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
        raise


def engineering_escalation(root: Path, scope: str = "engineering") -> dict | None:
    """Expose a capped existing owner without turning capacity into repair work."""
    owner_path = root / scope / "owner.json"
    try:
        owner = json.loads(owner_path.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(owner, dict) or owner.get("status") != "escalation-required":
        return None
    attempt = number(owner.get("attempt"))
    if owner.get("outageId") != "engineering-unresolved" or attempt is None or attempt < 3:
        return None
    return {
        "status": "escalation-required",
        "attempt": int(attempt),
        "owner": str(owner_path),
    }


def fresh_bound_destinations(state: dict, config: dict, provider: str,
                             now: float) -> set[str]:
    """Reuse one strict fresh, eligible and current-bound destination proof."""
    sibling = str(Path(__file__).resolve().parent)
    if sibling not in sys.path:
        sys.path.insert(0, sibling)
    import subswitchd as daemon
    bound = state.get("claudeLaneBindings") or {}
    snapshot = (daemon._persisted_provider_snapshot(state, "claude", "")
                if provider == "claude" else daemon._persisted_codex_snapshot(state, ""))
    eligible = set(daemon._coord_usable_homes(
        provider, config, state, {provider: snapshot}, now))
    configured = (daemon.resolve_claude_homes(config.get("claude") or {})
                  if provider == "claude" else
                  daemon.resolve_codex_homes(config.get("codex") or {}))
    accounts = {item.account_id: item for item in snapshot.accounts}
    ledgers = state.get("probeLedger")
    ledger_rows = ledgers.get(provider) if isinstance(ledgers, dict) else None
    ledger_rows = ledger_rows if isinstance(ledger_rows, dict) else {}
    held_subjects = set()
    for entry in ledger_rows.values():
        subjects = entry.get("throttle_subjects") if isinstance(entry, dict) else None
        if isinstance(subjects, dict):
            held_subjects.update(label for label, deadline in subjects.items()
                                 if isinstance(label, str)
                                 and (number(deadline) or 0) > now)
    lane_accounts = state.get("claudeLaneAccounts") or {}
    profiles = state.get("claudeLaneVerifiedProfiles") or {}
    fallback_profiles = state.get("claudeVerifiedProfiles") or {}
    codex_identities = state.get("codexIdentities") or {}
    fresh = set()
    for index, home in enumerate(configured, 1):
        if home not in eligible:
            continue
        slot = str(index) if provider == "claude" else home
        entry = ledger_rows.get(slot)
        if isinstance(entry, dict) and (number(entry.get("throttle_until_wall")) or 0) > now:
            continue
        account = accounts.get(slot)
        if provider == "codex":
            identity = codex_identities.get(home) if isinstance(codex_identities, dict) else None
            digest = (hashlib.sha256((str(identity.get("accountId") or "") + "|"
                                      + str(identity.get("email") or "")).strip().lower().encode()).hexdigest()
                      if isinstance(identity, dict) else None)
            if (account is not None and isinstance(identity, dict)
                    and identity.get("accountId")
                    and "account:" + digest not in held_subjects):
                fresh.add(home)
            continue
        binding = bound.get(home) if isinstance(bound, dict) else None
        if not isinstance(binding, dict):
            continue
        digest = str(binding.get("digest") or "")
        lane = lane_accounts.get(digest) if isinstance(lane_accounts, dict) else None
        profile = (profiles.get(slot) or fallback_profiles.get(slot) or {})
        changed_at = number(binding.get("credentialChangedAt"))
        if (len(digest) == 64 and isinstance(lane, dict)
                and lane.get("home") == home and str(lane.get("slot")) == slot
                and isinstance(profile, dict) and profile.get("digest") == digest
                and account is not None
                and (changed_at is None or (
                    account.observed_at >= changed_at
                    and account.probe_succeeded_at >= changed_at))):
            org, email = lane.get("organizationUuid"), lane.get("email")
            identity = (str(org) + "|" + str(email or "")) if org else email
            account_digest = (hashlib.sha256(str(identity).strip().lower().encode()).hexdigest()
                              if identity else None)
            token = lane.get("accessTokenDigest")
            if (not account_digest or "account:" + account_digest not in held_subjects) and (
                    not token or "token:" + str(token) not in held_subjects):
                fresh.add(home)
    return fresh


def classify_stale_claude_capacity(issues: list[dict], capacity: list[dict],
                                  state: dict, config: dict | None, now: float,
                                  liveness: Liveness | None) -> None:
    """Move idle stale walls to capacity only with a fresh bound destination."""
    stale = [item for item in issues
             if item.get("kind") == "claude-capacity-evidence-stale"]
    if not stale or config is None or liveness is None:
        return
    if liveness.panes is None or liveness.config_homes is None:
        return
    try:
        bound = state.get("claudeLaneBindings") or {}
        if not fresh_bound_destinations(state, config, "claude", now):
            return
        live_pane_homes = {
            pane.get("boundHome") for pane_id, pane in
            (state.get("claudePanes") or {}).items()
            if pane_id in liveness.panes and isinstance(pane, dict)
        }
        walls = ((state.get("providers") or {}).get("claude") or {}).get("walled") or {}
        for item in stale:
            home = item.get("subject")
            # Inventory homes are canonical. An alias or malformed wall key
            # cannot prove that the corresponding process home is idle.
            if not isinstance(home, str) or str(Path(home).resolve()) != home:
                continue
            latch = walls.get(home) if isinstance(walls, dict) else None
            recorded_pane = latch.get("pane") if isinstance(latch, dict) else None
            pane_state = ((state.get("claudePanes") or {}).get(recorded_pane)
                          if recorded_pane else None)
            recorded_holder = bool(
                recorded_pane in liveness.panes
                and (not isinstance(pane_state, dict)
                     or pane_state.get("boundHome") in (None, home)))
            if (home in bound and home not in liveness.config_homes
                    and home not in live_pane_homes and not recorded_holder):
                issues.remove(item)
                capacity.append(item)
    except (OSError, ValueError, TypeError, AttributeError, ImportError):
        # Missing identity, inventory, or fleet evidence keeps a stale wall red.
        return


def classify_throttle_events(issues: list[dict], capacity: list[dict],
                             state: dict, config: dict | None, now: float,
                             liveness: Liveness | None) -> None:
    """A held, idle account is capacity information while peers can serve work."""
    events = state.get("operationalEvents")
    if not isinstance(events, list):
        return
    recent = [event for event in events if isinstance(event, dict)
              and event.get("type") == "http_429"
              and event.get("provider") in ("claude", "codex")
              and (at := number(event.get("at"))) is not None
              and 0 <= now - at < 3600]
    by_provider = {provider: [event for event in recent
                              if event.get("provider") == provider]
                   for provider in ("claude", "codex")}
    for provider, provider_events in by_provider.items():
        if not provider_events:
            continue
        bound = set()
        if config is not None:
            try:
                sibling = str(Path(__file__).resolve().parent)
                if sibling not in sys.path:
                    sys.path.insert(0, sibling)
                import subswitchd as daemon
                if provider == "claude":
                    bindings = state.get("claudeLaneBindings") or {}
                    homes = daemon.resolve_claude_homes(config.get("claude") or {})
                    bound = {home for home in homes if isinstance(bindings, dict)
                             and home in bindings}
                else:
                    identities = state.get("codexIdentities") or {}
                    homes = daemon.resolve_codex_homes(config.get("codex") or {})
                    bound = {home for home in homes if isinstance(identities, dict)
                             and isinstance(identities.get(home), dict)
                             and identities[home].get("accountId")}
            except (OSError, ValueError, TypeError, AttributeError, ImportError):
                bound = set()
        def current_home(subject: dict) -> str | None:
            recorded = subject.get("home")
            recorded = recorded if isinstance(recorded, str) else None
            account_digest = subject.get("accountDigest")
            token_digest = subject.get("tokenDigest")
            proven = False
            matches = set()
            for candidate in bound:
                if provider == "claude":
                    binding_rows = state.get("claudeLaneBindings")
                    binding = (binding_rows.get(candidate)
                               if isinstance(binding_rows, dict) else None)
                    credential = binding.get("digest") if isinstance(binding, dict) else None
                    lane_rows = state.get("claudeLaneAccounts")
                    lane = (lane_rows.get(credential)
                            if isinstance(lane_rows, dict) else None)
                    if not isinstance(lane, dict) or lane.get("home") != candidate:
                        continue
                    email = lane.get("email")
                    org = lane.get("organizationUuid")
                    token = lane.get("accessTokenDigest")
                    identity = (str(org) + "|" + str(email or "")) if org else email
                else:
                    identity_rows = state.get("codexIdentities")
                    lane = (identity_rows.get(candidate)
                            if isinstance(identity_rows, dict) else None)
                    if not isinstance(lane, dict):
                        continue
                    identity = (str(lane.get("accountId") or "") + "|"
                                + str(lane.get("email") or ""))
                    token = None
                if identity:
                    proven = True
                    digest = hashlib.sha256(str(identity).strip().lower().encode()).hexdigest()
                    if digest == account_digest:
                        matches.add(candidate)
                if token:
                    proven = True
                    if token == token_digest:
                        matches.add(candidate)
            if len(matches) == 1:
                return next(iter(matches))
            if matches:
                return None
            # A moved or replaced account cannot be declared idle from its
            # former home's census. In sparse legacy fixtures the recorded
            # bound home remains the only available subject proof.
            return recorded if recorded in bound and not proven else None

        throttled_homes = {current_home(subject) for event in provider_events
                           if isinstance((subject := event.get("subject")), dict)}
        throttled_homes.discard(None)
        fleet_blind = bool(bound and len(throttled_homes) * 2 >= len(bound))
        try:
            fresh = (fresh_bound_destinations(state, config, provider, now)
                     if config is not None else set())
        except (OSError, ValueError, TypeError, AttributeError, ImportError):
            fresh = set()
        for event in provider_events:
            subject = event.get("subject")
            if not isinstance(subject, dict):
                # assess() preserves the old latest-event fault rule.
                continue
            observed = number(event.get("at"))
            home = current_home(subject)
            hold_until = number(subject.get("holdUntil"))
            if hold_until is None:
                hold_until = observed + 3600
            item = {"key": "http-429:" + str(event.get("id") or observed),
                    "kind": "provider-throttled", "owner": "capacity",
                    "provider": provider, "observedAt": observed,
                    "subject": subject, "holdUntil": hold_until}
            if any(existing.get("key") == item["key"] for existing in issues):
                continue
            recorded_home = subject.get("home")
            holder_homes = {home}
            if isinstance(recorded_home, str):
                holder_homes.add(recorded_home)
            pane_rows = state.get("claudePanes" if provider == "claude" else "panes") or {}
            live_pane = bool(liveness is not None and liveness.panes is not None
                             and isinstance(pane_rows, dict) and any(
                                 pane_id in liveness.panes and isinstance(row, dict)
                                 and (row.get("boundHome") or row.get("home")
                                      or row.get("codexHome")) in holder_homes
                                 for pane_id, row in pane_rows.items()))
            process_homes = (liveness.config_homes if provider == "claude"
                             else liveness.codex_homes) if liveness is not None else None
            holder = (liveness is None or liveness.panes is None
                      or process_homes is None or "*" in process_homes
                      or bool(holder_homes.intersection(process_homes)) or live_pane)
            fault = (subject.get("unheldRequest") is not True
                     or home is None
                     or holder or not (fresh - {home}) or fleet_blind)
            (issues if fault else capacity).append(item)


def run(root: Path, now: float, command: str | None = None,
        service_unavailable: bool = False, liveness: Liveness | None = None) -> dict:
    retired = []
    capacity = []
    try:
        path = root / "state.json"
        state = json.loads(path.read_text())
        if not isinstance(state, dict):
            raise ValueError("state must be object")
        journal_path = root / "claude-lane-journal.json"
        journal = json.loads(journal_path.read_text()) if journal_path.exists() else None
        if journal is not None and not isinstance(journal, dict):
            raise ValueError("journal must be object")
        config_path = root / "config.json"
        config_error = False
        try:
            config = json.loads(config_path.read_text()) if config_path.exists() else None
            if config is not None and not isinstance(config, dict):
                raise ValueError("config must be object")
        except (OSError, ValueError, TypeError):
            config = None
            config_error = True
        issues = assess(state, journal, now, path.stat().st_mtime,
                        capacity=capacity, config=config)
        if config_error:
            issues.append({"key": "config-unreadable", "kind": "state-unreadable",
                           "owner": "engineering", "subject": "config.json"})
        candidates = any(issue.get("pane") or issue.get("kind") == "claude-capacity-evidence-stale"
                         for issue in issues)
        throttle_events = state.get("operationalEvents")
        throttle_events = throttle_events if isinstance(throttle_events, list) else []
        candidates = candidates or any(
            isinstance(event, dict) and event.get("type") == "http_429"
            and isinstance(event.get("subject"), dict)
            and (at := number(event.get("at"))) is not None
            and 0 <= now - at < 3600
            for event in throttle_events)
        if candidates:
            try:
                if liveness is None:
                    liveness = collect_liveness(state, issues)
                issues, retired = retire_gone(issues, state, liveness)
            except Exception:
                # Liveness collection is advisory. An unreadable host or
                # malformed retained subject keeps the original issue list.
                retired = []
        classify_stale_claude_capacity(issues, capacity, state, config, now, liveness)
        try:
            classify_throttle_events(issues, capacity, state, config, now, liveness)
        except (OSError, ValueError, TypeError, AttributeError, ImportError,
                KeyError, IndexError, RuntimeError):
            issues.append({"key": "http-429:classification-unreadable",
                           "kind": "provider-throttled", "owner": "capacity"})
        try:
            issues, continued = retire_replaced_elsewhere(issues, state, now)
            retired.extend(continued)
        except (OSError, ValueError, TypeError, AttributeError):
            pass
    except (OSError, ValueError):
        issues = [{"key": "state-unreadable", "kind": "state-unreadable", "owner": "engineering"}]
    if service_unavailable:
        issues.append({"key": "service-unavailable", "kind": "service-unavailable", "owner": "engineering"})
    try:
        work = rollout_due(root, now)
    except (OSError, ValueError, TypeError):
        issues.append({"key": "rollout-plan-unreadable", "kind": "state-unreadable", "owner": "engineering"})
        work = []
    result = {"checkedAt": now, "healthy": not issues, "issues": issues,
              "capacity": capacity,
              "retired": retired, "workItems": work}
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    evidence = root / "health-report.json"
    atomic_json(evidence, result)
    if command:
        # Fixed argv, evidence file only. Never execute incident-provided commands.
        try:
            child = subprocess.run([command, str(evidence)], capture_output=True, timeout=30)
            result["dispatchExit"] = child.returncode
        except (OSError, subprocess.TimeoutExpired):
            result["dispatchExit"] = 75
        escalations = [entry for scope in ("engineering", "engineering-rollout")
                       if (entry := engineering_escalation(root, scope)) is not None]
        if escalations:
            result["engineeringEscalation"] = escalations[0]
            result["engineeringEscalations"] = escalations
        # A fixed engineering dispatcher that failed after assessment is an
        # operational failure too.  Do not leave a report claiming healthy
        # merely because state assessment itself had no current issue.
        result["healthy"] = not issues and result["dispatchExit"] == 0
        atomic_json(evidence, result)
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=Path(os.environ.get("SUBSWITCH_CONFIG_HOME", "~/.config/subswitch")).expanduser())
    parser.add_argument("--service-unavailable", action="store_true")
    args = parser.parse_args()
    result = run(args.root, time.time(), os.environ.get("SUBSWITCH_ENGINEERING_COMMAND"), args.service_unavailable)
    print(json.dumps(result, sort_keys=True))
    return 0 if result["healthy"] and result.get("dispatchExit", 0) == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
