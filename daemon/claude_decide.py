"""Claude one-decision fact adaptation and ordered move candidates."""

import re
from typing import Any, Callable, Dict, Optional, Sequence, Tuple

from allocation import model_key
from policy import ProviderSnapshot


_FOOTER_BACKGROUND_BADGE_RE = re.compile(
    r"(?:·|,)\s*[1-9]\d*\s+(?:shells?|monitors?)\b", re.IGNORECASE,
)


def transcript_limit_current(account: Any, rejected_at: Optional[float]) -> bool:
    """A limit remains blocking until a later usable account read proves recovery."""
    if rejected_at is None:
        return False
    observed_at = getattr(account, "observed_at", None)
    return (getattr(account, "usable", None) is not True or
            observed_at is None or observed_at <= rejected_at)


def prewall_pressure(windows: Dict[str, Any], model: str,
                     thresholds: Dict[str, float], now: float) -> Optional[Tuple[str, float, float]]:
    """Return the first fresh, reset-backed window at the move threshold."""
    checks = (("fivehour", thresholds["fiveHour"]),
              ("sevenday", thresholds["weekly"]))
    family = model_key(model)
    if family:
        checks += (("scoped:" + family, thresholds["weekly"]),)
    pressured = []
    if not any(name in windows for name, _ in checks[:2]):
        return None
    for name, limit in checks:
        window = windows.get(name)
        if window is not None and window.used_percent >= limit:
            if window.resets_at is None or float(window.resets_at) <= now:
                return None
            pressured.append((name, float(window.used_percent), float(window.resets_at)))
    if not pressured:
        return None
    highest = max(pressured, key=lambda item: item[1])
    return highest[0], highest[1], max(item[2] for item in pressured)


def prewall_clear(windows: Dict[str, Any], model: str,
                  thresholds: Dict[str, float], margin: float,
                  required: tuple[str, ...] = ()) -> bool:
    """A peer must be below every relevant threshold by the hysteresis margin."""
    checks = (("fivehour", thresholds["fiveHour"]),
              ("sevenday", thresholds["weekly"]))
    family = model_key(model)
    if family:
        checks += (("scoped:" + family, thresholds["weekly"]),)
    return all((windows.get(name) is not None or name not in required)
               and (windows[name].used_percent < limit - margin
                    if windows.get(name) is not None else True)
               for name, limit in checks)


_ESC_TO_CANCEL_RE = re.compile(r"\besc to cancel\b", re.IGNORECASE)


def _claude_open_dialog_text(capture: str) -> bool:
    """An unknown Esc-to-cancel prompt is open below the last prompt row.

    Scrollback above it (a /rate-limit-options reply) and non-modal panels
    above an empty editor are not dialogs.
    """

    lines = capture.splitlines()
    last_prompt = max((i for i, line in enumerate(lines) if line.lstrip().startswith("❯")),
                      default=-1)
    return any(_ESC_TO_CANCEL_RE.search(line) for line in lines[last_prompt + 1:])


def footer_background_work(capture: str, *, legacy: Any) -> bool:
    """Read only the current footer's owned shell/monitor badge for a decision."""

    return any(_FOOTER_BACKGROUND_BADGE_RE.search(line)
               for line in legacy._claude_current_footer(capture))


def recent_failed_targets(
    state: Dict[str, Any], session_id: str, now: float,
    *, number: Callable[[Any], Optional[float]],
) -> Tuple[str, ...]:
    """Bound target retry memory to the exact UUID and the last 24 hours."""

    failed = set()
    for reservation in (state.get("claudeReplacementReservations") or {}).values():
        if not isinstance(reservation, dict) or reservation.get("sessionId") != session_id:
            continue
        at = number(reservation.get("reservedAt"))
        status = str(reservation.get("status") or "")
        if (at is None or not 0 <= now - at < 86400 or reservation.get("sourceUntouched")
                or status in ("completed", "completed-with-note", "inplace-completed",
                              "inplace-completed-with-note")
                or not reservation.get("targetHome")):
            continue
        failed.add(str(reservation["targetHome"]))
    return tuple(sorted(failed))

def adapt_claude_panes(
    panes: Sequence[Dict[str, Any]], snapshot: ProviderSnapshot,
    config: Dict[str, Any], state: Dict[str, Any], now: float,
    *, legacy: Any,
) -> Dict[str, Any]:
    """Adapt the tick's existing scan and fresh account read; never execute."""

    resolve_claude_homes = legacy.resolve_claude_homes
    _lifecycle_active_owners = legacy._lifecycle_active_owners
    ClaudeMovePolicy = legacy.ClaudeMovePolicy
    _claude_fable_floor = legacy._claude_fable_floor
    CLAUDE_MODEL_SWITCH_TARGET = legacy.CLAUDE_MODEL_SWITCH_TARGET
    _claude_wall_model = legacy._claude_wall_model
    _claude_inplace_draft = legacy._claude_inplace_draft
    _claude_usage_limit_dialog_match = legacy._claude_usage_limit_dialog_match
    _claude_usage_limit_waiting = legacy._claude_usage_limit_waiting
    _claude_cancelled_wait_current = legacy._claude_cancelled_wait_current
    _claude_monthly_spend_dialog_start = legacy._claude_monthly_spend_dialog_start
    _claude_tui_status_walk = legacy._claude_tui_status_walk
    _claude_current_footer = legacy._claude_current_footer
    CLAUDE_WALL_CAPTURE_LINES = legacy.CLAUDE_WALL_CAPTURE_LINES
    CLAUDE_TUI_SEPARATOR_RE = legacy.CLAUDE_TUI_SEPARATOR_RE
    PANE_IDLE_PROMPT_RE = legacy.PANE_IDLE_PROMPT_RE
    claude_account_state = legacy.claude_account_state
    _claude_home_wall_latch = legacy._claude_home_wall_latch
    number = legacy.number
    _claude_latch_walls_capture = legacy._claude_latch_walls_capture
    _claude_wall_match = legacy._claude_wall_match
    ClaudeAccountState = legacy.ClaudeAccountState
    claude_wall_kind = legacy.claude_wall_kind
    _claude_fresh_slot_windows = legacy._claude_fresh_slot_windows
    _claude_last_read_target = legacy._claude_last_read_target
    allocation_model_key = legacy.allocation_model_key
    _claude_target_reserved = legacy._claude_target_reserved
    _claude_automatic_replacement_home_ready = legacy._claude_automatic_replacement_home_ready
    _claude_permission_settings_match = legacy._claude_permission_settings_match
    ClaudeMoveAccountState = legacy.ClaudeMoveAccountState
    _claude_home_login_dead = legacy._claude_home_login_dead
    ClaudeMovePaneFacts = legacy.ClaudeMovePaneFacts
    _claude_usage_limit_dialog_has_active_background = legacy._claude_usage_limit_dialog_has_active_background
    _one_decision_recent_failed_targets = legacy._one_decision_recent_failed_targets
    decide_claude_pane = legacy.decide_claude_pane


    homes = resolve_claude_homes(config)
    owners = _lifecycle_active_owners()
    inventory = next((item.get("resumeInventory") for item in panes
                      if isinstance(item.get("resumeInventory"), dict)), {})
    records = [row.get("sessionRecord") for row in inventory.values()
               if isinstance(row, dict) and isinstance(row.get("sessionRecord"), dict)]
    claims = {}
    for claim_uuid, claim_pid in (
        [(str(item.get("sessionId") or ""), str(item.get("agentPid") or ""))
         for item in panes]
        + [(str(row.get("sessionId") or ""), str(row.get("pid") or ""))
           for row in records]
    ):
        if claim_uuid and claim_pid:
            claims.setdefault(claim_uuid, set()).add(claim_pid)
    policy = ClaudeMovePolicy(now, fable_floor_percent=_claude_fable_floor(config),
                              model_switch_target=CLAUDE_MODEL_SWITCH_TARGET,
                              last_read_target_max_age_seconds=legacy._cfg_num(
                                  config, "lastReadTargetMaxAgeSeconds", 21600),
                              last_read_target_max_pct=legacy._cfg_num(
                                  config, "lastReadTargetMaxPct", 50))
    decisions = {}
    target_readiness = {}
    permission_matches = {}
    account_states = {}
    slot_windows = {}
    prewall_windows = {}
    switch_usable = {}
    login_dead = {}
    last_reads = {}
    recent_targets = {}
    pressure_cache = {}
    bindings = state.get("claudeLaneBindings") or {}
    managed_homes = set(homes)
    raw_thresholds = config.get("thresholds")
    raw_thresholds = raw_thresholds if isinstance(raw_thresholds, dict) else {}
    thresholds = {"fiveHour": legacy._cfg_num(raw_thresholds, "fiveHour", 95),
                  "weekly": legacy._cfg_num(raw_thresholds, "weekly", 95)}
    margin = 100.0 * legacy._cfg_num(config, "hysteresis", 0.05)
    for entry in panes:
        pane = str(entry.get("pane") or "")
        home = str(entry.get("home") or "")
        if not pane:
            continue
        capture = str(entry.get("screenCapture") or "")
        current_wall = _claude_wall_match(capture) if capture else None
        auth_dead_screen = bool(capture and legacy._claude_auth_dead_match(
            capture, legacy._configured_signatures(
                config, "authDeadSignatures", legacy.DEFAULT_CLAUDE_AUTH_DEAD_SIGNATURES)))
        model = _claude_wall_model(entry) or str(entry.get("model") or "")
        draft = _claude_inplace_draft(capture) if capture else None
        dialog_match = _claude_usage_limit_dialog_match(capture) if capture else None
        native_wait = bool(capture and _claude_usage_limit_waiting(capture))
        cancelled_wait = bool(capture and not native_wait
                              and _claude_cancelled_wait_current(capture))
        dialog = ("usage-limit" if dialog_match else
                  "monthly-spend" if _claude_monthly_spend_dialog_start(capture.splitlines()) is not None else
                  "" if native_wait or cancelled_wait else
                  "other" if _claude_open_dialog_text(capture) else "")
        # A capture can lose the editor's box after Esc while retaining an
        # empty prompt and a current background footer. That is not a draft.
        lines = capture.splitlines()[-CLAUDE_WALL_CAPTURE_LINES:]
        empty_prompts = [index for index, line in enumerate(lines)
                         if PANE_IDLE_PROMPT_RE.fullmatch(line)]
        footer_lines = set(_claude_current_footer(capture)) if empty_prompts else set()
        bare_empty_prompt = bool(empty_prompts and all(
            not line.strip() or CLAUDE_TUI_SEPARATOR_RE.fullmatch(line)
            or line in footer_lines
            for line in lines[empty_prompts[-1] + 1:]))
        pid = str(entry.get("agentPid") or "")
        receipt = (inventory.get(pid) or {}).get("sessionRecord") or {}
        status = str(receipt.get("status") or "unknown")
        # The receipt's status can be unknown while the same scan has a quiet
        # bare prompt. Use that terminal proof, never the account wall alone.
        if capture and status.lower() not in ("busy", "working", "running"):
            quiet_prompt = entry.get("quietPrompt")
            if quiet_prompt is None:
                walked = _claude_tui_status_walk(capture.splitlines()[-CLAUDE_WALL_CAPTURE_LINES:])
                quiet_prompt = bool(walked.prompt_index is not None
                                    and walked.spinner_index is None
                                    and PANE_IDLE_PROMPT_RE.fullmatch(walked.prompt))
            if quiet_prompt:
                status = "idle"
        session_id = str(entry.get("sessionId") or "")
        if session_id and session_id not in recent_targets:
            recent_targets[session_id] = _one_decision_recent_failed_targets(
                state, session_id, now)
        other_holder = bool(session_id and any(
            claim_pid != pid for claim_pid in claims.get(session_id, ())))
        account_id = str(
            (bindings.get(home) or {}).get("digest")
            or entry.get("accountDigest") or "")
        accounts = {}
        for candidate_home in managed_homes | ({home} if home else set()):
            account_key = (candidate_home, model)
            if account_key not in account_states:
                account_states[account_key] = claude_account_state(
                    state, snapshot, config, candidate_home, now, model)
            account = account_states[account_key]
            if candidate_home == home and current_wall is not None:
                # A current pane wall is newer, exact-holder evidence than a
                # provider read which still reports this account as usable.
                # The guarded mover rechecks the wall before any action.
                latch = _claude_home_wall_latch(state, home, now)
                binding = bindings.get(home) or {}
                reset = number((latch or {}).get("resetAt"))
                if not (isinstance(latch, dict) and latch.get("accountDigest")
                        and latch["accountDigest"] == binding.get("digest")
                        and _claude_latch_walls_capture(latch, capture)):
                    reset = None
                if reset is None and (number(entry.get("resetsAt")) or 0) > now:
                    # The scan parsed this wall's own reset from the screen.
                    reset = number(entry.get("resetsAt"))
                account = ClaudeAccountState(
                    False, reset,
                    "model:fable" if claude_wall_kind(current_wall.kind) == "fable"
                    else "account", "current-pane-wall")
            elif candidate_home == home and account.usable is None:
                latch = _claude_home_wall_latch(state, home, now)
                binding = bindings.get(home) or {}
                reset = number((latch or {}).get("resetAt"))
                if (isinstance(latch, dict) and latch.get("accountDigest")
                        and latch["accountDigest"] == binding.get("digest")
                        and reset is not None and reset > now
                        and _claude_latch_walls_capture(latch, capture)):
                    account = ClaudeAccountState(
                        False, reset,
                        "model:fable" if claude_wall_kind(latch.get("wallKind")) == "fable"
                        else "account", "wall-latch")
            transcript_at = number(entry.get("transcriptStuckAt"))
            if (candidate_home == home and
                    transcript_limit_current(account, transcript_at)):
                account = ClaudeAccountState(
                    False, account.blocked_until,
                    account.scope if account.scope in ("account", "login") or
                    account.scope.startswith("model:") else "account",
                    "transcript-limit", transcript_at)
            if candidate_home not in slot_windows:
                slot_windows[candidate_home] = (
                    _claude_fresh_slot_windows(snapshot, config, candidate_home, now) or {})
                prewall_windows[candidate_home] = (
                    legacy._claude_prewall_slot_windows(
                        snapshot, config, candidate_home, now) or {})
            windows = slot_windows[candidate_home]
            if candidate_home not in last_reads and account.usable is None:
                last_reads[candidate_home] = _claude_last_read_target(
                    state, snapshot, config, candidate_home, now)
            last_read = last_reads.get(candidate_home) if account.evidence == "no-fresh-usage-read" else None
            relevant = [windows.get("fivehour"), windows.get("sevenday")]
            family = allocation_model_key(model)
            if family:
                relevant.append(windows.get("scoped:" + family))
            percentages = [float(window.used_percent) for window in relevant
                           if window is not None]
            headroom = max(0.0, 100.0 - max(percentages)) if percentages else None
            fable_window = windows.get("scoped:fable")
            # An absent scoped window means this account has no Fable cap.
            fable_headroom = (max(0.0, 100.0 - float(fable_window.used_percent))
                              if fable_window is not None else 100.0)
            binding = bindings.get(candidate_home) or {}
            candidate_id = str(binding.get("digest") or "")
            if snapshot is None or candidate_home == home:
                launch_ready = True
            else:
                if candidate_home not in target_readiness:
                    target_readiness[candidate_home] = bool(
                        not _claude_target_reserved(candidate_home, config)
                        and _claude_automatic_replacement_home_ready(candidate_home)[0])
                pair = (home, candidate_home)
                if pair not in permission_matches:
                    permission_matches[pair] = _claude_permission_settings_match(
                        home, candidate_home)
                launch_ready = target_readiness[candidate_home] and permission_matches[pair]
            if candidate_home not in login_dead:
                login_dead[candidate_home] = _claude_home_login_dead(state, candidate_home)
            if candidate_home not in switch_usable:
                switch_usable[candidate_home] = (claude_account_state(
                    state, snapshot, config, candidate_home, now,
                    CLAUDE_MODEL_SWITCH_TARGET).usable is True)
            accounts[candidate_home] = ClaudeMoveAccountState(
                candidate_home, account_id=candidate_id,
                managed=candidate_home in managed_homes,
                logged_in=not login_dead[candidate_home],
                usable=account.usable, scope=account.scope,
                blocked_until=account.blocked_until, headroom=headroom,
                fable_headroom=fable_headroom,
                switch_model_usable=switch_usable[candidate_home],
                launch_ready=launch_ready,
                last_read_at=last_read[0] if last_read else None,
                last_read_weekly=last_read[1] if last_read else None,
                last_read_five_hour=last_read[2] if last_read else None,
                wall_since_last_read=last_read[3] if last_read else False,
                plan_usable=last_read[4] if last_read else False,
                last_read_recently_failed=bool(last_read and candidate_home in
                                               recent_targets.get(session_id, ())),
            )
        rejection = entry.get("transcriptRejection") or {}
        rejected_at = number(rejection.get("at"))
        process_at = number(entry.get("agentStartEpoch"))
        account_blocked = bool(accounts.get(home) and accounts[home].usable is False)
        last_rejected = bool(auth_dead_screen or entry.get("authDead") or (account_blocked and (
            entry.get("transcriptStuckAt") or
            rejected_at is not None and process_at is not None
            and rejected_at >= process_at)))
        session = str(entry.get("session") or "")
        customer = session.startswith(("customer-", "lead-", "customers-"))
        facts = ClaudeMovePaneFacts(
            pane=pane, home=home, model=model, status=status,
            tool_running=bool(entry.get("waitingOnTool")),
            working_spinner=bool(capture and _claude_tui_status_walk(
                capture.splitlines()[-CLAUDE_WALL_CAPTURE_LINES:]).spinner_index is not None),
            background_work=bool(entry.get("backgroundWork") or
                                 footer_background_work(capture, legacy=legacy) or
                                 _claude_usage_limit_dialog_has_active_background(capture, dialog_match)),
            draft=draft or "", draft_ambiguous=bool(capture and draft is None and
                not dialog and not bare_empty_prompt and not auth_dead_screen),
            dialog=dialog,
            last_rejected=last_rejected,
            wall_wait=native_wait or cancelled_wait,
            cannot_work=bool(entry.get("wallStatus") or entry.get("authDead")
                             or auth_dead_screen or current_wall
                             or last_rejected or native_wait or cancelled_wait),
            lifecycle_owned=bool(session and (
                session in owners if owners is not None else customer)),
            customer=customer,
            own_dead_screen=bool(current_wall or auth_dead_screen or native_wait
                                 or cancelled_wait or dialog_match),
            other_live_holder=other_holder, account_id=account_id,
            recent_failed_targets=(() if entry.get("transcriptStuckAt")
                                   else recent_targets[session_id] if session_id else ()),
            pane_dead=bool(entry.get("paneDead")),
        )
        decision = decide_claude_pane(facts, accounts, policy)
        if (decision.action == "stay" and home in managed_homes
                and accounts[home].usable is not False and not login_dead[home]
                and prewall_windows.get(home)):
            source_windows = prewall_windows.get(home) or {}
            pressure_key = (home, model)
            if pressure_key not in pressure_cache:
                pressure_cache[pressure_key] = prewall_pressure(
                    source_windows, model, thresholds, now)
            pressure = pressure_cache[pressure_key]
            if pressure and pressure[1] < 100.0:
                record = state.setdefault("claudePanes", {}).setdefault(pane, {})
                blocked = record.get("prewallBlockedAccounts") or {}
                blocked_digests = (blocked.get("untilByDigest") or {}
                                   if blocked.get("sessionId") == session_id else {})
                blocked_digests = {digest: reset for digest, reset in
                                   blocked_digests.items() if (number(reset) or 0) > now}
                if blocked_digests:
                    record["prewallBlockedAccounts"] = {
                        "sessionId": session_id, "untilByDigest": blocked_digests}
                else:
                    record.pop("prewallBlockedAccounts", None)
                clean = (facts.status == "idle" and not facts.tool_running
                         and not facts.background_work and not facts.draft
                         and not facts.draft_ambiguous and not facts.dialog
                         and not facts.last_rejected and not facts.cannot_work
                         and not facts.lifecycle_owned and not facts.other_live_holder
                         and not facts.pane_dead and not customer
                         and not entry.get("pendingTurn")
                         and entry.get("quietPrompt") is True)
                if not clean:
                    record.pop("prewallIdleSince", None)
                    if (facts.status != "idle" or facts.tool_running
                            or facts.background_work or facts.draft
                            or facts.draft_ambiguous or facts.dialog):
                        legacy._increment_operational_counter(
                            state, "claude_prewall_skipped_busy")
                else:
                    record.setdefault("prewallIdleSince", now)
                    candidates = [(account, 100.0 - max(
                        window.used_percent for window in prewall_windows[candidate_home].values()))
                                  for candidate_home, account in accounts.items()
                                  if candidate_home != home and account.managed
                                  and account.logged_in and account.usable is not False
                                  and account.launch_ready and prewall_windows.get(candidate_home)
                                  and candidate_home not in facts.recent_failed_targets
                                  and account_id and account.account_id
                                  and account.account_id != account_id
                                  and account.account_id not in blocked_digests
                                  and prewall_clear(prewall_windows[candidate_home],
                                                    model, thresholds, margin,
                                                    (pressure[0],) if not pressure[0].startswith("scoped:") else ())
                                  and ("fable" not in model.lower() or
                                       prewall_windows[candidate_home].get("scoped:fable") is None or
                                       100.0 - prewall_windows[candidate_home]["scoped:fable"].used_percent
                                       >= policy.fable_floor_percent)]
                    if candidates:
                        target = min(candidates, key=lambda item: (-item[1],
                                                                    item[0].home))[0]
                        decision = legacy.ClaudeMoveDecision(
                            "move", "prewall", target.home, "idle")
        decisions[pane] = decision
    return decisions

def order_claude_move_candidates(
    entries: Sequence[Dict[str, Any]], decisions: Dict[str, Any],
    panes: Dict[str, Any], now: float,
    *, number: Callable[[Any], Optional[float]],
) -> list:
    """Keep stuck and model moves first, oldest observed first, then scan order."""

    candidates = []
    for index, entry in enumerate(entries):
        pane = str(entry.get("pane") or "")
        decision = decisions.get(pane)
        if decision is None or decision.action not in ("move", "switch_model"):
            continue
        record = panes.get(pane) or {}
        first = record.get("wallFallbackFirstObserved") or {}
        ages = [value for value in (
            number(record.get("wallHitAt")), number(first.get("at")),
            number(entry.get("wallAt"))) if value is not None]
        if decision.reason == "prewall":
            idle_at = number(record.get("prewallIdleSince"))
            ages = [idle_at] if idle_at is not None else []
        candidates.append((0 if decision.kind == "stuck" or decision.action == "switch_model" else 1,
                           min(ages) if ages else now, index, entry, decision))
    candidates.sort(key=lambda item: item[:3])
    return candidates
