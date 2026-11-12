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
