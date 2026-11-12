"""Claude action authorization's closed modal and predicate grammar.

The daemon retains fresh authorization and owns state persistence; guarded
Escape dispatch uses its patchable action entry point.
"""

from __future__ import annotations

import hashlib
from typing import Any, Callable, Dict, Optional, Sequence, Tuple


CLAUDE_ACTION_REQUIRED_PREDICATES = {
    "usage-limit-dialog": frozenset((
        "identity", "wall-current", "expected-modal", "modal-editor-empty",
    )),
    "same-pid-nudge-cancel-wait": frozenset((
        "same-pid-authority", "ready", "bare-prompt", "native-wait",
    )),
    "native-wait-independent-cancel": frozenset((
        "independent-resume-authority", "identity", "no-direct-children",
        "spinner-absent", "background-absent", "bare-prompt", "no-goal",
        "native-wait",
    )),
    # Leaving a wait dialog to recover on another home is safe only when the
    # original has no active child/monitor and no current background work.
    # This is intentionally stricter than accepting the local Wait choice.
    "usage-limit-dialog-independent-resume": frozenset((
        "identity", "no-direct-children", "spinner-absent",
        "background-absent", "wall-current", "expected-modal",
    )),
    "same-pid-nudge-claim": frozenset(("same-pid-authority", "ready", "bare-prompt")),
    "same-pid-nudge": frozenset(("same-pid-authority", "ready", "bare-prompt", "wait-absent")),
    "same-pid-nudge-submit": frozenset((
        "wait-absent", "same-pid-authority", "identity", "no-direct-children", "spinner-absent",
        "background-absent", "wall-current", "owned-draft",
    )),
    "nudge-claim": frozenset(("ready", "bare-prompt")),
    "nudge": frozenset(("ready", "bare-prompt")),
    "nudge-submit": frozenset((
        "identity", "no-direct-children", "spinner-absent",
        "background-absent", "wall-current", "owned-draft",
    )),
    "observe": frozenset(("identity", "no-direct-children")),
    "modal-workspace-trust": frozenset((
        "identity", "no-direct-children", "spinner-absent",
        "background-absent", "expected-modal",
    )),
    "modal-resume-picker": frozenset((
        "identity", "no-direct-children", "spinner-absent",
        "background-absent", "expected-modal",
    )),
    "modal-bypass-confirm": frozenset((
        "identity", "no-direct-children", "spinner-absent",
        "background-absent", "expected-modal",
    )),
    # Esc is the dialog's cancel: it changes no limit and spends nothing, so
    # only the exact pane/process identity and the exact dialog are required.
    "wall-spend-dialog-dismiss": frozenset(("identity", "expected-modal")),
    "wall-usage-dialog-dismiss": frozenset(("identity", "expected-modal")),
    "handoff": frozenset(("ready", "bare-prompt")),
    "handoff-submit": frozenset((
        "identity", "no-direct-children", "spinner-absent",
        "background-absent", "wall-current", "owned-draft",
    )),
    "replacement-kill": frozenset(("identity",)),
    # The September 27 user GO includes moving walled sessions with background
    # tasks; the manifest and handoff retain what the old process was running.
    "wall-cutover": frozenset(("identity", "wall-current", "spinner-absent", "editor-exact")),
    "wall-fallback-cutover": frozenset(("identity", "wall-or-walled-home")),
    # ready expands through ClaudeResumeReadiness.idle to no-direct-children
    # and background-absent, so an idle proactive move cannot preempt a gate.
    "proactive-cutover": frozenset(("identity", "ready", "bare-prompt", "editor-exact")),
    # A pane whose last turn a limit rejected, holding a one-line draft: idle
    # (no spinner, no background work) and the editor exactly the saved draft.
    "stuck-cutover": frozenset(("identity", "spinner-absent", "background-absent",
                                "editor-exact")),
    "create": frozenset(("ready", "bare-prompt", "post-dialog-structured-current")),
    "original-kill": frozenset(("ready", "bare-prompt", "post-dialog-structured-current")),
    "rename": frozenset(("identity",)),
}

def guarded_claude_modal_state(
    capture: str, readiness: Any,
    *, legacy: Any,
) -> str:
    """Classify only exact, reviewed Claude modal lines; unknowns fail closed."""
    _claude_usage_limit_dialog_match = legacy._claude_usage_limit_dialog_match
    _claude_monthly_spend_dialog_start = legacy._claude_monthly_spend_dialog_start
    CLAUDE_WALL_CAPTURE_LINES = legacy.CLAUDE_WALL_CAPTURE_LINES
    CLAUDE_ACTION_MODAL_LINES = legacy.CLAUDE_ACTION_MODAL_LINES


    if _claude_usage_limit_dialog_match(capture) is not None:
        return "usage-limit-dialog"
    if _claude_monthly_spend_dialog_start(
            capture.splitlines()[-CLAUDE_WALL_CAPTURE_LINES:]) is not None:
        return "monthly-spend-dialog"
    if readiness.spinner_absent is False or readiness.background_pending:
        return "busy"
    if readiness.prompt_present:
        return "bare-prompt" if readiness.bare_prompt else "draft"
    lines = {line.strip().casefold() for line in capture.splitlines() if line.strip()}
    for state, required in CLAUDE_ACTION_MODAL_LINES.items():
        if required <= lines or (
            state != "workspace-trust" and bool(required & lines)
        ):
            return state
    return "unknown-modal"

def guarded_claude_modal_token(
    capture: str, modal_state: str, *, legacy: Any,
) -> Tuple[str, ...]:
    """Return the exact capture bytes that recognized a reviewed modal."""
    _claude_usage_limit_dialog_match = legacy._claude_usage_limit_dialog_match
    _claude_monthly_spend_dialog_token = legacy._claude_monthly_spend_dialog_token
    CLAUDE_ACTION_MODAL_LINES = legacy.CLAUDE_ACTION_MODAL_LINES


    if modal_state == "usage-limit-dialog":
        match = _claude_usage_limit_dialog_match(capture)
        return (match.banner,) if match is not None else ()
    if modal_state == "monthly-spend-dialog":
        return _claude_monthly_spend_dialog_token(capture)
    required = CLAUDE_ACTION_MODAL_LINES.get(modal_state)
    if not required:
        return ()
    recognized = {}
    for line in capture.splitlines():
        normalized = line.strip().casefold()
        if normalized in required:
            recognized.setdefault(normalized, line)
    return tuple(recognized.get(line, "") for line in sorted(required))


def guarded_claude_wall_dialog_escape(
    hit: Dict[str, Any], pane: str, session_id: str, capture: str,
    state: Dict[str, Any], now: float, log: Any,
    inventory_source: Callable[[], Dict[str, Dict[str, Any]]],
    refuse_move: Callable[..., bool], *, kind: str, modal_state: str,
    state_key: str, token_lines: Sequence[str], counter: Optional[str], label: str,
    after_dismiss: Optional[Callable[[], bool]] = None,
    legacy: Any,
) -> bool:
    """Close one wall dialog with an authorized Esc; never choose an option.

    At most three presses per unchanged dialog. The hit is marked handled so
    the caller does not retry it this tick; the next scan reads the screen
    the dialog was covering.
    """

    # Keep all mutable daemon readers and guards patchable through subswitchd.
    number = legacy.number
    _increment_operational_counter = legacy._increment_operational_counter
    _run_authorized_claude_action = legacy._run_authorized_claude_action
    tmux_argv_send_key = legacy.tmux_argv_send_key
    _one_decision_note_legacy_refusal = legacy._one_decision_note_legacy_refusal

    hit["spendDialogHandled"] = True
    code_label = label.replace(" ", "-")
    pane_state = state.setdefault("claudePanes", {}).setdefault(pane, {})
    token = hashlib.sha256("\n".join(token_lines).encode("utf-8")).hexdigest()
    sent = pane_state.get(state_key)
    if (not isinstance(sent, dict) or sent.get("token") != token
            or now - float(number(sent.get("firstAt")) or now) > 1800):
        sent = {"token": token, "firstAt": float(now), "count": 0}
    if int(number(sent.get("count")) or 0) >= 3:
        # Esc did not close this exact dialog; stop pressing and say so.
        if not sent.get("stuckReported"):
            sent["stuckReported"] = True
            pane_state[state_key] = sent
            if counter:
                _increment_operational_counter(state, counter + "_stuck")
        return refuse_move(code_label + "-stuck")
    result, authority = _run_authorized_claude_action(
        tmux_argv_send_key(pane, "Escape"), pane, None, kind,
        expected={
            "paneId": pane, "panePid": str(hit.get("pid") or ""),
            "agentPid": str(hit.get("claudePid") or hit.get("agentPid") or ""),
            "agentStartedAt": hit.get("agentStartedAt"),
            "home": str(hit.get("home") or ""), "sessionId": session_id,
            "modalState": modal_state,
        },
        inventory_source=inventory_source,
    )
    if result is None or result[0] != 0:
        return refuse_move(code_label + "-dismiss-refused",
                           authority.reason if result is None else result[2].strip())
    sent["count"] = int(number(sent.get("count")) or 0) + 1
    pane_state[state_key] = sent
    # The deferral is this dismissal, not an incomplete cutover.
    pane_state["resumeDeferredReason"] = code_label + "-dismissed"
    pane_state["resumeDeferredSessionId"] = session_id
    _one_decision_note_legacy_refusal(pane, code_label + "-dismissed")
    if counter:
        _increment_operational_counter(state, counter + "_dismissed")
    log.write("Claude %s dismissed with Esc pane=%s uuid=%s" % (label, pane, session_id))
    return after_dismiss() if after_dismiss is not None else False


# Fresh owner authorization and the final guarded dispatch. Their daemon
# exports bind these code bodies to the patchable daemon namespace.

def _authorize_claude_action(
    pane: str, expected_wall: Optional[str], kind: str, *,
    expected: Dict[str, Any],
    inventory_source: Callable[[], Dict[str, Dict[str, Any]]],
    final_capture: bool = False,
) -> ClaudeActionAuthorization:
    """Freshly authorize one Claude mutation after all persistence/locks.

    The capture timestamp is returned to the sole dispatcher, which enforces
    the 0.5-second window.  Callers must obtain a new authorization for every
    tmux action, including text and Enter as separate actions.
    """

    empty = ClaudeResumeReadiness(
        prompt_present=False, bare_prompt=False, spinner_absent=False,
        background_pending=False, expected_wall_current=False,
        pane_pid_pinned=False, agent_pid_pinned=False,
        agent_start_pinned=False, no_direct_children=False,
        target_home_exact=False, uuid_holder_in_pane_tree=False,
        pane_alive=False,
    )
    required_identity = (
        expected.get("panePid"), expected.get("agentPid"),
        expected.get("agentStartedAt"), expected.get("home"),
        expected.get("sessionId"),
    )
    if kind != "replacement-kill" and any(
        value is None or value == "" for value in required_identity
    ):
        return ClaudeActionAuthorization(
            False, time.monotonic(), kind, "identity-incomplete",
            "required process identity is incomplete", empty,
        )
    # Inventory can be a slow procfs traversal. Obtain it before *every*
    # capture so the 0.5-second owner lease starts only after all prerequisite
    # process/receipt evidence is in hand. The final capture remains the last
    # external observation before a dispatch.
    inventory = inventory_source() or {}
    code, metadata, metadata_error = run_command(
        tmux_argv_action_metadata(pane), timeout=10,
    )
    fields = metadata.rstrip("\n").split("\t") if code == 0 else []
    if len(fields) != 5 or not fields[3].isdigit():
        return ClaudeActionAuthorization(
            False, time.monotonic(), kind, "unavailable",
            "pane identity unavailable: %s" % metadata_error.strip(), empty,
        )
    pane_id, pane_pid, _command, history_size, pane_dead = fields
    expected_pane_id = str(expected.get("paneId") or pane)
    expected_pane_pid = str(expected.get("panePid") or "")
    if pane_id != expected_pane_id or (
        expected_pane_pid and pane_pid != expected_pane_pid
    ):
        return ClaudeActionAuthorization(
            False, time.monotonic(), kind, "identity-changed",
            "pane identity changed", empty,
        )
    draft_text = str(expected.get("ownedDraft") or "")
    draft_lines = min(8192, max(CLAUDE_WALL_CAPTURE_LINES,
                                len(draft_text) // 16 + 20))
    capture_code, raw_capture, capture_error = run_command(
        tmux_argv_nudge_capture(pane, draft_lines,
                                escaped=kind == "handoff-submit"), timeout=10,
    )
    captured_at = time.monotonic()
    if capture_code != 0:
        return ClaudeActionAuthorization(
            False, captured_at, kind, "unavailable",
            "fresh capture failed: %s" % capture_error.strip(), empty,
        )
    capture = re.sub(r"\x1b\[[0-9;]*m", "", raw_capture)
    if kind in ("proactive-cutover", "wall-cutover", "wall-fallback-cutover"):
        # A move reads the editor as its draft; a dim suggestion is not one.
        capture = _claude_capture_without_suggestion(pane, capture, draft_lines)
    agent_pid = str(
        expected.get("agentPid")
        or _pane_agent_pid(pane_pid, "claude", inventory)
        or ""
    )
    readiness = _claude_resume_readiness(
        capture, pane_pid, pane_dead == "1",
        str(expected.get("home") or "") or None,
        str(expected.get("sessionId") or ""), inventory,
        agent_pid=agent_pid or None,
        expected_wall=expected_wall,
        expected_pane_pid=expected_pane_pid or pane_pid,
        expected_agent_pid=str(expected.get("agentPid") or "") or None,
        expected_agent_started_at=expected.get("agentStartedAt"),
        expected_session=str(expected.get("session") or ""),
        expected_window_id=str(expected.get("windowId") or ""),
        expected_tmux_pane=str(expected.get("paneId") or ""),
        owned_draft=str(expected.get("ownedDraft") or ""),
    )
    if (kind == "handoff-submit" and expected.get("ownedDraft")
            and _claude_owned_draft_matches(
                raw_capture, str(expected.get("ownedDraft")),
                allow_placeholder=True)):
        readiness = dataclasses.replace(
            readiness, prompt_present=True, bare_prompt=False,
        )
    if kind == "create" and expected.get("sourceExited") and (
        _claude_exited_source_admissible(
            expected, inventory, capture, str(expected.get("sessionId") or ""),
            expected_wall,
        )
        and not any(
            _inventory_claude_process_argv(holder, inventory)[1] ==
            str(Path(str(expected.get("home") or "")).expanduser().resolve())
            for holder in _live_claude_processes_with_uuid(
                str(expected.get("sessionId") or ""), None, inventory)
            if _inventory_claude_process_argv(holder, inventory) is not None
        )
    ):
        readiness = dataclasses.replace(
            readiness, prompt_present=True, bare_prompt=True,
            spinner_absent=True, background_pending=False,
            expected_wall_current=True, pane_pid_pinned=True,
            agent_pid_pinned=True, agent_start_pinned=True,
            no_direct_children=True, target_home_exact=True,
            uuid_holder_in_pane_tree=True, pane_alive=True,
        )
    if kind in ("create", "original-kill") and expected.get("replacementGraceEnabled"):
        readiness = _claude_grace_readiness(
            readiness, expected.get("replacementGraceWallAt"), time.time(),
            {"watcher": {"replacementBackgroundGraceSeconds":
                         expected.get("replacementGraceSeconds", 600)}}, capture,
        )
    if kind.startswith("same-pid-nudge") or kind == "native-wait-independent-cancel":
        # Goals and completed/passive native monitor notices are retained in
        # memory. Only the known goal footer is chrome for this non-restart
        # action. Active background work and every OS child still block it.
        goal_free = re.sub(r"(?:[ \u00a0]*·)?" + CLAUDE_TUI_GOAL_ACTIVE_CLAUSE, "", _claude_without_native_wait(capture))
        clean_walk = _claude_tui_status_walk(goal_free.splitlines()[-CLAUDE_WALL_CAPTURE_LINES:])
        readiness = dataclasses.replace(readiness,
            background_pending=clean_walk.background_pending,
            spinner_absent=clean_walk.spinner_index is None,
            prompt_present=clean_walk.prompt_index is not None,
            bare_prompt=bool(clean_walk.prompt_index is not None and PANE_IDLE_PROMPT_RE.fullmatch(clean_walk.prompt)),
        )
        if kind.startswith("same-pid-nudge"):
            model = _claude_footer_model(capture)
            if not model or model != expected.get("samePidModel"):
                readiness = dataclasses.replace(readiness, target_home_exact=False)
        if (expected.get("recoveryOperation") == "compact"
                and _claude_failed_compact_match(
                    capture, expected.get("wallSignatures") or DEFAULT_CLAUDE_WALL_SIGNATURES,
                    owned_draft=str(expected.get("ownedDraft") or ""),
                ) is None):
            readiness = dataclasses.replace(readiness, expected_wall_current=False)
    modal_state = _claude_action_modal_state(capture, readiness)
    modal_token = _claude_action_modal_token(capture, modal_state)
    identity_ready = bool(
        readiness.pane_pid_pinned
        and readiness.agent_pid_pinned
        and readiness.agent_start_pinned
        and readiness.target_home_exact
        and readiness.uuid_holder_in_pane_tree
        and readiness.pane_alive
    )
    expected_modal = str(expected.get("modalState") or "")
    expected_draft = str(expected.get("ownedDraft") or "")
    owned_draft_payload = _claude_owned_draft_payload(capture, expected_draft)
    owned_draft_matches = _claude_owned_draft_matches(
        raw_capture, expected_draft, allow_placeholder=kind == "handoff-submit")
    modal_match = _claude_usage_limit_dialog_match(capture)
    modal_lines = capture.splitlines()[-CLAUDE_WALL_CAPTURE_LINES:]
    modal_editor_empty = bool(modal_match is not None and not any(
        re.match(r"^\s*❯", line) and not PANE_IDLE_PROMPT_RE.fullmatch(line.lstrip())
        for line in modal_lines[modal_match.banner_index:]
        if not claude_usage_limit_dialog_options(line)
    ))
    post_dialog_current = True
    if expected.get("postDialogStructuredRecovery"):
        current = _load_json_object_strict(STATE_PATH)
        post_dialog_current = bool(
            current is not None
            and _claude_post_dialog_structured_recovery_current(
                dict(expected.get("postDialogStructuredHit") or {}),
                merge_state(current), time.time(),
            )
        )
    elif expected.get("structuredIdleRecovery"):
        current = _load_json_object_strict(STATE_PATH)
        post_dialog_current = bool(
            current is not None
            and _claude_structured_idle_recovery_current(
                dict(expected.get("structuredIdleHit") or {}), capture,
                merge_state(current), time.time(),
            )
        )
    elif expected.get("cancelledWaitRecovery"):
        current = _load_json_object_strict(STATE_PATH)
        post_dialog_current = bool(
            current is not None
            and _claude_cancelled_wait_recovery_current(
                dict(expected.get("cancelledWaitHit") or {}), capture,
                merge_state(current),
            )
        )
    predicate_values = {
        "wait-absent": not _claude_usage_limit_waiting(capture),
        "native-wait": _claude_usage_limit_waiting(capture),
        "modal-editor-empty": modal_editor_empty,
        "same-pid-authority": bool(
            not kind.startswith("same-pid-nudge") or (
                callable(expected.get("allocationAuthorize"))
                and expected["allocationAuthorize"]()
            )
        ),
        "independent-resume-authority": bool(
            kind != "native-wait-independent-cancel" or (
                callable(expected.get("allocationAuthorize"))
                and expected["allocationAuthorize"]()
            )
        ),
        "identity": identity_ready,
        "ready": readiness.ready,
        "bare-prompt": modal_state == "bare-prompt",
        "no-direct-children": readiness.no_direct_children,
        "spinner-absent": readiness.spinner_absent,
        "background-absent": not readiness.background_pending,
        "no-goal": re.search(CLAUDE_TUI_GOAL_ACTIVE_CLAUSE, capture) is None,
        "wall-current": readiness.expected_wall_current,
        "wall-or-walled-home": bool(
            _claude_wall_match(
                capture, expected.get("wallSignatures") or
                DEFAULT_CLAUDE_WALL_SIGNATURES) is not None
            or (callable(expected.get("wallLatchCurrent"))
                and expected["wallLatchCurrent"](capture))
        ),
        "owned-draft": bool(
            modal_state == "draft"
            and owned_draft_matches
        ),
        "editor-exact": _claude_inplace_draft(capture) == expected.get("cutoverDraft"),
        "expected-modal": modal_state == expected_modal,
        "post-dialog-structured-current": post_dialog_current,
    }
    required = CLAUDE_ACTION_REQUIRED_PREDICATES.get(kind)
    authorized = bool(
        required is not None
        and all(predicate_values[predicate] for predicate in required)
    )
    if authorized:
        reason = ""
    elif required is None:
        reason = "owner refused unknown action kind=%s" % kind
    else:
        failed = sorted(
            predicate for predicate in required
            if not predicate_values[predicate]
        )
        reason = "owner refused state=%s predicates=%s" % (
            modal_state, ",".join(failed),
        )
    return ClaudeActionAuthorization(
        authorized, captured_at, kind, modal_state, reason, readiness,
        capture=capture, pane_pid=pane_pid, agent_pid=agent_pid,
        inventory=inventory, history_size=int(history_size),
        owned_draft_payload=owned_draft_payload, modal_token=modal_token,
    )

def _claude_action_state(
    item: ClaudeActionAuthorization, expected: Dict[str, Any],
    signatures: Tuple[Tuple[str, ...], ...],
) -> Tuple[Any, ...]:
    """The immutable, capture-derived state compared by the dispatcher."""

    inventory = item.inventory or {}
    if item.kind == "wall-fallback-cutover":
        return (
            item.pane_pid, item.agent_pid,
            _inventory_process_start_time(item.agent_pid, inventory),
            item.readiness.target_home_exact,
            item.readiness.uuid_holder_in_pane_tree,
            item.readiness.pane_alive,
            bool(_claude_wall_match(
                item.capture, expected.get("wallSignatures") or
                DEFAULT_CLAUDE_WALL_SIGNATURES)
                 or (callable(expected.get("wallLatchCurrent"))
                     and expected["wallLatchCurrent"](item.capture))),
        )
    return (
        item.modal_state,
        item.modal_token,
        item.pane_pid,
        item.agent_pid,
        _inventory_process_start_time(item.agent_pid, inventory),
        tuple(sorted(item.readiness.fields().items())),
        item.owned_draft_payload,
        claude_limit_fingerprint(item.capture, item.history_size, 0.0, signatures),
    )

def _run_authorized_claude_action(
    arguments: Sequence[str], pane: str, expected_wall: Optional[str], kind: str,
    *, expected: Dict[str, Any],
    inventory_source: Callable[[], Dict[str, Dict[str, Any]]],
    before_dispatch: Optional[Callable[[ClaudeActionAuthorization], str]] = None,
) -> Tuple[Optional[Tuple[int, str, str]], ClaudeActionAuthorization]:
    """Dispatch only after matching pre-check and final owner captures."""

    allocation_authorize = expected.get("allocationAuthorize")
    allocation_lock = None
    # Allocation migrations provide an explicitly lock-aware guard. Keep its
    # final authority check and the resulting tmux action in one lock domain.
    if callable(allocation_authorize) and getattr(
        allocation_authorize, "_allocation_control_lock", False,
    ):
        allocation_lock = acquire_control_lock()
    try:
        allocation_allowed = (
            allocation_authorize(allocation_lock)
            if allocation_lock is not None else
            allocation_authorize() if callable(allocation_authorize) else True
        )
        precheck = _authorize_claude_action(
            pane, expected_wall, kind, expected=expected,
            inventory_source=inventory_source,
        )
        if not allocation_allowed:
            return None, dataclasses.replace(precheck, authorized=False,
                                             reason="allocation generation/authority changed")
        if not precheck.authorized:
            return None, precheck
        authorization = _authorize_claude_action(
            pane, expected_wall, kind, expected=expected,
            inventory_source=inventory_source, final_capture=True,
        )
        signatures = DEFAULT_CLAUDE_WALL_SIGNATURES + (
            (str(expected_wall),) if expected_wall else ()
        )

        if _claude_action_state(authorization, expected, signatures) != _claude_action_state(
            precheck, expected, signatures,
        ):
            authorization = dataclasses.replace(
                authorization, authorized=False,
                reason="%s_aborted_state_changed" % kind,
            )
            return None, authorization
        if callable(allocation_authorize) and not (
            allocation_authorize(allocation_lock)
            if allocation_lock is not None else allocation_authorize()
        ):
            return None, dataclasses.replace(authorization, authorized=False,
                                             reason="allocation changed before dispatch")
        if authorization.authorized and before_dispatch is not None:
            refusal = before_dispatch(authorization)
            if refusal:
                return None, dataclasses.replace(
                    authorization, authorized=False, reason=refusal)
        elapsed = time.monotonic() - authorization.captured_at
        if (
            not authorization.authorized
            or elapsed < 0.0
            or elapsed > ACTION_FINAL_WINDOW_SECONDS
        ):
            if authorization.authorized:
                authorization = dataclasses.replace(
                    authorization, authorized=False,
                    reason="final authorization window expired",
                )
            return None, authorization
        return run_command(arguments, timeout=10), authorization
    finally:
        if allocation_lock is not None:
            release_control_lock(allocation_lock)

# Guarded Claude dispatch, launch and handoff helpers.

def _claude_prompt_and_message(
    pane: str, log: Log, *, reservation: Dict[str, Any],
    state: Dict[str, Any],
    inventory_source: Callable[[], Dict[str, Dict[str, Any]]],
) -> bool:
    """Handle exact safe modals, then hand off with per-key authorization."""

    # The durable pre-submit boundary consumes this continuation even if the
    # process dies between Enter and recording its result. The observer, not a
    # second submission, decides whether it worked.
    if reservation.get("handoffStatus") == "abandoned" or reservation.get("handoffAbandonedAt"):
        return False
    if reservation.get("handoffStatus") in ("submitting", "sent"):
        return True
    if reservation.get("handoffStatus") == "text-prepared":
        return False  # Preserve an interrupted owned draft for reconciliation.
    proof = reservation.get("progressObservation")
    if isinstance(proof, dict) and reservation.get("handoffStatus") in (None, "text-written"):
        try:
            age = time.time() - float(proof["startedAt"])
            deadline = _resume_ready_timeout({
                "resumeReadyTimeoutSeconds": reservation.get("readyTimeoutSeconds"),
            })
            with Path(proof["transcriptPath"]).open("rb") as transcript:
                stat = os.fstat(transcript.fileno())
                offset = int(proof["offset"])
                unchanged = ((stat.st_dev, stat.st_ino) == (proof["device"], proof["inode"])
                             and 0 <= stat.st_size - offset <= 128 * 1024)
                if unchanged and stat.st_size > offset:
                    transcript.seek(offset)
                    appended = transcript.read(128 * 1024 + 1)
                    # The old CLI flushes these exact session bookkeeping rows
                    # during cutover. They are not a new user/assistant turn.
                    unchanged = len(appended) <= 128 * 1024 and appended.endswith(b"\n")
                    for line in appended.split(b"\n")[:-1] if unchanged else ():
                        row = json.loads(line)
                        if (not isinstance(row, dict)
                                or row.get("sessionId") != reservation.get("sessionId")
                                or row.get("type") not in (
                                    "last-prompt", "bridge-session", "cost-state",
                                    "artifact-autoreact-ledger", "artifact-comment-monitor",
                                )):
                            unchanged = False
                            break
        except (OSError, KeyError, TypeError, ValueError):
            unchanged, age, deadline = False, -1, 0
            # An unreadable checkpoint is unknown, not proof that the
            # checkpoint moved: keep retrying instead of abandoning.
            log.write("Claude handoff deferred pane=%s: checkpoint unreadable" % pane, "WARN")
            return False
        # A text-written handoff has an exact owned-draft check at Enter.
        # The readiness deadline only bounds preparation of a new message;
        # retries of that already-written draft may outlive it.
        if not unchanged or (not (reservation.get("kind") == "pane" and
                                  reservation.get("handoffStatus") == "text-written")
                             and not 0 <= age <= deadline):
            reason = "transcript-changed" if not unchanged else "preparation-deadline-expired"
            reservation["handoffAbandonedReason"] = reason
            reservation["handoffAbandonedAt"] = time.time()
            if reservation.get("handoffStatus") != "text-written":
                reservation["handoffStatus"] = "abandoned"
            reservation.pop("handoffPending", None)
            _persist_claude_replacement_reservations(state, None)
            log.write("Claude handoff abandoned pane=%s reason=%s" % (pane, reason), "WARN")
            return False
    expected = {
        "paneId": pane,
        "panePid": str(reservation.get("replacementPanePid") or ""),
        "agentPid": str(reservation.get("replacementAgentPid") or ""),
        "agentStartedAt": reservation.get("replacementAgentStartedAt"),
        "home": str(reservation.get("targetHome") or ""),
        "sessionId": str(reservation.get("sessionId") or ""),
    }
    if reservation.get("handoffStatus") == "text-written":
        return _submit_claude_handoff(pane, log, reservation, state, expected, inventory_source)
    modal_keys = {
        "workspace-trust": ("Enter",),
        "resume-picker": ("Down", "Enter"),
        "bypass-confirm": ("Down", "Enter"),
    }
    handled = set()
    for attempt in range(20):
        observation = _authorize_claude_action(
            pane, None, "observe", expected=expected,
            inventory_source=inventory_source,
        )
        modal_state = observation.modal_state
        if not observation.authorized:
            _increment_operational_counter(state, "handoff_aborted_stale")
            log.write(
                "Claude handoff observation refused pane=%s state=%s: %s"
                % (pane, modal_state, observation.reason),
                "WARN",
            )
            return False
        if modal_state == "bare-prompt" and observation.readiness.ready:
            break
        if modal_state in ("busy", "draft", "unknown-modal", "unavailable",
                           "monthly-spend-dialog"):
            _increment_operational_counter(state, "handoff_aborted_stale")
            log.write(
                "Claude handoff refused pane=%s state=%s: %s"
                % (pane, modal_state, observation.reason),
                "WARN",
            )
            return False
        if modal_state in modal_keys and modal_state not in handled:
            for key in modal_keys[modal_state]:
                modal_expected = dict(expected, modalState=modal_state)
                result, authorization = _run_authorized_claude_action(
                    tmux_argv_send_key(pane, key),
                    pane, None, "modal-%s" % modal_state,
                    expected=modal_expected,
                    inventory_source=inventory_source,
                )
                if result is None or result[0] != 0:
                    _increment_operational_counter(state, "modal_aborted_stale")
                    log.write(
                        "Claude modal action refused pane=%s state=%s: %s"
                        % (pane, modal_state, authorization.reason),
                        "WARN",
                    )
                    return False
            handled.add(modal_state)
            log.write("Claude auto-resume answered modal=%s" % modal_state)
        if attempt < 19:
            time.sleep(0.5)
    else:
        _increment_operational_counter(state, "handoff_aborted_stale")
        return False
    if not _prepare_claude_replacement_progress(reservation, time.time()):
        log.write("Claude handoff deferred: exact transcript checkpoint unavailable", "WARN")
        return False
    reservation["handoffStatus"] = "text-prepared"
    _persist_claude_replacement_reservations(state, None)
    handoff_message = str(reservation.get("handoffMessage") or "") or _claude_rearm_handoff(
        reservation.get("rearmManifest") or [])
    text_result, text_authorization = _run_authorized_claude_action(
        tmux_argv_nudge_text(pane, handoff_message),
        pane, None, "handoff", expected=expected,
        inventory_source=inventory_source,
    )
    if text_result is None or text_result[0] != 0:
        if text_result is None:
            reservation.pop("handoffStatus", None)
            _persist_claude_replacement_reservations(state, None)
        _increment_operational_counter(state, "handoff_aborted_stale")
        log.write(
            "Claude handoff text refused pane=%s: %s"
            % (pane, text_authorization.reason), "WARN",
        )
        return False
    return _submit_claude_handoff(pane, log, reservation, state, expected, inventory_source)

def _submit_claude_handoff(pane, log, reservation, state, expected, inventory_source):
    """A known-unsent Enter may retry only against the exact still-owned draft."""
    message = (str(reservation.get("handoffMessage") or "")
               or _claude_rearm_handoff(reservation.get("rearmManifest") or []))
    inplace = str(reservation.get("status") or "").startswith("inplace-")
    if inplace:
        attempts = int(reservation.get("handoffResubmitAttempts") or 0)
        if reservation.get("handoffLastEnterAt"):
            box = _claude_handoff_box_state(pane, message)
            if box == "empty":
                return _finish_claude_handoff_sent(log, reservation, state)
            if (box != "owned" or attempts >= 3
                    or time.time() - float(reservation["handoffLastEnterAt"]) < 5):
                return False
        elif attempts >= 3:
            return False
    reservation["handoffStatus"] = "submitting"
    reservation["handoffDispatchedAt"] = time.time()
    _persist_claude_replacement_reservations(state, None)
    submit_result, submit_authorization = _run_authorized_claude_action(
        tmux_argv_nudge_enter(pane),
        pane, None, "handoff-submit",
        expected=dict(expected, ownedDraft=message),
        inventory_source=inventory_source,
    )
    if submit_result is None or submit_result[0] != 0:
        if submit_result is None:
            reservation["handoffStatus"] = "text-written"
            _persist_claude_replacement_reservations(state, None)
        _increment_operational_counter(state, "handoff_aborted_stale")
        log.write(
            "Claude handoff submit refused pane=%s: %s"
            % (pane, submit_authorization.reason), "WARN",
        )
        return False
    if inplace:
        if reservation.get("handoffLastEnterAt"):
            reservation["handoffResubmitAttempts"] = attempts + 1
            _increment_operational_counter(state, "handoff_resubmits")
            log.write("Claude handoff Enter resubmit pane=%s attempt=%d/3" %
                      (pane, attempts + 1), "WARN")
        reservation["handoffLastEnterAt"] = time.time()
        _persist_claude_replacement_reservations(state, None)
        time.sleep(0.5)  # Let Claude consume Enter before inspecting its editor.
        box = _claude_handoff_box_state(pane, message)
        if box != "empty":
            reservation["handoffStatus"] = "text-written"
            if int(reservation.get("handoffResubmitAttempts") or 0) >= 3:
                reservation["status"] = "inplace-handoff-deferred"
                reservation["handoffDeferredAt"] = time.time()
                log.write("Claude in-place handoff deferred pane=%s; Enter retries exhausted" %
                          pane, "WARN")
            _persist_claude_replacement_reservations(state, None)
            return False
    return _finish_claude_handoff_sent(log, reservation, state)

def _finish_claude_handoff_sent(log, reservation, state):
    reservation["handoffStatus"] = "sent"
    if reservation.get("rearmManifest") and not reservation.get("rearmExpectedCounted"):
        reservation["rearmStartedAt"] = time.time()
        proof = reservation.get("progressObservation") or {}
        reservation["rearmOffset"] = int(proof.get("offset") or 0)
        reservation["rearmExpectedCounted"] = True
        _increment_operational_counter(
            state, "replacement_rearm_expected", len(reservation["rearmManifest"]),
        )
    _persist_claude_replacement_reservations(state, None)
    log.write("Claude auto-resume sent handoff message; progress unconfirmed")
    return True

def _claude_handoff_box_state(pane: str, message: str) -> str:
    """Read the real styled editor after Enter; unknown or changed is never ours."""
    lines = min(8192, max(CLAUDE_WALL_CAPTURE_LINES, len(message) // 16 + 20))
    code, raw, _ = run_command(tmux_argv_nudge_capture(pane, lines, escaped=True),
                               timeout=10)
    if code != 0:
        return "unknown"
    if _claude_owned_draft_matches(raw, message, allow_placeholder=True):
        return "owned"
    plain = re.sub(r"\x1b\[[0-9;]*m", "", raw)
    return "empty" if _claude_inplace_draft(plain) == "" else "other"

def _claude_launch_binary(command: str) -> str:
    """The executable an in-place `env VAR=... <binary> ...` command runs."""

    try:
        tokens = shlex.split(command)
    except ValueError:
        return ""
    if tokens and tokens[0] == "env":
        tokens = tokens[1:]
    while tokens and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", tokens[0]):
        tokens = tokens[1:]
    return tokens[0] if tokens else ""

def _claude_launch_binary_ready(command: str, pane: str, log: Log) -> bool:
    """Wait (bounded) for the launch binary; an npm update briefly removes it."""

    binary = _claude_launch_binary(command)
    deadline = time.monotonic() + CLAUDE_LAUNCH_BINARY_WAIT_SECONDS
    waited = False

    def usable() -> bool:
        try:
            return (os.path.isfile(binary) and os.access(binary, os.X_OK)
                    and os.stat(binary).st_size >= CLAUDE_LAUNCH_BINARY_MIN_BYTES)
        except OSError:
            return False

    while True:
        if binary and usable():
            if waited:
                log.write("Claude in-place launch binary returned pane=%s binary=%s"
                          % (pane, binary))
            return True
        if not binary or time.monotonic() >= deadline:
            log.write("Claude in-place launch deferred pane=%s: binary %s is not "
                      "an executable launcher of at least %d bytes"
                      % (pane, binary or "unknown", CLAUDE_LAUNCH_BINARY_MIN_BYTES), "WARN")
            return False
        waited = True
        time.sleep(1.0)

def _claude_recovery_argv(
    info, session_id, capture, source_home, target_home, *,
    allow_bare_resume_picker=False,
    default_model_if_unknown=False,
    fallback=False, last_footer=None, agent_pid="", agent_started_at=None,
):
    """Preserve launch options, pin current UI choices over stale launch flags."""
    last_footer = last_footer if isinstance(last_footer, dict) else {}
    same_footer_holder = bool(fallback and _claude_last_footer_matches_holder(
        last_footer, agent_pid, agent_started_at))
    model = _claude_footer_model(capture)
    if (_claude_footer_model_unrecognized(capture) or
            _claude_current_footer(capture) and not model and not default_model_if_unknown):
        return None
    if not model:
        if same_footer_holder:
            model = last_footer.get("lastFooterModel")
            if not model:
                return None
    if not model:
        argv = info[0] if info and info[0] else ()
        model = next((argv[i + 1] if arg == "--model" else arg.split("=", 1)[1]
                      for i, arg in enumerate(argv)
                      if (arg == "--model" and i + 1 < len(argv))
                      or arg.startswith("--model=")), None)
    if not model:
        model = _claude_last_transcript_model(source_home, session_id)
    args = _linux_allocation_resume_argv(
        info, session_id, model or ("claude-opus-5-5" if default_model_if_unknown else None),
        allow_trailing_prompt=True,
        allow_bare_resume_picker=allow_bare_resume_picker,
    )
    if args is None:
        return None
    permission = _claude_footer_permission_mode(capture)
    if not permission and fallback and not _claude_current_footer(capture):
        permission = _claude_hidden_footer_permission(
            last_footer, info, agent_pid, agent_started_at)
    # Strict recovery still requires a currently visible permission footer.
    if not permission:
        return None
    if not _claude_permission_settings_match(source_home, target_home):
        return None
    overrides = {}
    if model:
        overrides["--model"] = model
    if permission:
        overrides["--permission-mode"] = permission
    result = []
    i = 0
    while i < len(args):
        arg = args[i]
        if arg in overrides:
            i += 2
        elif any(arg.startswith(option + "=") for option in overrides):
            i += 1
        elif permission and arg == "--dangerously-skip-permissions":
            i += 1
        else:
            result.append(arg); i += 1
    for option, value in overrides.items():
        result.extend([option, value])
    return result

def _claude_restore_inplace_draft(
    reservation: Dict[str, Any], state: Dict[str, Any], log: Log,
    inventory_source: Callable[[], Dict[str, Dict[str, Any]]],
    pane: str, session_id: str, target_home: str,
) -> bool:
    """Restore an unsent draft only after the resumed handoff is idle."""
    def defer_draft(reason: str) -> bool:
        # The session answers its handoff first; the draft goes back into
        # an idle editor afterwards, which can take far longer than the
        # old 3 minutes (drill %4054).
        if (time.time() - float(reservation.get("completedAt") or time.time())
                < CLAUDE_DRAFT_RESTORE_WINDOW_SECONDS):
            return False
        reservation["status"] = "inplace-draft-deferred"
        reservation["draftStatus"] = reason
        log.write("Claude in-place draft restoration deferred pane=%s: %s" %
                  (pane, reason), "WARN")
        _persist_claude_replacement_reservations(state, None)
        return False

    draft = str(reservation.get("inplaceDraft") or "")
    if not draft:
        reservation["status"] = "inplace-completed"
        _persist_claude_replacement_reservations(state, None)
        return True
    if reservation.get("inplaceDraftStatus") == "dispatching":
        code, capture, _ = run_command(
            tmux_argv_nudge_capture(pane, CLAUDE_WALL_CAPTURE_LINES), timeout=10)
        if code != 0:
            return defer_draft("capture-unavailable")
        if _claude_owned_draft_matches(capture, draft):
            reservation["status"] = "inplace-completed"
            reservation["draftRestoredAt"] = time.time()
            _persist_claude_replacement_reservations(state, None)
            return True
        observed_draft = _claude_inplace_draft(capture)
        if observed_draft is None:
            return defer_draft("editor-unreadable")
        if observed_draft != "":
            reservation["status"] = "inplace-completed-with-note"
            reservation["draftStatus"] = "changed-by-user"
            _persist_claude_replacement_reservations(state, None)
            return True  # A changed editor belongs to the user.
    code, pane_status, _ = run_command(tmux_argv_codex_resume_status(pane), timeout=10)
    fields = pane_status.strip().split("\t")
    if code != 0 or len(fields) != 3 or fields[0] != pane or fields[2] != "0":
        return defer_draft("pane-unavailable")
    expected = {
        "paneId": pane, "panePid": str(reservation.get("replacementPanePid") or ""),
        "agentPid": str(reservation.get("replacementAgentPid") or ""),
        "agentStartedAt": reservation.get("replacementAgentStartedAt"),
        "home": target_home, "sessionId": session_id,
    }
    reservation["inplaceDraftStatus"] = "dispatching"
    _persist_claude_replacement_reservations(state, None)
    result, authority = _run_authorized_claude_action(
        tmux_argv_nudge_text(pane, draft), pane, None, "handoff",
        expected=expected, inventory_source=inventory_source,
    )
    if result is None or result[0] != 0:
        log.write("Claude in-place draft pending pane=%s: %s" %
                  (pane, authority.reason), "WARN")
        return defer_draft("authorization-unavailable")
    reservation["status"] = "inplace-completed"
    reservation["draftRestoredAt"] = time.time()
    _persist_claude_replacement_reservations(state, None)
    return True

# Journaled in-place cutover and exact source fallback.

def _claude_pane_dead(pane: str) -> bool:
    code, value, _ = run_command(tmux_argv_codex_resume_status(pane), timeout=10)
    fields = value.strip().split("\t")
    return code == 0 and len(fields) == 3 and fields[0] == pane and fields[2] == "1"

def _claude_inplace_relaunch_dead_target(
    reservation: Dict[str, Any], state: Dict[str, Any], log: Log,
    inventory_source: Callable[[], Dict[str, Dict[str, Any]]], reason: str,
) -> Tuple[bool, str]:
    """Relaunch the target once when its launch died (exit 127, crash at start).

    The pane is dead and no process holds the UUID, so this second launch
    cannot replay a live session. Waits for the launcher right before it.
    """

    pane = str(reservation.get("originalPaneId") or "")
    session_id = str(reservation.get("sessionId") or "")
    target_home = str(reservation.get("targetHome") or "")
    command = str(reservation.get("inplaceCommand") or "")
    if (reservation.get("launchRetriedAt") or not command or not _claude_pane_dead(pane)
            or _live_claude_processes_with_uuid(session_id, None, inventory_source())):
        return False, reason
    log.write("Claude in-place target launch died pane=%s uuid=%s: %s; "
              "retrying the launch once" % (pane, session_id, reason), "ERROR")
    reservation["launchRetriedAt"] = time.time()
    verified = False
    if _claude_launch_binary_ready(command, pane, log):
        _persist_claude_replacement_reservations(state, None)
        argv = tmux_argv_inplace_respawn(pane, str(reservation.get("inplaceCwd") or ""), command)
        # stable-object-mutation: exact dead pane and UUID absence were proved above; one retry only.
        code, _, error = run_command(argv, timeout=10)
        if code == 0:
            verified, reason = _verify_claude_replacement(
                pane, session_id, target_home, inventory_source, log,
                timeout_seconds=90, reservation=reservation,
            )
        else:
            reason = "retry-launch rc=%s: %s" % (code, error.strip()[:200])
    else:
        _persist_claude_replacement_reservations(state, None)
    if not verified:
        log.write("Claude in-place target launch failed twice pane=%s uuid=%s: %s; "
                  "the dead-pane fallback restores the source session"
                  % (pane, session_id, reason), "ERROR")
    return verified, reason

def _claude_inplace_placeholder(reservation: Dict[str, Any]) -> bool:
    """Prove the pane still contains this attempt's temporary process."""

    pane = str(reservation.get("originalPaneId") or "")
    code, value, _ = run_command(tmux_argv_codex_resume_status(pane), timeout=10)
    fields = value.strip().split("\t")
    if code != 0 or len(fields) != 3 or fields[0] != pane or fields[2] != "0":
        return False
    try:
        cmdline = (CLAUDE_PROC_ROOT / fields[1] / "cmdline").read_bytes()
    except OSError:
        return False
    return (str(reservation.get("inplaceMarker") or "").encode() in
            cmdline.split(b"\0"))

def _claude_inplace_source_fallback(
    reservation: Dict[str, Any], state: Dict[str, Any], log: Log,
    inventory_source: Callable[[], Dict[str, Dict[str, Any]]],
) -> bool:
    """Restore the original walled session if a selected peer ceases to qualify."""

    hit = reservation.get("inplaceSourceHit") or {}
    session_id = str(reservation.get("sessionId") or "")
    pane = str(reservation.get("originalPaneId") or "")
    command = str(reservation.get("inplaceFallbackCommand") or "")
    inventory = inventory_source()
    if (not command or not isinstance(hit, dict) or
            not _claude_source_process_exited(hit, inventory) or
            _live_claude_processes_with_uuid(session_id,
                str(hit.get("jsonlPath") or "") or None, inventory) or
            not _claude_inplace_placeholder(reservation)):
        return False
    attempts = int(reservation.get("fallbackAttempts") or 0)
    if attempts >= 3:
        reservation["status"] = "inplace-fallback-failed"
        log.write("Claude in-place source fallback exhausted pane=%s" % pane, "ERROR")
        _persist_claude_replacement_reservations(state, None)
        return False
    if not _claude_launch_binary_ready(command, pane, log):
        return False
    reservation["fallbackAttempts"] = attempts + 1
    reservation["status"] = "inplace-fallback-dispatched"
    _persist_claude_replacement_reservations(state, None)
    argv = tmux_argv_inplace_respawn(pane, str(reservation.get("inplaceCwd") or ""), command)
    # stable-object-mutation: exact nonce placeholder and source PID exit were proved above.
    code, _, error = run_command(argv, timeout=10)
    if code != 0:
        reservation["fallbackError"] = error.strip()[:200]
        _persist_claude_replacement_reservations(state, None)
        return False
    reservation["fallbackAt"] = time.time()
    log.write("Claude in-place peer invalid; source home restored pane=%s uuid=%s" %
              (pane, session_id), "WARN")
    _persist_claude_replacement_reservations(state, None)
    return True

def _claude_inplace_dead_pane_fallback(
    reservation: Dict[str, Any], state: Dict[str, Any], log: Log,
    inventory_source: Callable[[], Dict[str, Dict[str, Any]]],
) -> bool:
    """Recover an exact dead pane after a target launch transport failure."""

    hit = reservation.get("inplaceSourceHit") or {}
    pane = str(reservation.get("originalPaneId") or "")
    session_id = str(reservation.get("sessionId") or "")
    command = str(reservation.get("inplaceFallbackCommand") or "")
    inventory = inventory_source()
    if (not isinstance(hit, dict) or not command or
            not _claude_source_process_exited(hit, inventory) or
            _live_claude_processes_with_uuid(session_id,
                str(hit.get("jsonlPath") or "") or None, inventory)):
        return False
    code, pane_status, _ = run_command(tmux_argv_codex_resume_status(pane), timeout=10)
    fields = pane_status.strip().split("\t")
    if code != 0 or len(fields) != 3 or fields[0] != pane or fields[2] != "1":
        return False
    attempts = int(reservation.get("fallbackAttempts") or 0)
    if attempts >= 3:
        reservation["status"] = "inplace-fallback-failed"
        log.write("Claude in-place dead-pane fallback exhausted pane=%s" % pane, "ERROR")
        _persist_claude_replacement_reservations(state, None)
        return False
    if not _claude_launch_binary_ready(command, pane, log):
        return False
    reservation["fallbackAttempts"] = attempts + 1
    reservation["status"] = "inplace-fallback-dispatched"
    _persist_claude_replacement_reservations(state, None)
    argv = tmux_argv_inplace_respawn(pane, str(reservation.get("inplaceCwd") or ""), command)
    # stable-object-mutation: exact dead pane, source PID exit and UUID absence were proved above.
    code, _, error = run_command(argv, timeout=10)
    if code != 0:
        reservation["fallbackError"] = error.strip()[:200]
        _persist_claude_replacement_reservations(state, None)
        return False
    reservation["fallbackAt"] = time.time()
    log.write("Claude in-place target launch failed; source home restored pane=%s uuid=%s" %
              (pane, session_id), "WARN")
    _persist_claude_replacement_reservations(state, None)
    return True

def _finish_claude_inplace_move(
    reservation: Dict[str, Any], state: Dict[str, Any], log: Log,
    inventory_source: Callable[[], Dict[str, Dict[str, Any]]],
) -> bool:
    """Finish a journaled, source-first wall move on its exact original pane."""

    status = str(reservation.get("status") or "")
    if status not in ("inplace-source-exit-pending", "inplace-draft-pending"):
        return False
    hit = reservation.get("inplaceSourceHit")
    if not isinstance(hit, dict):
        return False
    pane = str(reservation.get("originalPaneId") or "")
    session_id = str(reservation.get("sessionId") or "")
    target_home = str(reservation.get("targetHome") or "")
    if not CLAUDE_UUID_RE.fullmatch(session_id) or not target_home:
        return False
    if status == "inplace-draft-pending":
        return _claude_restore_inplace_draft(
            reservation, state, log, inventory_source,
            pane, session_id, target_home,
        )

    inventory = inventory_source()
    if not isinstance(inventory, dict) or not _claude_source_process_exited(hit, inventory):
        return False
    if _live_claude_processes_with_uuid(
            session_id, str(hit.get("jsonlPath") or "") or None, inventory):
        return False
    if not _claude_inplace_placeholder(reservation):
        log.write("Claude in-place transfer pending pane=%s: placeholder ownership changed"
                  % pane, "WARN")
        return False
    current_config = _load_json_object_strict(CONFIG_PATH)
    current_watcher = (current_config or {}).get("watcher") or {}
    one_mode_ready = bool(reservation.get("oneDecisionEnforced") and
                          current_watcher.get("oneDecisionMode") == "enforce")
    if not isinstance(current_config, dict) or not current_config.get("enforce") or \
            (not one_mode_ready if reservation.get("oneDecisionEnforced")
             else _resume_mode(current_config) != "enforce"):
        _claude_inplace_source_fallback(reservation, state, log, inventory_source)
        return False
    target_latch = _claude_home_wall_latch(state, target_home, time.time())
    if target_latch is not None and not (
            claude_wall_kind(target_latch.get("wallKind")) == "fable"
            and allocation_model_key(reservation.get("expectedModel")) != "fable"):
        _claude_inplace_source_fallback(reservation, state, log, inventory_source)
        return False
    binding = (state.get("claudeLaneBindings") or {}).get(target_home) or {}
    digest = str(binding.get("digest") or "")
    token_digest = str(binding.get("accessTokenDigest") or "")
    if (not digest or digest != str(reservation.get("targetDigest") or "") or
            not re.fullmatch(r"[0-9a-f]{64}", token_digest) or
            _claude_home_access_token_digest({"homes": [target_home]}, "1") != token_digest):
        _claude_inplace_source_fallback(reservation, state, log, inventory_source)
        return False
    if not _claude_resume_history_ready(
            dict(hit, resumeInventory=inventory), target_home, state, materialize=True):
        log.write("Claude in-place transfer pending pane=%s: exact history unavailable"
                  % pane, "WARN")
        if time.time() - float(reservation.get("reservedAt") or time.time()) > 60:
            _claude_inplace_source_fallback(reservation, state, log, inventory_source)
        return False
    if not _claude_inplace_placeholder(reservation):
        return False
    command = str(reservation.get("inplaceCommand") or "")
    if not command:
        return False
    if not _claude_launch_binary_ready(command, pane, log):
        # The placeholder still holds the pane; a later reconcile retries.
        return False
    # This write is the no-replay boundary. After an uncertain tmux reply the
    # exact pane/UUID owner must be inspected; never dispatch a second launch.
    reservation["status"] = "inplace-launch-dispatched"
    reservation["launchDispatchedAt"] = time.time()
    _persist_claude_replacement_reservations(state, None)
    argv = tmux_argv_inplace_respawn(pane, str(reservation.get("inplaceCwd") or ""), command)
    # stable-object-mutation: exact nonce placeholder and source PID exit were proved above.
    code, _, error = run_command(argv, timeout=10)
    if code != 0:
        reservation["launchError"] = error.strip()[:200]
        _persist_claude_replacement_reservations(state, None)
        return False
    verified, reason = _verify_claude_replacement(
        pane, session_id, target_home, inventory_source, log,
        timeout_seconds=90, reservation=reservation,
    )
    if not verified:
        verified, reason = _claude_inplace_relaunch_dead_target(
            reservation, state, log, inventory_source, reason)
    if not verified:
        reservation["readinessReason"] = reason
        _persist_claude_replacement_reservations(state, None)
        return False
    reservation["status"] = "inplace-handoff-pending"
    _persist_claude_replacement_reservations(state, None)
    if not reservation.get("handoffMessage"):
        reservation["status"] = "inplace-completed"
        reservation["completedAt"] = time.time()
        state.setdefault("claudePanes", {}).setdefault(pane, {})["lastResumeAt"] = time.time()
        _persist_claude_replacement_reservations(state, None)
        return True
    if not _claude_prompt_and_message(
            pane, log, reservation=reservation, state=state,
            inventory_source=inventory_source):
        return False
    reservation["status"] = ("inplace-draft-pending" if reservation.get("inplaceDraft")
                             else "inplace-completed")
    reservation["completedAt"] = time.time()
    state.setdefault("claudePanes", {}).setdefault(pane, {})["lastResumeAt"] = time.time()
    _persist_claude_replacement_reservations(state, None)
    log.write("Claude in-place wall move dispatched pane=%s uuid=%s target=%s" %
              (pane, session_id, target_home))
    return True

def _start_claude_inplace_move(
    hit: Dict[str, Any], session_id: str, target_home: str,
    config: Dict[str, Any], state: Dict[str, Any], now: float, log: Log,
    inventory_source: Callable[[], Dict[str, Dict[str, Any]]], *,
    fallback: bool = False,
) -> bool:
    """Move one exact UUID holder through the existing source-first transfer."""

    caller_hit = hit
    pane = str(hit.get("pane") or "")
    capture = str(hit.get("screenCapture") or "")
    wall = _claude_wall_match(capture, _configured_signatures(
        config, "claudeWallSignatures", DEFAULT_CLAUDE_WALL_SIGNATURES))
    proactive = bool(hit.get("proactiveWalled"))
    rebalance = bool(hit.get("rebalance"))
    structured = bool(fallback and hit.get("structuredWall"))
    model_switch = bool(hit.get("modelSwitch"))
    model_override = str(hit.get("modelOverride") or "")
    # An idle pane whose last turn was rejected (the usage dialog's Esc, or a
    # helper-less rejection row on its walled home) still owes that turn: it
    # gets the standard handoff, not the silent idle-move.
    pending_turn = bool(hit.get("wallPendingTurn"))

    def refuse_move(code: str, detail: str = "") -> bool:
        return _claude_wall_move_refusal(
            state, log, pane, session_id, code, detail, rebalance=rebalance)

    if ((hit.get("subscriptionUnusable") or model_switch)
            and _lifecycle_owns_session(str(hit.get("session") or ""))):
        return refuse_move("lifecycle-owned")

    latch_reset = None
    usage_reset = number(hit.get("usageWallResetAt")) if proactive else None
    if proactive:
        latch = _claude_home_wall_latch(state, str(hit.get("home") or ""), now)
        binding = (state.get("claudeLaneBindings") or {}).get(str(hit.get("home") or "")) or {}
        latched = bool(isinstance(latch, dict) and latch.get("accountDigest") and
                       latch["accountDigest"] == binding.get("digest"))
        if not latched and usage_reset is not None:
            latch = {"wallKind": "usage", "resetAt": usage_reset}
        if ((not latched and usage_reset is None) or
                (wall is not None and not fallback) or
                not _claude_latch_walls_capture(latch, capture)):
            return refuse_move("source-wall-latch-invalid")
        latch_reset = number(latch.get("resetAt"))
        if latched:
            usage_reset = None
        if fallback and wall is None and (latch_reset is None or latch_reset <= now + 1800):
            return refuse_move("source-wall-reset-within-30m")
    elif (not rebalance and not structured and not hit.get("accountStateWall")
          and (wall is None or (not fallback and (
            not hit.get("wallStatus") or
            canonical_banner_text(wall.banner) != canonical_banner_text(hit["wallStatus"]))))):
        # An account-state wall is proved by the account's structured state
        # and the transcript's rejection, not by a banner on screen.
        return refuse_move("source-wall-not-current")
    signal = _claude_signal_wall(hit, now, state) if structured else None
    if structured and signal is None:
        return refuse_move("source-structured-wall-stale")
    if (structured and signal is not None
            and _claude_signal_progress_after(hit, (state.get("claudePanes") or {}).get(pane) or {},
                                              signal[2], now, state)):
        return refuse_move("structured-wall-stale")
    if not CLAUDE_UUID_RE.fullmatch(session_id):
        return refuse_move("source-uuid-invalid")
    if not hit.get("cwd"):
        return refuse_move("source-cwd-missing")
    if _claude_monthly_spend_dialog_start(
            capture.splitlines()[-CLAUDE_WALL_CAPTURE_LINES:]) is not None:
        # Dismiss the spend dialog with Esc only (no limit change, no spend);
        # the next tick moves the plain wall through the normal path. The hit
        # is marked handled so the caller does not retry it in this tick.
        return _claude_wall_dialog_escape(
            hit, pane, session_id, capture, state, now, log, inventory_source,
            refuse_move, kind="wall-spend-dialog-dismiss",
            modal_state="monthly-spend-dialog", state_key="spendDialogEsc",
            token_lines=_claude_monthly_spend_dialog_token(capture),
            counter="monthly_spend_dialog", label="monthly spend dialog")
    if not _claude_history_transfer_preflight(dict(hit, sessionId=session_id), target_home):
        return refuse_move("history-transfer-preflight-failed")
    inventory = inventory_source()
    pid = str(hit.get("claudePid") or hit.get("agentPid") or "")
    if fallback and not _claude_current_footer(capture):
        # Recheck the live holder, even if the scan had a birth. A PID reused
        # between scan and recovery cannot inherit that scan's footer.
        fresh_birth = _claude_process_birth(pid, inventory)
        if (fresh_birth is None and os.environ.get("SUBSWITCH_NETWORK_GUARD") == "1"
                and CLAUDE_PROC_ROOT == Path("/proc")):
            # Guarded fixture inventories may omit proc start ticks and must
            # not inspect the host process table.
            fresh_birth = number(hit.get("agentStartedAt"))
        if fresh_birth is None or (number(hit.get("agentStartedAt")) is not None
                                   and number(hit["agentStartedAt"]) != fresh_birth):
            return refuse_move("source-process-unknown")
        hit = dict(hit, agentStartedAt=fresh_birth)
    if any(str(holder) != pid for holder in _live_claude_processes_with_uuid(
            session_id, str(hit.get("jsonlPath") or "") or None, inventory)):
        return refuse_move("uuid-live-elsewhere")
    info = _inventory_claude_process_argv(pid, inventory)
    last_footer = (state.get("claudePanes") or {}).get(pane) or {}
    if (_claude_usage_limit_dialog_match(capture) is not None
            and not _claude_current_footer(capture)
            and (not fallback or
                 (_claude_argv_permission_mode(info) == "bypassPermissions"
                  and not _claude_last_footer_matches_holder(
                      last_footer, pid, hit.get("agentStartedAt"))))):
        # Strict cutover requires a current visible footer even when the last
        # idle scan recorded this holder's footer. Close the exact dialog with
        # Esc and read its effective mode in the same tick. The fallback keeps
        # its reviewed holder-footer and explicit non-bypass argv recovery.
        caller_hit["spendDialogHandled"] = True
        if hit.get("usageDialogEscaped"):
            return refuse_move("usage-limit-dialog-reopened")
        escaped_hit = hit

        def continue_after_esc() -> bool:
            # Finish in this tick: re-read only this pane. Once the dialog is
            # gone the screen is an idle prompt under a helper-less rejection
            # row, so it moves as an idle pane on its walled home (the same
            # proactive cutover the next scan would choose), with the
            # permission its now-visible footer shows.
            reason = "capture-failed"
            for _attempt in range(CLAUDE_USAGE_DIALOG_REREADS):
                time.sleep(CLAUDE_USAGE_DIALOG_SETTLE_SECONDS)
                code, fresh, _error = run_command(
                    tmux_argv_capture_pane(pane, -CLAUDE_WALL_CAPTURE_LINES), timeout=10)
                if code != 0:
                    break
                fresh = _claude_capture_without_suggestion(
                    pane, fresh, CLAUDE_WALL_CAPTURE_LINES)
                walked = _claude_tui_status_walk(
                    fresh.splitlines()[-CLAUDE_WALL_CAPTURE_LINES:])
                reason = (
                    "dialog-still-open" if _claude_usage_limit_dialog_match(fresh) is not None
                    else "no-permission-footer" if not _claude_footer_permission_mode(fresh)
                    else "not-idle" if (walked.prompt_index is None
                                        or walked.spinner_index is not None
                                        or PANE_IDLE_PROMPT_RE.fullmatch(walked.prompt) is None)
                    else "")
                if reason:
                    continue
                log.write("Claude usage limit dialog closed; moving in the same tick "
                          "pane=%s uuid=%s" % (pane, session_id))
                return _start_claude_inplace_move(
                    dict(escaped_hit, screenCapture=fresh, wallStatus="",
                         proactiveWalled=True, usageDialogEscaped=True,
                         wallPendingTurn=True),
                    session_id, target_home, config, state, now, log, inventory_source)
            log.write("Claude usage limit dialog closed; same-tick move deferred to the "
                      "next scan pane=%s reason=%s" % (pane, reason))
            return False

        return _claude_wall_dialog_escape(
            hit, pane, session_id, capture, state, now, log, inventory_source,
            refuse_move, kind="wall-usage-dialog-dismiss",
            modal_state="usage-limit-dialog", state_key="usageDialogEsc",
            token_lines=_claude_action_modal_token(capture, "usage-limit-dialog"),
            counter=None, label="usage limit dialog", after_dismiss=continue_after_esc)
    launch_argv = info[0] if info and info[0] else ()
    if (fallback and _claude_usage_limit_dialog_limit_kind(hit.get("wallKind")) == "fable"
            and not _claude_current_footer(capture)
            and not _claude_last_footer_matches_holder(
                last_footer, pid, hit.get("agentStartedAt"))
            and not any(arg == "--model" or arg.startswith("--model=")
                        for arg in launch_argv)):
        # A model-scoped modal with no current footer or explicit launch model
        # cannot borrow an older transcript model for the replacement.
        return refuse_move("source-model-unknown")
    if (fallback and not _claude_current_footer(capture)
            and _claude_last_footer_matches_holder(
                last_footer, pid, hit.get("agentStartedAt"))
            and not last_footer.get("lastFooterModel")
            and last_footer.get("lastFooterModelRaw")):
        raw_model = str(last_footer["lastFooterModelRaw"])
        return refuse_move("source-model-unknown (" +
                           _terminal_single_line(raw_model)[:120] + ")")
    if (fallback and not _claude_current_footer(capture)
            and not _claude_hidden_footer_permission(
                last_footer, info, pid, hit.get("agentStartedAt"))):
        return refuse_move("source-permission-unknown")
    args = _claude_recovery_argv(
        info, session_id, capture, str(hit.get("home") or ""), target_home,
        allow_bare_resume_picker=True,
        default_model_if_unknown=True,
        fallback=fallback, last_footer=last_footer,
        agent_pid=pid, agent_started_at=hit.get("agentStartedAt"),
    )
    if args is None:
        code = ("source-model-unrecognized" if _claude_footer_model_unrecognized(capture)
                else "source-argv-unrecoverable")
        return refuse_move(code, "" if code != "source-argv-unrecoverable" else
                           "no current permission footer" if
                           not _claude_footer_permission_mode(capture) else
                           "launch argv cannot be resumed")
    source_model = next((args[i + 1] for i, arg in enumerate(args)
                         if arg == "--model" and i + 1 < len(args)), "")
    if model_override:
        args = [arg for i, arg in enumerate(args)
                if arg != "--model" and not (i and args[i - 1] == "--model")]
        args.extend(["--model", model_override])
    source_binary = str(info[0][0]) if info and info[0] else ""
    if source_binary == "claude" and Path("/usr/bin/claude").is_file():
        source_binary = "/usr/bin/claude"
    if not Path(source_binary).is_absolute() or not Path(source_binary).is_file():
        return refuse_move("source-binary-unavailable")
    args[0] = source_binary
    command = shlex.join(["env", "CLAUDE_CONFIG_DIR=" + target_home] + args)
    draft = (None if _claude_usage_limit_dialog_match(capture) is not None
             else _claude_inplace_draft(capture))
    ambiguous_draft = draft is None and _claude_ambiguous_draft_may_exist(capture)
    draft_path = ""
    if draft is None:
        draft = ""
    source = _claude_exact_transcript(str(hit.get("home") or ""), session_id)
    if source is None:
        return refuse_move("source-transcript-unavailable")
    if rebalance and _claude_rearm_manifest(source, session_id):
        return refuse_move("rebalance-background-active")
    expected = {
        "paneId": pane, "panePid": str(hit.get("pid") or ""),
        "agentPid": pid, "agentStartedAt": hit.get("agentStartedAt"),
        "home": str(hit.get("home") or ""), "sessionId": session_id,
        "cutoverDraft": draft,
    }
    if fallback:
        expected["wallSignatures"] = _configured_signatures(
            config, "claudeWallSignatures", DEFAULT_CLAUDE_WALL_SIGNATURES)
    if fallback and usage_reset is not None:
        expected["wallLatchCurrent"] = lambda fresh_capture: bool(
            usage_reset > time.time() + 1800)
    elif fallback and latch_reset is not None:
        def wall_latch_current(fresh_capture: str) -> bool:
            current = _claude_home_wall_latch(
                state, str(hit.get("home") or ""), time.time())
            binding_now = ((state.get("claudeLaneBindings") or {}).get(
                str(hit.get("home") or "")) or {})
            reset = number((current or {}).get("resetAt"))
            return bool(isinstance(current, dict) and reset is not None
                        and reset > time.time() + 1800
                        and current.get("accountDigest") == binding_now.get("digest")
                        and _claude_latch_walls_capture(current, fresh_capture))
        expected["wallLatchCurrent"] = wall_latch_current
    if structured:
        expected["wallLatchCurrent"] = lambda fresh_capture: bool(
            (current_signal := _claude_signal_wall(hit, time.time(), state)) is not None
            and not _claude_signal_progress_after(
                hit, (state.get("claudePanes") or {}).get(pane) or {},
                current_signal[2], time.time(), state)
            and _claude_structured_cutover_capture_safe(fresh_capture))
        expected["structuredWallCutover"] = True
    fingerprint = str(hit.get("fingerprint") or "")
    reservation, reason = _claim_claude_resume(
        state, pane, session_id, fingerprint, "pane", str(hit.get("session") or ""),
        str(hit.get("window") or pane), now, original=hit,
        urgent_wall=not rebalance, urgent_target=target_home if not rebalance else "",
    )
    if reservation is None:
        return refuse_move("reservation-refused", reason)
    wall_episode = (state.get("claudePanes") or {}).get(pane, {}).get("wallEpisode")
    if (not rebalance and isinstance(wall_episode, dict)
            and not wall_episode.get("closed")
            and wall_episode.get("uuid") in (session_id, "unknown")
            and wall_episode.get("sourceHome") == hit.get("home")):
        reservation["wallEpisodeKey"] = wall_episode["key"]
    marker = "subswitch-wall-" + str(reservation["attemptId"])
    placeholder = shlex.join([sys.executable, "-c", "import time;time.sleep(10**9)",
                               "--", marker])
    session_name = str(hit.get("session") or "")
    customer = session_name.startswith(("customer-", "lead-", "customers-"))
    handoff = ("The account was moved after a usage wall. Background shells, monitors, "
               "and subagents from the old Claude process died; inspect their status "
               "and outputs before relaunching. "
               "Continue the pending or failed turn and do not repeat completed actions.")
    if customer:
        handoff += " Reread the chat before any send (rule 30); never resend."
    manifest = _claude_rearm_manifest(source, session_id)
    if rebalance:
        # Rebalance moves only idle panes with no background work (refused
        # above otherwise); typing "continue" would start work it was not doing.
        handoff = ""
        if hit.get("unmanagedEvacuation"):
            # An evacuated session must learn why its account changed and
            # answer a user turn its dead login may have left unanswered.
            handoff = ("subswitch moved this session to a working Claude account because "
                       "its previous account home %s cannot serve it (%s). "
                       "The conversation is preserved. Background shells, monitors, and "
                       "subagents from the old Claude process are gone; relaunch any you "
                       "still need. If the last user message has no answer yet, answer it "
                       "now; otherwise wait for the user." % (
                           str(hit.get("home") or "unknown"),
                           "its login needs a new sign-in" if hit.get("loginDeadHome")
                           else "it is not managed by subswitch"
                           + (" and its login expired" if hit.get("authDead") else "")))
            if customer:
                handoff += " Reread the chat before any send (rule 30); never resend."
    elif proactive and manifest and not fallback and not pending_turn:
        handoff = ("The old account reached its usage wall and this idle session moved. "
                   "Background tasks from the old process died; inspect their status "
                   "and outputs before relaunching. Continue your task.")
        if customer:
            handoff += " Reread the chat before any send (rule 30); never resend."
    if model_switch:
        handoff = ("This session hit the weekly limit of its model (%s) on this account; "
                   "the account still has capacity, so subswitch relaunched the same "
                   "conversation in the same home on %s. Background shells, monitors, "
                   "and subagents from the old Claude process died; inspect their status "
                   "and outputs before relaunching. Continue the pending or failed turn "
                   "and do not repeat completed actions." % (
                       source_model or "Fable", "Opus 5.5"
                       if model_override == "claude-opus-5-5" else model_override))
        if customer:
            handoff += " Reread the chat before any send (rule 30); never resend."
    if manifest:
        handoff += " " + _claude_rearm_handoff(manifest)
    handoff_base = handoff
    # The exact transcript and durable claim are now present. Preserve an
    # unreadable editor only at the last pre-dispatch boundary.
    if ambiguous_draft:
        try:
            draft_path = _save_claude_ambiguous_draft(session_id, capture)
        except OSError as error:
            # Nothing destructive has run yet: whatever the source's liveness,
            # this attempt never touched it, so it must not block a retry.
            reservation.update(status="inplace-refused", sourceUntouched=True,
                               sourceExitError="draft-capture-save-failed: %s" % error)
            _release_claude_resume_attempt(reservation, state, commit_replacement=True)
            _persist_claude_replacement_reservations(state, None)
            return refuse_move("draft-capture-save-failed", str(error))
    if draft_path:
        handoff += " Your unsent draft (if any) was saved to " + draft_path + "."
    action_kind = (# A rejected turn is stuck even when its editor is empty.
                   # The ordinary idle owner can refuse readiness after a
                   # rejection, while this owner still pins identity, an
                   # unchanged editor and the absence of active work.
                   "stuck-cutover" if (proactive and pending_turn
                                       and not rebalance and not model_switch)
                   else "wall-fallback-cutover" if fallback else
                   "proactive-cutover" if (proactive or rebalance or model_switch)
                   else "wall-cutover")
    reservation.update({
        "status": "inplace-source-exit-pending", "inplaceMarker": marker,
        "inplaceSourceHit": {key: value for key, value in hit.items()
                             if key not in ("screenCapture", "screenCaptureStyled", "resumeInventory")},
        "inplaceCommand": command, "inplaceCwd": str(hit["cwd"]),
        "inplaceFallbackCommand": shlex.join(
            ["env", "CLAUDE_CONFIG_DIR=" + str(hit["home"])] + args),
        "inplaceDraft": draft, "inplaceDraftPath": draft_path,
        "targetHome": target_home,
        "targetDigest": str(((state.get("claudeLaneBindings") or {}).get(target_home) or {}).get("digest") or ""),
        "rearmManifest": manifest,
        "handoffMessage": _terminal_single_line(handoff) if handoff and (
            rebalance or fallback or not proactive or manifest or pending_turn) else "",
        "rebalance": rebalance,
        "actionKind": action_kind,
        "expectedModel": next((args[i + 1] if arg == "--model" else arg.split("=", 1)[1]
                               for i, arg in enumerate(args)
                               if (arg == "--model" and i + 1 < len(args))
                               or arg.startswith("--model=")), ""),
        "expectedPermission": _claude_argv_permission_mode((args, "")),
        # The pane's own model, checked on the source screen before cutover;
        # expectedModel is what the relaunch runs (its progress proof).
        "sourceModel": source_model,
        "modelSwitch": model_switch,
        "oneDecisionEnforced": bool(hit.get("oneDecisionEnforced")),
    })
    _persist_claude_replacement_reservations(state, None)
    def preserve_final_draft(authority: ClaudeActionAuthorization) -> str:
        final_capture = authority.capture
        if structured:
            final_signal = _claude_signal_wall(hit, time.time(), state)
            if (final_signal is not None and _claude_signal_progress_after(
                    hit, (state.get("claudePanes") or {}).get(pane) or {},
                    final_signal[2], time.time(), state)):
                return "structured-wall-stale"
        if rebalance and _claude_rearm_manifest(source, session_id):
            return "rebalance-background-started"
        if isinstance(final_capture, str):
            if (_claude_current_footer(final_capture)
                    and _claude_footer_permission_mode(final_capture)
                    != reservation["expectedPermission"]):
                return "source-permission-changed"
            if _claude_footer_model_unrecognized(final_capture):
                return "source-model-unrecognized"
            final_model = _claude_footer_model(final_capture)
            if final_model and final_model != (reservation.get("sourceModel")
                                               or reservation["expectedModel"]):
                return "source-model-changed"
        if not fallback:
            return ""
        if not isinstance(final_capture, str) or final_capture == capture:
            return ""
        final_draft = (None if _claude_usage_limit_dialog_match(final_capture) is not None
                       else _claude_inplace_draft(final_capture))
        final_path = ""
        if final_draft is None and _claude_ambiguous_draft_may_exist(final_capture):
            try:
                final_path = _save_claude_ambiguous_draft(session_id, final_capture)
            except OSError as error:
                return "draft-final-capture-save-failed: %s" % error
        try:
            reservation["inplaceDraft"] = final_draft or ""
            reservation["inplaceDraftPath"] = final_path
            final_handoff = handoff_base
            if final_path:
                final_handoff += " Your unsent draft (if any) was saved to " + final_path + "."
            reservation["handoffMessage"] = _terminal_single_line(final_handoff)
            _persist_claude_replacement_reservations(state, None)
        except OSError as error:
            return "draft-final-capture-save-failed: %s" % error
        if draft_path and draft_path != final_path:
            Path(draft_path).unlink(missing_ok=True)
        return ""

    result, authority = _run_authorized_claude_action(
        tmux_argv_inplace_respawn(pane, str(hit["cwd"]), placeholder),
        pane, str(hit.get("wallStatus") or "") or None,
        action_kind,
        expected=expected, inventory_source=inventory_source,
        before_dispatch=preserve_final_draft,
    )
    if result is None or result[0] != 0:
        latest_inventory = inventory_source()
        source_alive = _claude_source_process_still_alive(hit, latest_inventory)
        placeholder_alive = _claude_inplace_placeholder(reservation)
        reservation["status"] = (
            "inplace-source-exit-pending" if placeholder_alive else
            "inplace-refused" if source_alive else "inplace-source-exit-uncertain")
        # A refused authorization or a failed respawn command leaves the exact
        # source alive with no placeholder: the target was never used.
        reservation["sourceUntouched"] = bool(source_alive and not placeholder_alive)
        if reservation["sourceUntouched"]:
            path = str(reservation.get("inplaceDraftPath") or "")
            if path:
                Path(path).unlink(missing_ok=True)
                reservation["inplaceDraftPath"] = ""
        reservation["sourceExitError"] = (authority.reason if result is None else result[2])[:200]
        refusal = str(reservation["sourceExitError"])
        predicates = refusal.split("predicates=", 1)[1] if "predicates=" in refusal else ""
        final_capture = getattr(authority, "capture", None)
        unknown_final_model = bool(result is None and isinstance(final_capture, str)
                                   and _claude_footer_model_unrecognized(final_capture))
        final_model = (_claude_footer_model(final_capture)
                       if result is None and isinstance(final_capture, str) else None)
        code = ("structured-wall-stale" if refusal == "structured-wall-stale"
                else "source-permission-changed" if refusal == "source-permission-changed"
                else "source-model-unrecognized" if unknown_final_model or
                refusal == "source-model-unrecognized"
                else "source-model-changed" if (final_model and final_model !=
                (reservation.get("sourceModel") or reservation["expectedModel"]))
                or refusal == "source-model-changed"
                else "structured-wall-but-active" if structured and isinstance(final_capture, str)
                and _claude_signal_wall(hit, time.time(), state) is not None
                and not _claude_structured_cutover_capture_safe(final_capture)
                else refusal if refusal.startswith("rebalance-")
                else "draft-final-capture-save-failed"
                if refusal.startswith("draft-final-capture-save-failed") else
                "owner-refused-" + predicates.replace(",", "+") if predicates
                else "source-exit-refused")
        refuse_move(code, refusal)
        if source_alive and not placeholder_alive:
            _release_claude_resume_attempt(
                reservation, state, commit_replacement=True)
        _persist_claude_replacement_reservations(state, None)
        return False
    if (fallback and not _claude_current_footer(capture)
            and _claude_argv_permission_mode(info) == "bypassPermissions"
            and not _claude_last_footer_matches_holder(
                last_footer, pid, hit.get("agentStartedAt"))
            and reservation.get("expectedPermission") == "default"):
        # Durable trace in the wall ledger (walls-report) and the log; the move
        # itself happens once, so this records once per downgraded process.
        log.write("Claude wall move permission downgraded pane=%s uuid=%s "
                  "reason=permission-downgraded-no-footer" % (pane, session_id), "WARN")
        episode = ((state.get("claudePanes") or {}).get(pane) or {}).get("wallEpisode")
        if isinstance(episode, dict) and all(
                episode.get(key) for key in ("key", "pane", "session", "uuid", "sourceHome")):
            _wall_event(episode, "permission-downgraded", now,
                        reason="permission-downgraded-no-footer")
    for _ in range(20):
        if _claude_source_process_exited(hit, inventory_source()):
            break
        time.sleep(0.25)
    finished = _finish_claude_inplace_move(reservation, state, log, inventory_source)
    if not finished:
        refuse_move("inplace-finish-pending", str(reservation.get("status") or ""))
    return finished
