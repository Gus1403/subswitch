"""Claude action authorization's closed modal and predicate grammar.

The daemon retains fresh authorization and owns state persistence; guarded
Escape dispatch uses its patchable action entry point.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Sequence, Tuple

from limits_seen import update_session_stuck_truth
from claude_decide import transcript_limit_current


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
        "bare-prompt-visible": readiness.bare_prompt,
        "limit-dialog-gone": bool(
            modal_match is None
            and _claude_monthly_spend_dialog_start(
                capture.splitlines()[-CLAUDE_WALL_CAPTURE_LINES:]) is None
        ),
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
    if kind == "stuck-cutover" and expected.get("limitDialogEscaped"):
        # Esc was authorized on the exact exhausted-account dialog. The
        # current background shell/agent and its spinner can still be visible
        # after dismissal; the move must stop them and list them in handoff.
        required = frozenset(("identity", "editor-exact", "bare-prompt-visible",
                              "limit-dialog-gone", "wall-or-walled-home"))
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
    inplace_written = (str(reservation.get("status") or "").startswith("inplace-")
                       and reservation.get("handoffStatus") == "text-written")
    handoff_already_submitted = False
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
                        if (inplace_written and isinstance(row, dict)
                                and row.get("sessionId") == reservation.get("sessionId")
                                and row.get("type") == "user"):
                            content = (row.get("message") or {}).get("content") if isinstance(
                                row.get("message"), dict) else None
                            submitted = ("".join(str(block.get("text") or "") for block in content
                                         if isinstance(block, dict)) if isinstance(content, list)
                                         else str(content or ""))
                            message = str(reservation.get("handoffMessage") or "")
                            if message and submitted == message:
                                handoff_already_submitted = True
                                break
                        if (not isinstance(row, dict)
                                or row.get("sessionId") != reservation.get("sessionId")
                                or row.get("type") not in (
                                    "last-prompt", "bridge-session", "cost-state",
                                    "artifact-autoreact-ledger", "artifact-comment-monitor",
                                    "file-history-snapshot" if inplace_written else "",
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
        if handoff_already_submitted:
            return _finish_claude_handoff_sent(log, reservation, state)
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
    if handoff_message and not handoff_message.startswith("[subswitch] "):
        handoff_message = "[subswitch] " + handoff_message
        reservation["handoffMessage"] = handoff_message
        _persist_claude_replacement_reservations(state, None)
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
    reservation["handoffStatus"] = "text-written"
    _persist_claude_replacement_reservations(state, None)
    _claude_handoff_send_gap(state)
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
    *, launch_only: bool = False,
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
    if launch_only:
        return True
    return _complete_claude_inplace_move(reservation, state, log, inventory_source)

def _complete_claude_inplace_move(
    reservation: Dict[str, Any], state: Dict[str, Any], log: Log,
    inventory_source: Callable[[], Dict[str, Dict[str, Any]]],
    *, ready_timeout: float = 90.0, defer_unready: bool = False,
) -> bool:
    """Verify a launched target, then hand off on its own guarded pane."""
    pane = str(reservation.get("originalPaneId") or "")
    session_id = str(reservation.get("sessionId") or "")
    target_home = str(reservation.get("targetHome") or "")
    verified, reason = _verify_claude_replacement(
        pane, session_id, target_home, inventory_source, log,
        timeout_seconds=ready_timeout, reservation=reservation,
    )
    if not verified and not defer_unready:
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
    fallback: bool = False, defer_completion: bool = False,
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
    # A walled pane whose background work this move stops (one decision):
    # the wall, not idleness, authorizes the cutover.
    walled_background = bool(hit.get("walledBackground"))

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
        transcript_blocked = bool(hit.get("transcriptBlockedAccount")
                                  and hit.get("transcriptStuckAt"))
        if not latched and usage_reset is None and transcript_blocked:
            latch = {"wallKind": "usage"}
        if ((not latched and usage_reset is None and not transcript_blocked) or
                (wall is not None and not fallback) or
                not _claude_latch_walls_capture(latch, capture)):
            return refuse_move("source-wall-latch-invalid")
        latch_reset = number(latch.get("resetAt"))
        if latched:
            usage_reset = None
        if (fallback and wall is None and not transcript_blocked
                and (latch_reset is None or latch_reset <= now + 1800)):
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

    def continue_after_dialog(escaped_hit: Dict[str, Any], modal: str,
                              label: str) -> bool:
        # Read only this pane after Esc; a bare prompt with its real permission
        # footer can resume in this tick. Keep the rejected turn in the handoff.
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
            dialog_open = (_claude_usage_limit_dialog_match(fresh) is not None
                           if modal == "usage-limit-dialog" else
                           _claude_monthly_spend_dialog_start(
                               fresh.splitlines()[-CLAUDE_WALL_CAPTURE_LINES:]) is not None)
            reason = (
                "dialog-still-open" if dialog_open
                else "no-permission-footer" if not _claude_footer_permission_mode(fresh)
                else "not-idle" if (walked.prompt_index is None
                                    or walked.spinner_index is not None
                                    or PANE_IDLE_PROMPT_RE.fullmatch(walked.prompt) is None)
                else "")
            if reason:
                continue
            log.write("Claude %s closed; moving in the same tick pane=%s uuid=%s" %
                      (label, pane, session_id))
            current_wall = _claude_wall_match(fresh, _configured_signatures(
                config, "claudeWallSignatures", DEFAULT_CLAUDE_WALL_SIGNATURES))
            return _start_claude_inplace_move(
                dict(escaped_hit, screenCapture=fresh,
                     wallStatus=current_wall.banner if current_wall else "",
                     proactiveWalled=current_wall is None, usageDialogEscaped=True,
                     wallPendingTurn=True),
                session_id, target_home, config, state, now, log, inventory_source)
        log.write("Claude %s closed; same-tick move deferred to the next scan "
                  "pane=%s reason=%s" % (label, pane, reason))
        return False

    if _claude_monthly_spend_dialog_start(
            capture.splitlines()[-CLAUDE_WALL_CAPTURE_LINES:]) is not None:
        # Dismiss with Esc only. The rejected turn still needs a handoff.
        return _claude_wall_dialog_escape(
            hit, pane, session_id, capture, state, now, log, inventory_source,
            refuse_move, kind="wall-spend-dialog-dismiss",
            modal_state="monthly-spend-dialog", state_key="spendDialogEsc",
            token_lines=_claude_monthly_spend_dialog_token(capture),
            counter="monthly_spend_dialog", label="monthly spend dialog",
            after_dismiss=lambda: continue_after_dialog(hit, "monthly-spend-dialog",
                                                         "monthly spend dialog"))
    if not _claude_history_transfer_preflight(dict(hit, sessionId=session_id), target_home):
        if _claude_source_transcript_pending(dict(hit, sessionId=session_id)):
            return refuse_move("source-session-history-pending")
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

        return _claude_wall_dialog_escape(
            hit, pane, session_id, capture, state, now, log, inventory_source,
            refuse_move, kind="wall-usage-dialog-dismiss",
            modal_state="usage-limit-dialog", state_key="usageDialogEsc",
            token_lines=_claude_action_modal_token(capture, "usage-limit-dialog"),
            counter=None, label="usage limit dialog",
            after_dismiss=lambda: continue_after_dialog(hit, "usage-limit-dialog",
                                                         "usage limit dialog"))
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
    if (Path(source_binary).name == "claude" and
            (not Path(source_binary).is_file() or not os.access(source_binary, os.X_OK))):
        # The running process can outlive its versioned launcher during an
        # update. A new --resume launch already uses the current installation.
        source_binary = "/usr/bin/claude"
    source_ready = (Path(source_binary).is_absolute() and
                    (_claude_launch_binary_ready(source_binary, pane, log)
                     if source_binary == "/usr/bin/claude"
                     else Path(source_binary).is_file()))
    if not source_ready:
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
    expected = {
        "paneId": pane, "panePid": str(hit.get("pid") or ""),
        "agentPid": pid, "agentStartedAt": hit.get("agentStartedAt"),
        "home": str(hit.get("home") or ""), "sessionId": session_id,
        "cutoverDraft": draft,
        "limitDialogEscaped": bool(hit.get("usageDialogEscaped")),
    }
    if fallback:
        expected["wallSignatures"] = _configured_signatures(
            config, "claudeWallSignatures", DEFAULT_CLAUDE_WALL_SIGNATURES)
    if (fallback or hit.get("usageDialogEscaped")) and usage_reset is not None:
        expected["wallLatchCurrent"] = lambda fresh_capture: bool(
            usage_reset > time.time() + 1800)
    elif (fallback or hit.get("usageDialogEscaped")) and latch_reset is not None:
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
    if hit.get("transcriptBlockedAccount") and hit.get("transcriptStuckAt"):
        def transcript_still_rejected(_fresh_capture: str) -> bool:
            if not Path(str(hit.get("jsonlPath") or "")).is_file():
                return False
            fresh = dict(hit)
            fresh.pop("transcriptStuckAt", None)
            update_session_stuck_truth(state, [fresh])
            return fresh.get("transcriptStuckAt") == hit["transcriptStuckAt"]
        expected["wallLatchCurrent"] = transcript_still_rejected
    fingerprint = str(hit.get("fingerprint") or "")
    reservation, reason = _claim_claude_resume(
        state, pane, session_id, fingerprint, "pane", str(hit.get("session") or ""),
        str(hit.get("window") or pane), now, original=hit,
        urgent_wall=not rebalance, urgent_target=target_home if not rebalance else "",
        persistent_stuck=bool(hit.get("transcriptBlockedAccount") and
                              hit.get("transcriptStuckAt")),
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
    if handoff:
        handoff = "[subswitch] " + handoff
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
                   "stuck-cutover" if (proactive and pending_turn and not walled_background
                                       and not rebalance and not model_switch)
                   else "wall-fallback-cutover" if fallback else
                   "proactive-cutover" if (proactive or rebalance or model_switch)
                   else "wall-cutover")
    # An account or status-line wall can leave a historical `wallStatus` on a
    # clean editor. The proactive owner is proved by the home latch above; it
    # must not demand that old banner remain current on the screen.
    expected_cutover_wall = (None if action_kind == "proactive-cutover" else
                             str(hit.get("wallStatus") or "") or None)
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
    if defer_completion:
        reservation["phasedIdle"] = True
    _persist_claude_replacement_reservations(state, None)
    def preserve_final_draft(authority: ClaudeActionAuthorization) -> str:
        final_capture = authority.capture
        if structured:
            final_signal = _claude_signal_wall(hit, time.time(), state)
            if (final_signal is not None and _claude_signal_progress_after(
                    hit, (state.get("claudePanes") or {}).get(pane) or {},
                    final_signal[2], time.time(), state)):
                return "structured-wall-stale"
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
        pane, expected_cutover_wall,
        action_kind,
        expected=expected, inventory_source=inventory_source,
        before_dispatch=preserve_final_draft,
    )
    if result is None and action_kind == "proactive-cutover" and (
            getattr(authority, "reason", "") ==
            "owner refused state=bare-prompt predicates=ready"):
        # A freshly resumed Claude may still have a short-lived direct child
        # after its editor is clean. Only that single failed readiness
        # component permits a bounded wait. Every attempt reauthorizes the
        # full pane, PID birth, UUID, home, editor and current screen.
        fields = authority.readiness.fields() if getattr(authority, "readiness", None) else {}
        if (isinstance(fields, dict) and fields.get("noDirectChildren") is False
                and all(value for key, value in fields.items()
                        if key != "noDirectChildren")):
            for _ in range(32):
                time.sleep(0.25)
                if not _direct_child_pids(pid, inventory_source()):
                    result, authority = _run_authorized_claude_action(
                        tmux_argv_inplace_respawn(pane, str(hit["cwd"]), placeholder),
                        pane, expected_cutover_wall,
                        action_kind, expected=expected,
                        inventory_source=inventory_source,
                        before_dispatch=preserve_final_draft,
                    )
                    break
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
    if defer_completion:
        # The exact source was replaced by this attempt's nonce placeholder.
        # Its durable journal lets the tick overlap the other source exits;
        # the next phase still runs every launch and target recheck per pane.
        return True
    for _ in range(20):
        if _claude_source_process_exited(hit, inventory_source()):
            break
        time.sleep(0.25)
    finished = _finish_claude_inplace_move(reservation, state, log, inventory_source)
    if not finished:
        refuse_move("inplace-finish-pending", str(reservation.get("status") or ""))
    return finished

def _finish_phased_idle_moves(
    reservations: Sequence[Dict[str, Any]], state: Dict[str, Any], log: Log,
    inventory_source: Callable[[], Dict[str, Dict[str, Any]]],
) -> set:
    """Overlap source exits and target startup, then finish each journal."""
    pending = [record for record in reservations
               if record.get("status") == "inplace-source-exit-pending"]
    for _ in range(20):
        if not pending:
            break
        inventory = inventory_source()
        pending = [record for record in pending if not _claude_source_process_exited(
            record.get("inplaceSourceHit") or {}, inventory)]
        if pending:
            time.sleep(0.25)
    launched = []
    for record in reservations:
        if _finish_claude_inplace_move(record, state, log, inventory_source,
                                       launch_only=True):
            launched.append(record)
    completed = set()
    for record in launched:
        if _complete_claude_inplace_move(
                record, state, log, inventory_source,
                ready_timeout=4.0, defer_unready=True):
            completed.add(str(record.get("originalPaneId") or ""))
    return completed

# Enforced decision and legacy wall/evacuation dispatch entry points.

def _execute_one_decision_moves(
    entries: Sequence[Dict[str, Any]], decisions: Dict[str, Any],
    config: Dict[str, Any], snapshot: ProviderSnapshot,
    state: Dict[str, Any], now: float, log: Log,
    inventory_source: Callable[[], Dict[str, Dict[str, Any]]], tick_started_at: float,
) -> List[str]:
    """Execute the chosen pane and home through the existing guarded mover."""

    candidates = order_claude_move_candidates(
        entries, decisions, state.get("claudePanes") or {}, now, number=number,
    )
    counts = {"stuck": 0, "idle": 0}
    moved = []
    phase_idle = sum(rank != 0 for rank, *_ in candidates) >= 2
    phased_records = []
    phased_decisions = {}
    prewall_pending = {}
    old_phased_ids = {key for key, value in
                      (state.get("claudeReplacementReservations") or {}).items()
                      if isinstance(value, dict) and value.get("phasedIdle")
                      and value.get("status") not in ("inplace-completed", "inplace-refused")}
    for entry in entries:
        decision = decisions.get(str(entry.get("pane") or ""))
        if decision is not None and decision.action not in ("move", "switch_model"):
            _one_decision_log_unmoved(entry, decision, state, log)
    idle_started_at = None
    for rank, _, _, entry, decision in candidates:
        kind = "stuck" if rank == 0 else "idle"
        if kind == "idle" and idle_started_at is None:
            idle_started_at = time.monotonic()
        # Every stuck pane is someone waiting now: all of them go in this
        # tick, ahead of the idle evacuations, which keep their own budget
        # (2026-11-17: 17 stuck panes drained 6 per tick behind evacuations).
        if kind == "idle" and counts[kind] >= CLAUDE_WALL_IDLE_MOVES_PER_TICK:
            _one_decision_log_unmoved(entry, decision, state, log, "budget")
            continue
        if (kind == "idle" and not _one_decision_wall_hit(entry)
                and time.monotonic() - idle_started_at >= CLAUDE_WALL_IDLE_TICK_SECONDS):
            _one_decision_log_unmoved(entry, decision, state, log, "idle-deadline")
            continue
        pane = str(entry.get("pane") or "")
        session_id = str(entry.get("sessionId") or "")
        target = decision.target_home if decision.action == "move" else str(entry.get("home") or "")
        record = state.setdefault("claudePanes", {}).setdefault(pane, {})
        decline = record.get("oneDecisionDecline") or {}
        if ((kind != "stuck" or not CLAUDE_UUID_RE.fullmatch(session_id))
                and decline.get("sessionId") == session_id
                and decline.get("reason") == decision.reason
                and decline.get("target") == target
                and (number(decline.get("until")) or 0) > now):
            _one_decision_log_unmoved(entry, decision, state, log, "backoff")
            continue
        if not CLAUDE_UUID_RE.fullmatch(session_id) or not target:
            _increment_operational_counter(state, "one_decision_enforced_failures")
            record["oneDecisionDecline"] = {"sessionId": session_id,
                "reason": decision.reason, "target": target,
                "until": now + _ONE_DECISION_DECLINE_BACKOFF_SECONDS}
            _one_decision_log_unmoved(entry, decision, state, log, "missing-identity")
            continue
        try:
            target_unready = decision.action == "move" and (
                    _claude_target_reserved(target, config)
                    or not _claude_automatic_replacement_home_ready(target)[0]
                    or not _claude_permission_settings_match(str(entry.get("home") or ""), target)
                    or _claude_home_login_dead(state, target)
                    or claude_account_state(state, snapshot, config, target, now,
                                            _claude_wall_model(entry) or
                                            str(entry.get("model") or "")).usable is not True
                    or (kind != "stuck" and target in
                        _one_decision_recent_failed_targets(state, session_id, now)))
            model_unready = decision.action == "switch_model" and (
                    _claude_home_login_dead(state, target)
                    or claude_account_state(state, snapshot, config, target, now,
                                            decision.model_override).usable is not True)
            pressure = None
            if decision.reason == "prewall":
                thresholds = config.get("thresholds")
                thresholds = thresholds if isinstance(thresholds, dict) else {}
                limits = {"fiveHour": _cfg_num(thresholds, "fiveHour", 95),
                          "weekly": _cfg_num(thresholds, "weekly", 95)}
                model = _claude_wall_model(entry) or str(entry.get("model") or "")
                source_home = str(entry.get("home") or "")
                source_windows = _claude_fresh_slot_windows(
                    snapshot, config, source_home, now) or {}
                target_windows = _claude_fresh_slot_windows(
                    snapshot, config, target, now) or {}
                required = tuple(name for name in ("fivehour", "sevenday")
                                 if name in source_windows or name in target_windows)
                pressure = (prewall_pressure(source_windows, model, limits, now)
                            if all(name in source_windows for name in required) else None)
                if (config.get("prewall", "shadow") != "on" or pressure is None
                        or not prewall_clear(target_windows, model, limits,
                                             100 * _cfg_num(config, "hysteresis", 0.05),
                                             required)
                        or claude_account_state(state, snapshot, config, source_home,
                                                now, model).usable is not True):
                    target_unready = True
        except Exception as error:
            _increment_operational_counter(state, "one_decision_enforced_failures")
            record["oneDecisionDecline"] = {"sessionId": session_id,
                "reason": decision.reason, "target": target,
                "until": now + _ONE_DECISION_DECLINE_BACKOFF_SECONDS}
            _one_decision_log_unmoved(entry, decision, state, log,
                                      "preflight-error-" + type(error).__name__)
            continue
        if target_unready:
            _increment_operational_counter(state, "one_decision_enforced_failures")
            record["oneDecisionDecline"] = {"sessionId": session_id,
                "reason": decision.reason, "target": target,
                "until": now + _ONE_DECISION_DECLINE_BACKOFF_SECONDS}
            _one_decision_log_unmoved(entry, decision, state, log, "target-no-longer-ready")
            continue
        if model_unready:
            _increment_operational_counter(state, "one_decision_enforced_failures")
            record["oneDecisionDecline"] = {"sessionId": session_id,
                "reason": decision.reason, "target": target,
                "until": now + _ONE_DECISION_DECLINE_BACKOFF_SECONDS}
            _one_decision_log_unmoved(entry, decision, state, log, "model-no-longer-ready")
            continue
        try:
            capture = str(entry.get("screenCapture") or "")
            source = claude_account_state(state, snapshot, config, str(entry.get("home") or ""), now,
                                          _claude_wall_model(entry) or str(entry.get("model") or ""))
            source_reset = source.blocked_until
            if source_reset is None:
                home = str(entry.get("home") or "")
                latch = _claude_home_wall_latch(state, home, now)
                binding = (state.get("claudeLaneBindings") or {}).get(home) or {}
                if (isinstance(latch, dict) and latch.get("accountDigest")
                        and latch["accountDigest"] == binding.get("digest")
                        and _claude_latch_walls_capture(latch, capture)):
                    source_reset = number(latch.get("resetAt"))
            hit = dict(entry, oneDecisionEnforced=True)
            stop_background = bool(getattr(decision, "stop_background", False))
            if stop_background:
                # A walled pane's live background work stops with the move;
                # the wall-or-walled-home cutover names it in the handoff.
                hit["walledBackground"] = True
            if (kind == "stuck" and transcript_limit_current(
                    source, number(entry.get("transcriptStuckAt")))):
                hit["transcriptBlockedAccount"] = True
            if source_reset is not None:
                # Esc can remove the visible dialog before the second cutover;
                # retain the fresh account reset as that cutover's wall proof.
                hit["usageWallResetAt"] = source_reset
            if decision.action == "switch_model":
                hit.update(modelSwitch=True, modelOverride=decision.model_override,
                           accountStateWall=True)
            elif kind == "stuck" and (source.scope == "login" or
                                       str(entry.get("home") or "") not in resolve_claude_homes(config)):
                hit.update(rebalance=True, unmanagedEvacuation=True,
                           loginDeadHome=source.scope == "login")
            elif kind == "idle":
                home = str(entry.get("home") or "")
                login_dead = _claude_home_login_dead(state, home)
                hit.update(rebalance=True,
                           unmanagedEvacuation=home not in resolve_claude_homes(config) or login_dead,
                           loginDeadHome=login_dead)
            elif not _claude_wall_match(capture):
                hit.update(proactiveWalled=True, accountStateWall=True,
                           wallPendingTurn=decision.handoff,
                           usageWallResetAt=source_reset)
            reservations_before = set((state.get("claudeReplacementReservations") or {}))
            success = _start_claude_inplace_move(hit, session_id, target, config, state, now,
                                                 log, inventory_source,
                                                 fallback=bool(kind == "stuck" and (
                                                     hit.get("proactiveWalled")
                                                     or stop_background)),
                                                 defer_completion=phase_idle and kind == "idle")
            if success and phase_idle and kind == "idle":
                records = state.get("claudeReplacementReservations") or {}
                phased_records.extend(records[key] for key in records.keys() - reservations_before)
                phased_decisions[pane] = (entry, decision, record, target, session_id)
            if success and decision.reason == "prewall" and pressure is not None:
                prewall_pending[pane] = (session_id, str(entry.get("home") or ""),
                                          target, pressure)
        except Exception as error:
            success = False
            _one_decision_log_unmoved(entry, decision, state, log,
                                      "move-error-" + type(error).__name__)
        if (not success and record.get("resumeDeferredReason") ==
                "source-session-history-pending"):
            # The first turn may write its transcript after this scan. A
            # declined move's 120 s backoff would skip the next scan.
            record.pop("oneDecisionDecline", None)
            continue
        _increment_operational_counter(state, "one_decision_enforced_moves" if success
                                         else "one_decision_enforced_failures")
        if success:
            counts[kind] += 1
            record.pop("oneDecisionDecline", None)
            record.pop("oneDecisionLastDisposition", None)
            if decision.reason != "prewall":
                log.write("one-decision enforce pane=%s reason=%s action=%s target=%s" %
                          (pane, decision.reason, decision.action, target), "INFO")
            moved.append("%s->%s@%s" % (pane, pane, target))
        else:
            if kind == "stuck":
                record.pop("oneDecisionDecline", None)
            else:
                record["oneDecisionDecline"] = {"sessionId": session_id,
                    "reason": decision.reason, "target": target,
                    "until": now + _ONE_DECISION_DECLINE_BACKOFF_SECONDS}
            deferred = next((str(record[reason_field])
                             for reason_field, session_field in (
                                 ("rebalanceDeferredReason", "rebalanceDeferredSessionId"),
                                 ("resumeDeferredReason", "resumeDeferredSessionId"))
                             if record.get(session_field) == session_id
                             and record.get(reason_field)), "")
            _one_decision_log_unmoved(entry, decision, state, log,
                                      deferred or "move-declined")
    if old_phased_ids:
        reconcile_claude_replacement_reservations(
            state, log, now, inventory_source=inventory_source,
            only_attempt_ids=old_phased_ids)
    if phased_records:
        completed = _finish_phased_idle_moves(phased_records, state, log, inventory_source)
        prepared = {str(record.get("originalPaneId") or "") for record in phased_records}
        moved = [item for item in moved if item.split("->", 1)[0] not in prepared
                 or item.split("->", 1)[0] in completed]
        for pane in prepared - completed:
            entry, decision, record, target, session_id = phased_decisions[pane]
            _increment_operational_counter(state, "one_decision_enforced_moves", -1)
            _increment_operational_counter(state, "one_decision_enforced_failures")
            record["oneDecisionDecline"] = {"sessionId": session_id,
                "reason": decision.reason, "target": target,
                "until": now + _ONE_DECISION_DECLINE_BACKOFF_SECONDS}
            _one_decision_log_unmoved(entry, decision, state, log, "move-declined")
    for pane, (session_id, source_home, target, pressure) in prewall_pending.items():
        if not any(item.startswith(pane + "->") for item in moved):
            continue
        _increment_operational_counter(state, "claude_prewall_moves")
        record = state.setdefault("claudePanes", {}).setdefault(pane, {})
        record["prewallMove"] = {"sessionId": session_id, "sourceHome": source_home,
                                 "sourceResetAt": pressure[2], "targetHome": target}
        source_digest = str(((state.get("claudeLaneBindings") or {}).get(
            source_home) or {}).get("digest") or "")
        blocked = record.get("prewallBlockedAccounts") or {}
        until_by_digest = (dict(blocked.get("untilByDigest") or {})
                           if blocked.get("sessionId") == session_id else {})
        if source_digest:
            until_by_digest[source_digest] = pressure[2]
        record["prewallBlockedAccounts"] = {"sessionId": session_id,
                                             "untilByDigest": until_by_digest}
        record.pop("prewallIdleSince", None)
        log.write("Claude prewall move pane=%s from=%s usage=%s:%.1f%% to=%s" % (
            pane, source_home, pressure[0], pressure[1], target), "INFO")
    return moved

def _claude_wall_move_refusal(
    state: Dict[str, Any], log: Log, pane: str, session_id: str,
    code: str, detail: str = "", *, rebalance: bool = False,
) -> bool:
    """Keep wall and rebalance refusals separate from one another."""

    if ":" in code:
        code, suffix = code.split(":", 1)
        detail = (suffix.strip() + " " + detail).strip()
    pane_state = state.setdefault("claudePanes", {}).setdefault(pane, {})
    reason_field = "rebalanceDeferredReason" if rebalance else "resumeDeferredReason"
    session_field = "rebalanceDeferredSessionId" if rebalance else "resumeDeferredSessionId"
    previous = (pane_state.get(session_field), pane_state.get(reason_field))
    pane_state[session_field] = session_id
    pane_state[reason_field] = code
    if code == "source-session-history-pending":
        if previous != (session_id, code):
            log.write("Claude wall move pending pane=%s uuid=%s reason=%s retry=next-scan" %
                      (pane, session_id or "unknown", code))
        return False
    _one_decision_note_legacy_refusal(pane, code)
    if previous != (session_id, code):
        log.write("Claude wall move refused pane=%s uuid=%s reason=%s detail=%s" %
                  (pane, session_id or "unknown", code,
                   _terminal_single_line(str(detail))[:300]), "WARN")
    episode = pane_state.get("wallEpisode") if not rebalance else None
    if (isinstance(episode, dict) and not episode.get("closed")
            and episode.get("uuid") in (session_id, "unknown")
            and code not in episode.get("refusalReasons", [])):
        episode["lastRefusalReason"] = code
        episode.setdefault("refusalReasons", []).append(code)
        _wall_event(episode, "refused", time.time(), reason=code)
    return False

def _rebalance_claude_panes(
    hits: Sequence[Dict[str, Any]], result: PolicyResult, snapshot: ProviderSnapshot,
    config: Dict[str, Any], state: Dict[str, Any], now: float, enforce: bool, log: Log,
    inventory_source: Callable[[], Dict[str, Dict[str, Any]]],
) -> List[str]:
    """Move at most one truly idle UUID holder from a verified hot account.

    A live idle session on a Claude home outside ``claude.homes`` is evacuated
    to a managed home through the same move: such a home has no keepalive or
    refresh, so its login dies silently. Evacuation follows the resume mode,
    not ``rebalanceMode``, and ignores ``rebalanceExclude`` (a load-balancing
    preference); lifecycle-owned sessions stay with their owner.
    """
    watcher = config.get("watcher") if isinstance(config.get("watcher"), dict) else {}
    mode = str(watcher.get("rebalanceMode") or "shadow").lower()
    if mode not in ("shadow", "enforce"):
        mode = "shadow"
    threshold = _cfg_num(watcher, "rebalancePct", 90)
    target_max = _cfg_num(watcher, "rebalanceTargetMaxPct", 75)
    excluded = watcher.get("rebalanceExclude", ["example-host", "example-host"])
    if not isinstance(excluded, list):
        excluded = ["example-host", "example-host"]
    excluded = [prefix for prefix in excluded if isinstance(prefix, str) and prefix]
    homes = {str(i): home for i, home in enumerate(resolve_claude_homes(config), 1)}
    usage = {homes[a.account_id]: _rebalance_usage(homes[a.account_id], a, snapshot,
             hits, state, now, _cfg_num(config, "_observationFreshnessSeconds", 1200.0))
             for a in result.accounts if a.account_id in homes}
    accounts = {homes[a.account_id]: a for a in result.accounts if a.account_id in homes}
    inventory = None
    managed = set(homes.values())
    # Unmanaged-home sessions are considered first (stable order otherwise).
    ordered = sorted(hits, key=lambda item: (
        str(item.get("home") or "") in managed
        and not _claude_home_login_dead(state, str(item.get("home") or ""))))
    # Cheap pane checks run before transcript inspection. Continue after a
    # disqualified candidate; dispatch at most one move per tick.
    for hit in ordered:
        pane, home = str(hit.get("pane") or ""), str(hit.get("home") or "")
        session = str(hit.get("session") or "")
        login_dead = bool(home) and home in managed and _claude_home_login_dead(state, home)
        evacuate = bool(home) and (home not in managed or login_dead)
        if evacuate:
            # A dead login ("Login expired") is idle by definition; the shared
            # readiness check below still requires a bare, quiet prompt.
            if not pane or hit.get("waitingOnTool") or hit.get("customerTurnInFlight") \
                    or hit.get("paneDead") or hit.get("wallStatus") or hit.get("proactiveWalled"):
                continue
            # Historical context removed
            # Historical context removed
            if session.startswith(("customer-", "lead-", "customers-")) and not hit.get("authDead"):
                continue
            if _lifecycle_owns_session(session):
                continue
        else:
            # A managed exhausted home belongs to the wall-resume drain. Its
            # quiet panes are phased there; healthy load balancing is serial.
            if _claude_home_wall_latch(state, home, now):
                continue
            values = usage.get(home)
            known = [value for value in values or () if value is not None]
            if not pane or not known or max(known) < threshold or not accounts.get(home):
                continue
            # Historical context removed
            # evidence; keep these sessions outside proactive rebalance.
            if session.startswith(("customer-", "lead-", "customers-")):
                continue
            if session in excluded or any(session.startswith(prefix) for prefix in excluded):
                continue
            if hit.get("waitingOnTool") or hit.get("customerTurnInFlight") or hit.get("paneDead") \
                    or hit.get("authDead") or hit.get("wallStatus") or hit.get("proactiveWalled"):
                continue
        pane_state = (state.get("claudePanes") or {}).get(pane) or {}
        if pane_state.get("lastRebalanceAt") is not None and \
                now - float(pane_state["lastRebalanceAt"]) < (1800 if evacuate else 21600):
            continue
        if pane_state.get("rebalanceRefusedAt") is not None and \
                now - float(pane_state["rebalanceRefusedAt"]) < 1800:
            continue
        capture = str(hit.get("screenCapture") or "")
        if not _claude_current_footer(capture) and not PANE_IDLE_PROMPT_RE.search(capture):
            continue
        if inventory is None:
            inventory = inventory_source()
            if not isinstance(inventory, dict):
                return []
        source, sid = claude_resume_uuid(hit, watcher, log, inventory)
        if not sid or not CLAUDE_UUID_RE.fullmatch(sid):
            continue
        readiness = _claude_resume_readiness(
            capture, str(hit.get("pid") or ""), False,
            home, sid, inventory, agent_pid=str(hit.get("claudePid") or hit.get("agentPid") or ""),
            expected_pane_pid=str(hit.get("pid") or ""),
            expected_agent_pid=str(hit.get("claudePid") or hit.get("agentPid") or ""),
            expected_agent_started_at=hit.get("agentStartedAt"),
            expected_session=session, expected_window_id=str(hit.get("windowId") or ""),
            expected_tmux_pane=pane)
        if not readiness.ready or _claude_inplace_draft(capture) != "":
            continue
        # An unmanaged home has no lane binding; its account is matched by the
        # public OAuth label instead (same as the unmanaged audit's pairing).
        source_digest = "" if evacuate else str(
            ((state.get("claudeLaneBindings") or {}).get(home) or {}).get("digest") or "")
        if not evacuate and (not source_digest or
                             (hit.get("accountDigest") and hit["accountDigest"] != source_digest)):
            continue
        source_email = _claude_home_oauth_email(home) if evacuate else ""
        candidates = []
        for target, account in accounts.items():
            percent = usage.get(target)
            if target == home or not percent or None in percent or max(percent) >= threshold \
                    or max(percent) > target_max or not _claude_resume_target_admissible(result, account) \
                    or _claude_target_reserved(target, config) \
                    or not _claude_permission_settings_match(home, target) \
                    or not _claude_resume_peer_identity(state, target, account.account_id, source_digest) \
                    or not _claude_automatic_replacement_home_ready(target)[0] \
                    or _claude_home_login_dead(state, target) \
                    or not _claude_history_transfer_preflight(dict(hit, sessionId=sid), target):
                continue
            other_account = not (source_email and _claude_home_oauth_email(target) == source_email)
            candidates.append((other_account, max(percent), target))
        if not candidates:
            if evacuate:
                pane_state = state.setdefault("claudePanes", {}).setdefault(pane, {})
                last = number(pane_state.get("evacuationNoTargetAt"))
                if last is None or now - last >= 3600:
                    pane_state["evacuationNoTargetAt"] = now
                    _increment_operational_counter(state, "claude_evacuation_no_target")
                    log.write("Claude evacuation deferred pane=%s session=%s from=%s: no managed "
                              "target passes the move checks" % (pane, session or "unknown", home),
                              "WARN")
            continue
        _, _, target = min(candidates)
        shadow = ((not enforce or _resume_mode(config) != "enforce") if evacuate else
                  (mode == "shadow" or not enforce or _resume_mode(config) != "enforce"))
        proposal = "%s|%s" % (pane, target)
        last_shadow = number(pane_state.get("rebalanceShadowAt"))
        if (shadow and pane_state.get("rebalanceShadowProposal") == proposal
                and last_shadow is not None and now - last_shadow < 3600):
            continue
        source_transcript = _claude_exact_transcript(home, sid)
        if source_transcript is None:
            continue
        try:
            # History must remain readable for the exact-UUID handoff. Its
            # unclosed background launches are obligations, not live work.
            # Fresh process and screen readiness above decide whether a move
            # may stop anything currently running.
            with source_transcript.open("rb"):
                pass
        except OSError:
            continue
        if shadow:
            if (pane_state.get("rebalanceShadowProposal") != proposal or
                    last_shadow is None or now - last_shadow >= 3600):
                log.write("SHADOW %s would move pane=%s from=%s to=%s" % (
                    "unmanaged evacuation" if evacuate else "rebalance", pane, home, target))
                key = "%s|%s|%s|%s" % (pane, sid, home, target)
                recorded = append_wall_event(CONFIG_ROOT / "walls.jsonl", {
                    "event": "unmanaged-evacuation-shadow" if evacuate else "rebalance-shadow",
                    "episode": "rebalance|" + key,
                    "at": now, "pane": pane, "session": session, "uuid": sid,
                    "sourceHome": home, "targetHome": target})
                if recorded:
                    pane_state = state.setdefault("claudePanes", {}).setdefault(pane, {})
                    pane_state["rebalanceShadowAt"] = now
                    pane_state["rebalanceShadowProposal"] = proposal
            return []
        before = set((state.get("claudeReplacementReservations") or {}))
        moved = _start_claude_inplace_move(dict(hit, rebalance=True, unmanagedEvacuation=evacuate,
                                                loginDeadHome=login_dead),
                                           sid, target, config, state, now, log, inventory_source)
        if moved and evacuate:
            _increment_operational_counter(state, "claude_unmanaged_evacuations")
            state.setdefault("claudePanes", {}).setdefault(pane, {})["lastRebalanceAt"] = now
            log.write("Claude unmanaged evacuation dispatched pane=%s session=%s uuid=%s "
                      "from=%s to=%s paneLoginDead=%s homeLoginDead=%s" % (
                          pane, session or "unknown", sid, home, target,
                          "yes" if hit.get("authDead") else "no", "yes" if login_dead else "no"))
        for attempt_id, reservation in (state.get("claudeReplacementReservations") or {}).items():
            if attempt_id in before or not isinstance(reservation, dict) or not reservation.get("rebalance") \
                    or not number(reservation.get("launchDispatchedAt")):
                continue
            existing_pane = (state.get("claudePanes") or {}).get(pane)
            if isinstance(existing_pane, dict):
                existing_pane["lastRebalanceAt"] = now
            recorded = append_wall_event(CONFIG_ROOT / "walls.jsonl", {
                "event": "rebalance-dispatched", "episode": "rebalance|" + str(attempt_id),
                "at": float(reservation["launchDispatchedAt"]), "pane": pane,
                "session": session, "uuid": sid, "sourceHome": home,
                "targetHome": target,
                "actionKind": str(reservation.get("actionKind") or "proactive-cutover"),
                "actor": "daemon"})
            reservation["rebalanceLedgerDispatched"] = bool(recorded)
        if not moved:
            pane_state = state.setdefault("claudePanes", {}).setdefault(pane, {})
            reason = str(pane_state.get("rebalanceDeferredReason") or "move-refused")
            refusal = "%s|%s|%s|%s" % (sid, home, target, reason)
            if pane_state.get("rebalanceRefusalKey") != refusal:
                recorded = append_wall_event(CONFIG_ROOT / "walls.jsonl", {
                    "event": "rebalance-refused", "episode": "rebalance|" + refusal,
                    "at": now, "pane": pane, "session": session, "uuid": sid,
                    "sourceHome": home, "targetHome": target, "reason": reason})
                if recorded:
                    pane_state["rebalanceRefusalKey"] = refusal
                    pane_state["rebalanceRefusedAt"] = now
            else:
                pane_state["rebalanceRefusedAt"] = now
        return ["%s->%s@%s" % (pane, pane, target)] if moved else []
    return []

def _claude_wall_dialog_escape(
    hit: Dict[str, Any], pane: str, session_id: str, capture: str,
    state: Dict[str, Any], now: float, log: Log,
    inventory_source: Callable[[], Dict[str, Dict[str, Any]]],
    refuse_move: Callable[..., bool], *, kind: str, modal_state: str,
    state_key: str, token_lines: Sequence[str], counter: Optional[str], label: str,
    after_dismiss: Optional[Callable[[], bool]] = None,
) -> bool:
    """Compatibility entry point for the guarded wall-dialog Escape."""

    return guarded_claude_wall_dialog_escape(
        hit, pane, session_id, capture, state, now, log, inventory_source,
        refuse_move, kind=kind, modal_state=modal_state, state_key=state_key,
        token_lines=token_lines, counter=counter, label=label,
        after_dismiss=after_dismiss, legacy=sys.modules[__name__],
    )

def resume_claude_panes(
    hits: Sequence[Dict[str, Any]], result: PolicyResult, config: Dict[str, Any],
    state: Dict[str, Any], now: float, enforce: bool, log: Log,
    landed_account: Optional[str] = None,
    inventory_source: Optional[Callable[[], Dict[str, Dict[str, Any]]]] = None,
    control_lock: Optional["ControlLock"] = None,
    selection_snapshot: Optional[ProviderSnapshot] = None,
    tick_started_at: Optional[float] = None,
) -> List[str]:
    """Replace a walled Claude pane only with a process-pinned session UUID."""

    moved: List[str] = []
    spread_occupancy: Dict[str, int] = {}
    spread_reservation_ids: set = set()
    def refuse_global(skipped: Sequence[Dict[str, Any]], code: str) -> None:
        signatures = _configured_signatures(
            config, "claudeWallSignatures", DEFAULT_CLAUDE_WALL_SIGNATURES)
        for candidate in skipped:
            pane = str(candidate.get("pane") or "")
            capture = str(candidate.get("screenCapture") or "")
            home = str(candidate.get("home") or "")
            latch = _claude_home_wall_latch(state, home, now)
            binding = (state.get("claudeLaneBindings") or {}).get(home) or {}
            reset = number((latch or {}).get("resetAt"))
            latched = bool(
                isinstance(latch, dict) and latch.get("accountDigest")
                and latch.get("accountDigest") == binding.get("digest")
                and reset is not None and reset > now + 1800
                and _claude_latch_walls_capture(latch, capture))
            if pane and ((_claude_wall_match(capture, signatures) if capture else None)
                         or latched):
                _claude_wall_move_refusal(
                    state, log, pane, str(candidate.get("sessionId") or ""), code)

    requested = _resume_subject(config)
    if requested:
        refuse_global(
            [hit for hit in hits if not _resume_subject_matches(hit, requested)],
            "resume-subject-filtered")
        hits = [
            hit for hit in hits if _resume_subject_matches(hit, requested)
        ]
    # The tick's lock phase only queues this executor.  No process or tmux
    # observation is trustworthy enough to justify holding the machine-wide
    # control capability for as long as replacement startup can take.
    if _has_control_lock(control_lock):
        refuse_global(hits, "resume-control-lock-held")
        return moved
    watcher = config.get("watcher", {})
    if not watcher.get("autoResume", True):
        refuse_global(hits, "auto-resume-disabled")
        return moved
    old_phased_ids = {key for key, value in
                      (state.get("claudeReplacementReservations") or {}).items()
                      if isinstance(value, dict) and value.get("phasedIdle")
                      and value.get("status") not in ("inplace-completed", "inplace-refused")}
    reconcile_claude_replacement_reservations(
        state, log, now, inventory_source=inventory_source,
        skip_attempt_ids=old_phased_ids,
    )
    # Reconciliation already commits its confirmed receipt deltas.
    counter_before = {
        name: int((state.get("operationalCounters") or {}).get(name, 0))
        for name in _CLAUDE_RESUME_COUNTERS
    }
    incidents_before = copy.deepcopy(state.get("incidents") or {})
    auto_resumes_before = int(state.get("claudeAutoResumes", 0))
    wall_signatures = _configured_signatures(
        config, "claudeWallSignatures", DEFAULT_CLAUDE_WALL_SIGNATURES
    )
    panes = state.setdefault("claudePanes", {})
    # Historical context removed
    # whose last turn was rejected is someone waiting now; idle panes on a
    # spent account drain at their own steady rate and never delay it.
    wall_dispatches = {"stuck": 0, "idle": 0}
    # The tick can admit the same quiet account-wall pane through a proactive
    # queue, a stale visible-wall hit, or structured account evidence. Phase
    # by the pane's actual idle shape rather than its admission marker.
    phase_idle = sum(
        not hit.get("paneDead") and not hit.get("authDead")
        and _claude_wall_match(
            str(hit.get("screenCapture") or ""), wall_signatures) is None
        and number(hit.get("transcriptWallTimestamp")) is None
        and number((hit.get("transcriptRejection") or {}).get("at")) is None
        and _claude_pane_idle_or_stuck_draft(
            hit, str(hit.get("screenCapture") or ""))
        for hit in hits) >= 2
    phased_records = []
    cap_class = "idle"
    # The scan can consume the whole tick period; idle admission starts here.
    drain_started_at = time.monotonic()
    stuck_seen: Dict[str, str] = {}
    stuck_reasons: Dict[str, str] = {}
    deferred_summary: Dict[str, int] = {}

    def wall_cap_available(target_home: Optional[str]) -> bool:
        return (cap_class != "idle" or
                time.monotonic() - drain_started_at < CLAUDE_WALL_IDLE_TICK_SECONDS) and \
            wall_dispatches[cap_class] < (
            CLAUDE_WALL_STUCK_MOVES_PER_TICK if cap_class == "stuck"
            else CLAUDE_WALL_IDLE_MOVES_PER_TICK)

    def wall_cap_dispatch(target_home: Optional[str]) -> None:
        wall_dispatches[cap_class] += 1

    def wall_age(item: Tuple[int, Dict[str, Any]]) -> Tuple[int, float, int]:
        # A pane that shows its wall is stuck now; an idle pane on a walled
        # account loses nothing by waiting, even without a proactive marker.
        # Serve stuck panes first, longest-waiting first. wallHitAt moves
        # forward with new banners, so the earliest observation is its age.
        index, hit = item
        capture = str(hit.get("screenCapture") or "")
        stuck = bool(
            _claude_wall_match(capture, wall_signatures) is not None
            or number(hit.get("transcriptWallTimestamp")) is not None
            or number((hit.get("transcriptRejection") or {}).get("at")) is not None
            or not _claude_pane_idle_or_stuck_draft(hit, capture)
        )
        pane_state = panes.get(str(hit.get("pane") or "")) or {}
        first = pane_state.get("wallFallbackFirstObserved") or {}
        observed = [value for value in (
            number(pane_state.get("wallHitAt")),
            number(first.get("at")),
            number(hit.get("wallAt"))) if value is not None]
        return (0 if stuck else 1,
                min(observed) if observed else now, index)

    hits = [hit for _, hit in sorted(enumerate(hits), key=wall_age)]
    debounce = max(600.0, _cfg_num(watcher, "debounceSeconds", 600))
    mode = _resume_mode(config)
    lifecycle_owners = (_lifecycle_active_owners()
                        if any(hit.get("subscriptionUnusable") for hit in hits) else set())
    shared_inventory: Optional[Dict[str, Dict[str, Any]]] = None
    shared_marker: Optional[Tuple[int, int]] = None
    # Shadow and dry-run ticks decide read-only: never materialize history
    # into a target home before the decision exits without acting.
    materialize_history = mode != "shadow" and bool(enforce)
    for hit in hits:
        # A selection supplied by the tick is a starting point, not mutable
        # state.  One hit may need a local fallback; it must not redirect a
        # later, unrelated hit in this same tick.
        hit_landed_account = landed_account
        independent_target = False
        pane = str(hit.get("pane") or "")
        if not pane:
            continue
        if hit.get("subscriptionUnusable") and (
                lifecycle_owners is None
                or str(hit.get("session") or "") in lifecycle_owners):
            log.write("Claude subscription resume skipped lifecycle ownership pane=%s session=%s"
                      % (pane, hit.get("session")), "WARN")
            continue
        if not _subscription_unusable_move_allowed(hit, state, now, log):
            continue
        pane_state = panes.setdefault(pane, {})
        capture = str(hit.get("screenCapture") or "")
        live_wall = _claude_wall_match(capture, wall_signatures) if capture else None
        source_home = str(hit.get("home") or "")
        structured_wall = _claude_signal_wall(hit, now, state) if not live_wall else None
        if structured_wall is not None:
            episode = [hit.get("sessionId"), hit.get("agentPid"),
                       hit.get("agentStartedAt"), structured_wall[0], structured_wall[1]]
            if pane_state.get("structuredWallLogEpisode") != episode:
                log.write("Claude wall structured pane=%s window=%s resets=%s" % (
                    pane, structured_wall[0], datetime.fromtimestamp(
                        structured_wall[1], timezone.utc).isoformat()))
                pane_state["structuredWallLogEpisode"] = episode
        else:
            pane_state.pop("structuredWallLogEpisode", None)
        wall_latch = _claude_home_wall_latch(state, source_home, now)
        binding = (state.get("claudeLaneBindings") or {}).get(source_home) or {}
        latch_reset = number((wall_latch or {}).get("resetAt"))
        usage_wall_reset = number(hit.get("usageWallResetAt"))
        walled_home = bool(
            isinstance(wall_latch, dict)
            and wall_latch.get("accountDigest")
            and wall_latch.get("accountDigest") == binding.get("digest")
            and latch_reset is not None and latch_reset > now + 1800
            and _claude_latch_walls_capture(wall_latch, capture)
        ) or bool(
            hit.get("proactiveWalled") and usage_wall_reset is not None
            and usage_wall_reset > now + 1800
        )
        # A scan hit (a stale or unrecognized banner) on a walled home is an
        # idle session stuck on that account exactly like a proactive hit:
        # without this it took the non-wall path, which needs the transcript
        # already present in a target (drill %4005, 2026-11-10 17:02Z).
        idle_on_walled_home = False
        # A short account block is waited out, as for a banner near its reset.
        account_wall = bool(hit.get("accountStateWall")
                            and (number(hit.get("resetsAt")) or 0.0)
                            > now + CLAUDE_USAGE_WALL_MIN_RESET_SECONDS)
        if (walled_home or account_wall) and not hit.get("proactiveWalled") \
                and live_wall is None and structured_wall is None:
            walked = _claude_tui_status_walk(capture.splitlines()[-CLAUDE_WALL_CAPTURE_LINES:])
            idle_on_walled_home = bool(
                walked.prompt_index is not None and walked.spinner_index is None
                and (PANE_IDLE_PROMPT_RE.fullmatch(walked.prompt) is not None
                     or _claude_stuck_draft(hit, capture)))
        current_wall = bool(live_wall or structured_wall
                            or (account_wall and idle_on_walled_home)
                            or (walled_home and (hit.get("proactiveWalled")
                                                 or idle_on_walled_home)))
        rejection_at = number((hit.get("transcriptRejection") or {}).get("at"))
        # Account and status-line quota evidence establishes the source wall;
        # it does not mean the quiet pane has a rejected turn to rescue.
        cap_class = "stuck" if (
            live_wall or number(hit.get("transcriptWallTimestamp")) is not None
            or rejection_at is not None
            or not _claude_pane_idle_or_stuck_draft(hit, capture)) else "idle"
        reason_session_id = str(hit.get("sessionId") or "")
        if cap_class == "stuck":
            stuck_seen[pane] = reason_session_id
        def defer_wall(code: str, detail: str = "") -> None:
            if current_wall:
                _claude_wall_move_refusal(
                    state, log, pane, reason_session_id, code, detail)

        def defer_wall_cap() -> None:
            if (pane_state.get("resumeDeferredReason"),
                    pane_state.get("resumeDeferredSessionId")) != (
                    "wall-move-cap", reason_session_id):
                log.write("Claude wall move queued pane=%s uuid=%s reason=wall-move-cap"
                          % (pane, reason_session_id or "unknown"))
            pane_state["resumeDeferredReason"] = "wall-move-cap"
            pane_state["resumeDeferredSessionId"] = reason_session_id
            _one_decision_note_legacy_refusal(pane, "wall-move-cap")
            _increment_operational_counter(state, "wall_move_cap_deferred")

        if (structured_wall is not None and _claude_signal_progress_after(
                hit, pane_state, structured_wall[2], now, state)):
            defer_wall("structured-wall-stale")
            continue

        if not current_wall:
            pane_state.pop("resumeDeferredReason", None)
            pane_state.pop("resumeDeferredSessionId", None)
            pane_state.pop("wallFallbackFirstObserved", None)
        else:
            first = pane_state.get("wallFallbackFirstObserved")
            if (not isinstance(first, dict)
                    or first.get("sessionId") != str(hit.get("sessionId") or "")):
                obligation = pane_state.get("wallRecoveryObligation") or {}
                observed = (number(obligation.get("hitAt"))
                            if obligation.get("sessionId") == hit.get("sessionId")
                            else None)
                pane_state["wallFallbackFirstObserved"] = {
                    "sessionId": str(hit.get("sessionId") or ""),
                    "at": min(now, observed) if observed is not None else now,
                }
        post_dialog_structured_recovery = bool(
            hit.get("postDialogStructuredRecovery")
        )
        structured_idle_recovery = bool(hit.get("structuredIdleRecovery"))
        cancelled_wait_recovery = bool(hit.get("cancelledWait"))
        if (
            not hit.get("authDead")
            and capture
            and hit.get("wallStatus")
            and live_wall is None and not walled_home and structured_wall is None
            and not (account_wall and idle_on_walled_home)
            and not post_dialog_structured_recovery
            and not structured_idle_recovery
            and not cancelled_wait_recovery
        ):
            defer_wall("source-wall-not-current")
            continue
        shadow_session_id = str(hit.get("sessionId") or "")
        shadow_remedy = ""
        if mode == "shadow" and (
            (sys.platform.startswith("linux") and hit.get("session"))
            or shadow_session_id
        ):
            shadow_remedy = _resume_manual_remedy(
                "claude", hit, shadow_session_id
            )
            pane_state["shadowManualRemedy"] = shadow_remedy
        urgent_current_wall = bool(mode == "enforce" and enforce and current_wall)
        if current_wall and not urgent_current_wall:
            defer_wall("resume-enforce-disabled")
        if (not urgent_current_wall and
                now - float(pane_state.get("lastResumeAt", 0.0)) < debounce):
            defer_wall("resume-debounce")
            if mode == "shadow":
                _shadow_resume(
                    state, log, "block", hit, shadow_session_id,
                    str(hit.get("home") or ""), "?", ["debounce"], blocked=True,
                )
            continue
        # Read-only per-hit decisions share one process snapshot until a
        # dispatch changes the process table (one /proc walk per pane made a
        # tick with ~100 unmovable panes take minutes). Every action below
        # still takes its own fresh inventory as proof.
        snapshot_marker = (len(moved), len(state.get("claudeReplacementReservations") or {}))
        if shared_inventory is None or shared_marker != snapshot_marker:
            shared_inventory = inventory_source() if inventory_source is not None else {}
            shared_marker = snapshot_marker
        inventory = shared_inventory
        source, session_id = claude_resume_uuid(hit, watcher, log, inventory)
        if session_id is None and _claude_exited_source_admissible(
            hit, inventory, capture, str(hit.get("sessionId") or ""),
            str(hit.get("wallStatus") or "") or None,
        ):
            session_id = str(hit["sessionId"])
            source = "exited-exact-transcript"
        if session_id:
            reason_session_id = session_id
        if current_wall and session_id:
            first = pane_state.get("wallFallbackFirstObserved") or {}
            if first.get("sessionId") != session_id:
                first_at = number(first.get("at")) if not first.get("sessionId") else None
                pane_state["wallFallbackFirstObserved"] = {
                    "sessionId": session_id,
                    "at": min(now, first_at) if first_at is not None else now,
                }
        selection_hit = dict(hit, sessionId=session_id or hit.get("sessionId"),
                             resumeOccupancy=spread_occupancy,
                             resumeOccupancyReservations=spread_reservation_ids)
        selection_hit["resumeInventory"] = inventory
        if (hit.get("modelScopedWall") and urgent_current_wall
                and (live_wall is not None or structured_wall is not None or account_wall)
                and not hit.get("paneDead") and not hit.get("authDead")
                and not config.get("_allocationMigration")):
            # Only this model's weekly window is full and the account still has
            # capacity: another home does not help and waiting is days. Relaunch
            # the same session in the same home on Opus.
            if not session_id:
                defer_wall("source-uuid-unavailable")
                continue
            if not wall_cap_available(source_home):
                defer_wall_cap()
                continue
            wall_cap_dispatch(source_home)
            if _start_claude_inplace_move(
                    dict(hit, sessionId=session_id, modelSwitch=True,
                         modelOverride=CLAUDE_MODEL_SWITCH_TARGET),
                    session_id, source_home, config, state, now, log,
                    inventory_source or _system_claude_inventory_source):
                moved.append("%s->%s@%s" % (pane, pane, source_home))
                _increment_operational_counter(state, "claude_model_switches_dispatched")
                pane_state = state.setdefault("claudePanes", {}).setdefault(pane, {})
                pane_state.pop("resumeDeferredReason", None)
                pane_state.pop("resumeDeferredSessionId", None)
                pane_state.pop("wallFallbackFirstObserved", None)
            continue
        hit_account = str(hit.get("accountId") or _claude_hit_account_id(
            str(hit.get("home") or ""), ProviderSnapshot("claude", "", tuple()), config
        ) or "")
        landed_evaluation = next(
            (
                item for item in result.accounts
                if item.account_id == hit_landed_account
            ),
            None,
        )
        landed_admissible = bool(
            landed_evaluation is not None
            and _claude_resume_target_admissible(result, landed_evaluation)
        )
        landed_last_resort = bool(
            hit_landed_account
            and hit_landed_account != hit_account
            and hit_landed_account not in result.next_state.auth_dead_accounts.get("claude", {})
            and hit_landed_account not in result.next_state.exhausted
            and any(
                isinstance(decision, SwitchDecision)
                and decision.reason == "confirmed-wall target=last-resort"
                and decision.to_account_id == hit_landed_account
                and decision.from_account_id == hit_account
                for decision in result.decisions
            )
        )
        homes = {
            str(index): home
            for index, home in enumerate(resolve_claude_homes(config), 1)
        }
        target_deferrals: List[str] = []

        def automatic_target_ready(account_id: str) -> bool:
            """Check only the respawn-only target prerequisite for this pane."""

            # Unpinned global-home recovery retains its existing safety path;
            # there is no separate interactive home being created there.
            if not homes:
                return True
            target_home = homes.get(account_id)
            if target_home is None:
                return False
            if urgent_current_wall and any(
                isinstance(entry, dict) and entry.get("kind") == "pane"
                and entry.get("originalPaneId") == pane
                and entry.get("sessionId") == session_id
                and entry.get("targetHome") == target_home
                and not entry.get("sourceUntouched")
                and now - float(entry.get("reservedAt") or 0) < 86400
                for entry in (state.get("claudeReplacementReservations") or {}).values()
            ):
                target_deferrals.append("target-recently-tried-for-this-session")
                return False
            if urgent_current_wall and account_id in _claude_walled_slots(config, state, now):
                target_deferrals.append("target-account-walled")
                return False
            if _claude_home_login_dead(state, target_home):
                target_deferrals.append("target-home-login-dead")
                return False
            if _claude_target_reserved(target_home, config):
                target_deferrals.append("target-home-reserved")
                return False
            ready, reason = _claude_automatic_replacement_home_ready(target_home)
            if ready and not (
                    _claude_resume_history_ready(
                        selection_hit, target_home, state, materialize=False)
                    or (urgent_current_wall and not config.get("_allocationMigration")
                        and _claude_history_transfer_preflight(selection_hit, target_home))):
                ready, reason = False, (
                    "source-session-history-pending"
                    if _claude_source_transcript_pending(selection_hit) else
                    "target-exact-session-history-unavailable: "
                    "transcript is absent or differs from source in this target home")
            if not ready:
                target_deferrals.append(reason)
            return ready

        def select_independent_target() -> bool:
            """Replace an unsuitable generic landing with the proved local peer."""

            nonlocal hit_landed_account, independent_target, landed_evaluation
            nonlocal landed_admissible, landed_last_resort
            independent = _independent_claude_resume_target(
                result, config, selection_hit, selection_snapshot, state, now,
                deferral_reasons=target_deferrals,
                allow_post_exit_transfer=(urgent_current_wall and
                                          not config.get("_allocationMigration")),
            )
            if independent is None:
                return False
            hit_landed_account = independent.account_id
            independent_target = True
            landed_evaluation = independent
            landed_admissible = True
            # A locally selected target is never a policy last-resort.  In
            # particular, a Fable wall must retain fresh capacity proof below.
            landed_last_resort = False
            return True

        if urgent_current_wall and selection_snapshot is not None:
            select_independent_target()

        if not (
            hit_landed_account
            and hit_landed_account != hit_account
            and (landed_admissible or landed_last_resort)
            and _claude_permission_settings_match(
                str(hit.get("home") or ""), homes.get(hit_landed_account, ""),
            )
            and automatic_target_ready(hit_landed_account)
        ):
            if not select_independent_target():
                target_reason = (
                    target_deferrals[0]
                    if target_deferrals else "no-eligible-automatic-replacement-target"
                )
                defer_wall(target_reason)
                if not current_wall:
                    pane_state["resumeDeferredReason"] = target_reason
                    _one_decision_note_legacy_refusal(pane, target_reason)
                if target_reason.startswith("target-exact-session-history-unavailable:"):
                    pane_state["resumeDeferredSessionId"] = str(selection_hit.get("sessionId") or "")
                deferred_summary[target_reason] = deferred_summary.get(target_reason, 0) + 1
                if mode == "shadow":
                    _shadow_resume(
                        state, log, "block", hit, str(hit.get("sessionId") or ""),
                        str(hit.get("home") or ""), "?", [target_reason],
                        blocked=True,
                    )
                continue
        if claude_wall_kind(hit.get("wallKind")) == "fable":
            floor = _claude_fable_floor(config)
            def fable_target_status() -> Tuple[Optional[AccountEvaluation], float, bool]:
                target_eval = landed_evaluation
                headroom = (
                    fable_headroom_percent(target_eval)
                    if target_eval is not None else 0.0
                )
                reserve_fallback = bool(
                    independent_target
                    and allocation_model_key(_claude_footer_model(capture)) == "fable"
                    and not config.get("_allocationMigration")
                    and headroom > 0.0
                    and (
                        headroom < floor
                        or not any(
                            item.account_id == hit_landed_account
                            and _claude_resume_target_admissible(result, item)
                            for item in result.accounts
                        )
                    )
                )
                return target_eval, headroom, reserve_fallback

            target_eval, headroom, reserve_fallback = fable_target_status()
            if (
                target_eval is None
                or headroom <= 0.0
                or (headroom < floor and not reserve_fallback)
            ):
                # A generic landing can be otherwise admissible while failing
                # the Fable reserve.  Let the existing independent picker try
                # a later fully proved peer before refusing this pane.
                if not independent_target and select_independent_target():
                    target_eval, headroom, reserve_fallback = fable_target_status()
            if (
                target_eval is None
                or headroom <= 0.0
                or (headroom < floor and not reserve_fallback)
            ):
                defer_wall("fable-headroom", "target=%s" % hit_landed_account)
                log.write(
                    "Claude pane %s resume refused: landed target %s holds "
                    "%.0f%% Fable headroom, below the %.0f%% floor"
                    % (pane, hit_landed_account or "?", headroom, floor),
                    "WARN",
                )
                if mode == "shadow":
                    _shadow_resume(
                        state, log, "block", hit,
                        str(hit.get("sessionId") or ""),
                        str(hit.get("home") or ""), str(hit_landed_account),
                        ["fable-headroom"], blocked=True,
                    )
                continue
            landing_ok, landing_reason, landing_headroom = (
                _claude_landing_fable_headroom(
                    selection_snapshot, state, config,
                    str(hit_landed_account), now,
                    minimum_fable_headroom=0.0 if reserve_fallback else None,
                    recovery_capacity_policy=(
                        _claude_fable_recovery_policy(config)
                        if reserve_fallback else None
                    ),
                )
            )
            if not landing_ok and not independent_target and select_independent_target():
                target_eval, headroom, reserve_fallback = fable_target_status()
                if (
                    target_eval is not None
                    and headroom > 0.0
                    and (headroom >= floor or reserve_fallback)
                ):
                    landing_ok, landing_reason, landing_headroom = (
                        _claude_landing_fable_headroom(
                            selection_snapshot, state, config,
                            str(hit_landed_account), now,
                            minimum_fable_headroom=0.0 if reserve_fallback else None,
                            recovery_capacity_policy=(
                                _claude_fable_recovery_policy(config)
                                if reserve_fallback else None
                            ),
                        )
                    )
            if not landing_ok:
                defer_wall("landing-fable-headroom", str(landing_reason))
                log.write(
                    "Claude pane %s resume refused: landing-fable-headroom "
                    "target=%s reason=%s headroom=%.0f%% floor=%.0f%%"
                    % (
                        pane, hit_landed_account or "?", landing_reason,
                        landing_headroom, floor,
                    ),
                    "WARN",
                )
                if mode == "shadow":
                    _shadow_resume(
                        state, log, "block", hit,
                        str(hit.get("sessionId") or ""),
                        str(hit.get("home") or ""), str(hit_landed_account),
                        ["landing-fable-headroom"], blocked=True,
                    )
                continue
        target_home = homes.get(hit_landed_account) if hit_landed_account else None
        if homes and target_home is None:
            defer_wall("target-home-missing")
            log.write(
                "Claude pane %s resume deferred: landed target has no configured home"
                % pane,
                "WARN",
            )
            if mode == "shadow":
                _shadow_resume(
                    state, log, "block", hit, str(hit.get("sessionId") or ""),
                    str(hit.get("home") or ""), str(hit_landed_account),
                    ["target-home-missing"], blocked=True,
                )
            continue
        in_place_wall = (mode == "enforce" and enforce and target_home and
                not hit.get("paneDead") and not hit.get("authDead") and
                not config.get("_allocationMigration") and
                current_wall)
        if in_place_wall and _claude_history_transfer_preflight(selection_hit, target_home):
            if not wall_cap_available(target_home):
                defer_wall_cap()
                continue
            move_hit = dict(hit, sessionId=session_id,
                            proactiveWalled=bool(cap_class == "idle" and
                                                 (walled_home or account_wall or structured_wall)
                                                 and live_wall is None),
                            structuredWall=bool(structured_wall),
                            # Its transcript ends in a rejection with no
                            # progress since: the pending turn needs the handoff.
                            wallPendingTurn=bool(
                                hit.get("wallPendingTurn")
                                or (idle_on_walled_home
                                    and (number(hit.get("transcriptWallTimestamp")) is not None
                                         or number((hit.get("transcriptRejection") or {})
                                                   .get("at")) is not None))))
            if (account_wall or (structured_wall and cap_class == "idle")) \
                    and move_hit.get("usageWallResetAt") is None:
                # The account state that made this a wall also proves the
                # source wall to the mover (no screen banner, maybe no latch yet).
                move_hit["usageWallResetAt"] = (
                    structured_wall[1] if structured_wall else hit.get("resetsAt"))
            # A stuck pane with no readable banner (structured wall, a
            # helper-less or unknown rejection row, a one-line draft) moves as
            # the idle pane it is, through the strict idle authorization, in
            # this tick: never through the banner-bound reactive path (drill
            # %4054, 2026-11-11 00:37Z: source-wall-not-current, then the
            # fallback's wall-or-walled-home refused its draft).
            stuck_route = bool(
                cap_class == "stuck" and live_wall is None
                and not hit.get("modelScopedWall")
                and (structured_wall is not None or walled_home or account_wall)
                and _claude_pane_idle_or_stuck_draft(dict(hit, structuredWall=bool(
                    structured_wall)), capture))
            if stuck_route:
                move_hit["proactiveWalled"] = True
                move_hit["wallPendingTurn"] = True
                if move_hit.get("usageWallResetAt") is None:
                    move_hit["usageWallResetAt"] = (
                        structured_wall[1] if structured_wall is not None
                        else latch_reset if walled_home else hit.get("resetsAt"))
            if (allocation_model_key(_claude_wall_model(hit)) == "fable"
                    and _claude_fable_window_full(_claude_fresh_slot_windows(
                        selection_snapshot, config, target_home, now), now) is not None):
                move_hit["modelOverride"] = CLAUDE_MODEL_SWITCH_TARGET
            reservations_before = set((state.get("claudeReplacementReservations") or {}))
            first = pane_state.get("wallFallbackFirstObserved") or {}
            first_at = number(first.get("at"))
            fallback_due = now - (first_at if first_at is not None else now) >= max(
                0.0, _cfg_num(watcher, "wallFallbackSeconds", 180.0))
            move_source = inventory_source or _system_claude_inventory_source
            if not session_id:
                defer_wall("source-uuid-unavailable")
                continue
            if stuck_route:
                fallback_due = False  # the strict idle path, not the banner fallback
            if fallback_due and cap_class == "stuck":
                wall_cap_dispatch(target_home)
                did_move = _start_claude_inplace_move(
                    move_hit, session_id, target_home, config, state, now, log,
                    move_source, fallback=True)
            else:
                wall_cap_dispatch(target_home)
                did_move = _start_claude_inplace_move(
                    move_hit, session_id, target_home, config, state, now, log,
                    move_source, defer_completion=phase_idle and cap_class == "idle")
                if did_move and phase_idle and cap_class == "idle":
                    records = state.get("claudeReplacementReservations") or {}
                    phased_records.extend(records[key] for key in records.keys() - reservations_before)
                pending_source_exit = any(
                    isinstance(entry, dict)
                    and entry.get("originalPaneId") == pane
                    and entry.get("sessionId") == session_id
                    and entry.get("status") in (
                        "inplace-source-exit-pending", "inplace-launch-dispatched",
                        "inplace-handoff-pending", "inplace-draft-pending",
                        "inplace-source-exit-uncertain")
                    for entry in (state.get("claudeReplacementReservations") or {}).values()
                )
                if not did_move and cap_class == "stuck" and not pending_source_exit and not stuck_route and not (
                    structured_wall is not None and live_wall is None
                ) and not move_hit.get("spendDialogHandled"):
                    if wall_cap_available(target_home):
                        wall_cap_dispatch(target_home)
                        did_move = _start_claude_inplace_move(
                            move_hit, session_id, target_home, config, state, now, log,
                            move_source, fallback=True)
                    else:
                        defer_wall_cap()
            if did_move:
                moved.append("%s->%s@%s" % (pane, pane, target_home))
                spread_occupancy[target_home] = spread_occupancy.get(target_home, 0) + 1
                spread_reservation_ids.update(
                    set((state.get("claudeReplacementReservations") or {})) - reservations_before)
                pane_state = state.setdefault("claudePanes", {}).setdefault(pane, {})
                pane_state.pop("resumeDeferredReason", None)
                pane_state.pop("resumeDeferredSessionId", None)
                pane_state.pop("wallFallbackFirstObserved", None)
            else:
                pane_state = state.setdefault("claudePanes", {}).setdefault(pane, {})
                if not pane_state.get("resumeDeferredReason"):
                    defer_wall("inplace-cutover-not-complete", target_home)
            continue
        if in_place_wall:
            defer_wall("history-transfer-preflight-failed")
        guards = ["landed-target", "target-home"]
        expected_wall = (
            str(hit.get("wallStatus") or "") or None
            if not hit.get("authDead") and not (
                post_dialog_structured_recovery or structured_idle_recovery
                or cancelled_wait_recovery
            ) else None
        )
        pane_state.pop("replacementSourceExited", None)
        initial_ready = _authorize_claude_resume_observation(
            capture, hit, pane_state, state, now, log, inventory,
            str(session_id or hit.get("sessionId") or ""), expected_wall,
            pane_dead=bool(hit.get("paneDead")),
            config={"watcher": watcher},
        )
        if session_id is None:
            defer_wall("source-uuid-unavailable")
            log.write("Claude AUTO-RESUME refused pane=%s: no validated pinned UUID" % pane, "ERROR")
            if mode == "shadow":
                _shadow_resume(
                    state, log, "block", hit, "", str(hit.get("home") or ""),
                    target_home or "active-global", guards + ["uuid-missing"],
                    blocked=True,
                )
            continue
        guards.append("uuid-pinned")
        if not initial_ready:
            defer_wall("source-readiness-unproven")
            if cap_class == "stuck" and not current_wall:
                stuck_reasons[pane] = "source-readiness-unproven"
            if mode == "shadow":
                _shadow_resume(
                    state, log, "block", hit, session_id,
                    str(hit.get("home") or ""), target_home or "active-global",
                    guards + ["current-idle-pinned=no"], blocked=True,
                )
            continue
        guards.extend(["current-idle", "no-children", "identity-pinned"])
        if mode == "shadow":
            shadow_remedy = _resume_manual_remedy("claude", hit, session_id)
            pane_state["shadowManualRemedy"] = shadow_remedy
        fingerprint = str(hit.get("fingerprint") or "")
        old_pids = {str(pid) for pid in hit.get("pids", [])}
        jsonl_path = str(hit.get("jsonlPath") or "") or None
        live = set(_live_claude_processes_with_uuid(
            session_id,
            jsonl_path,
            inventory,
        ))
        if live - old_pids:
            elsewhere_minutes = _cfg_num(
                watcher, "resumeOwnedElsewhereMinutes",
                RESUME_OWNED_ELSEWHERE_MINUTES,
            )
            owned_elsewhere = _recent_owned_elsewhere_reservation(
                state, session_id, fingerprint, now,
                elsewhere_minutes,
            )
            owned_claim = _owned_elsewhere_reservation(
                state, session_id, fingerprint,
            )
            if owned_elsewhere is None and owned_claim is not None:
                removed_holders = _cleanup_expired_owned_elsewhere_orphan(
                    state, owned_claim, live - old_pids, inventory, log,
                )
                if removed_holders:
                    live -= removed_holders
            recent_external = _recent_external_uuid_holder(
                live - old_pids, inventory, now, elsewhere_minutes,
            )
            if live - old_pids and (owned_elsewhere is not None or recent_external):
                defer_wall("uuid-owned-elsewhere", ",".join(sorted(live - old_pids)))
                _increment_operational_counter(
                    state, "resume_skipped_owned_elsewhere"
                )
                log.write(
                    "Claude AUTO-RESUME skipped pane=%s reason=owned-elsewhere "
                    "attempt=%s holders=%s"
                    % (
                        pane,
                        (owned_elsewhere or {}).get("attemptId") or "external",
                        ",".join(sorted(live - old_pids)),
                    )
                )
                continue
            if live - old_pids:
                defer_wall("uuid-live-elsewhere", ",".join(sorted(live - old_pids)))
                log.write("Claude AUTO-RESUME refused pane=%s: UUID is live elsewhere" % pane, "ERROR")
                _resume_failed(
                    "claude", hit, session_id,
                    "UUID live elsewhere pids=%s" % ",".join(sorted(live - old_pids)),
                    state, now, log, bool(config.get("_notifyEnabled", True)), control_lock,
                )
                if mode == "shadow":
                    _shadow_resume(
                        state, log, "block", hit, session_id,
                        str(hit.get("home") or ""), target_home or "active-global",
                        guards + ["uuid-live-elsewhere"], blocked=True,
                    )
                continue
        guards.append("uuid-not-live-elsewhere")
        session, window, old_window = (str(hit.get(key) or "") for key in ("session", "window", "windowId"))
        if not session or not window or not old_window:
            defer_wall("source-tmux-metadata-missing")
            log.write("Claude AUTO-RESUME refused pane=%s: tmux session/window metadata missing" % pane, "ERROR")
            if mode == "shadow":
                _shadow_resume(
                    state, log, "block", hit, session_id,
                    str(hit.get("home") or ""), target_home or "active-global",
                    guards + ["tmux-metadata-missing"], blocked=True,
                )
            continue
        guards.append("tmux-metadata")
        runtime_info = _inventory_claude_process_argv(
            str(hit.get("claudePid") or hit.get("agentPid") or ""), inventory,
        )
        inferred_model = _claude_footer_model(capture)
        command_parts = _claude_recovery_argv(
            runtime_info, session_id, capture, str(hit.get("home") or ""),
            target_home or str((Path.home() / ".claude").resolve()),
            # A bare --resume opens Claude's picker.  It may be converted to
            # an exact replay only when this normal-recovery decision already
            # independently proved the UUID from the live process receipt.
            allow_bare_resume_picker=(
                not config.get("_allocationMigration")
                and source in ("session-record", "jsonl-linux", "jsonl-macos")
            ),
        )
        if command_parts is None:
            defer_wall("runtime-settings-unproven")
            if not current_wall:
                pane_state["resumeDeferredReason"] = "runtime-settings-unproven"
                _one_decision_note_legacy_refusal(pane, "runtime-settings-unproven")
            log.write("Claude AUTO-RESUME deferred: runtime settings are not safely replayable", "WARN")
            if mode == "shadow":
                _shadow_resume(state, log, "block", hit, session_id,
                               str(hit.get("home") or ""), target_home or "active-global",
                               guards + ["runtime-settings-unproven"], blocked=True)
            continue
        pane_state.pop("resumeDeferredReason", None)
        pane_state.pop("resumeDeferredSessionId", None)
        if config.get("_allocationMigration"):
            info = runtime_info
            # Strict allocation shape validation must not replace the current
            # footer-pinned model and permission arguments established above.
            if _linux_allocation_resume_argv(info, session_id, inferred_model) is None or not hit.get("cwd"):
                defer_wall("allocation-source-argv-or-cwd-unproven")
                log.write("Claude allocation deferred: original argv/cwd is not safely replayable", "WARN")
                continue
            # Internal migrations must enter the same launch reservation path,
            # even when the original process used an absolute native executable.
            original_binary = command_parts[0]
            shim = str(Path.home() / ".local" / "bin" / "claude")
            command_parts[0] = shim
            if os.path.isabs(original_binary) and Path(original_binary).resolve() != Path(shim).resolve():
                command_parts = ["env", "SUBSWITCH_REAL_CLAUDE=" + original_binary] + command_parts

        if target_home:
            command_parts = ["env", "CLAUDE_CONFIG_DIR=%s" % target_home] + command_parts
        command = shlex.join(command_parts)
        wrapper_name = str(
            watcher.get("wrapperProgram") or DEFAULT_CLAUDE_WRAPPER_PROGRAM
        )
        pane_start = str(hit.get("paneStartCommand") or "")
        # Watcher-produced hits always carry this field. An empty tmux start
        # command still lacks the wrapper and is therefore the dangerous
        # direct-program shape; legacy injected callers that omit the field
        # retain the established placeholder-window path.
        try:
            pane_start_argv = shlex.split(pane_start)
        except ValueError:
            pane_start_argv = []
        first_program = Path(pane_start_argv[0]).name if pane_start_argv else ""
        bare_claude = (
            "paneStartCommand" in hit
            and first_program != Path(wrapper_name).name
        )
        action = "new-session" if bare_claude else "new-window"
        wrapper_command: Optional[str] = None
        replacement_session = ""
        if bare_claude:
            if not str(hit.get("tmuxSessionId") or ""):
                defer_wall("source-tmux-session-id-missing")
                log.write(
                    "Claude AUTO-RESUME refused pane=%s: stable tmux session id missing"
                    % pane,
                    "ERROR",
                )
                if mode == "shadow":
                    _shadow_resume(
                        state, log, "block", hit, session_id,
                        str(hit.get("home") or ""), target_home or "active-global",
                        guards + ["tmux-session-id-missing"], blocked=True,
                    )
                continue
            # A direct-Claude sole window disappears with its tmux session as
            # soon as Claude exits. Build the wrapped replacement as a separate
            # session first, then stop the old session and atomically reclaim
            # its name. There is always at least one live tmux window.
            wrapper = (
                wrapper_name
                if os.path.isabs(wrapper_name) and Path(wrapper_name).is_file()
                else shutil.which(wrapper_name)
            )
            if not wrapper:
                defer_wall("replacement-wrapper-unavailable", wrapper_name)
                log.write(
                    "Claude AUTO-RESUME refused pane=%s: wrapper %s unavailable"
                    % (pane, wrapper_name),
                    "ERROR",
                )
                open_incident(
                    state, "claude", pane, "resume-wrapper-missing", "unavailable",
                    "pane %s runs Claude without wrapper; %s is unavailable"
                    % (pane, wrapper_name),
                    "install %s for pane %s" % (wrapper_name, pane),
                    None, now, log, bool(config.get("_notifyEnabled", True)),
                    control_lock=control_lock,
                )
                if mode == "shadow":
                    _shadow_resume(
                        state, log, "block", hit, session_id,
                        str(hit.get("home") or ""), target_home or "active-global",
                        guards + ["wrapper-unavailable"], blocked=True,
                    )
                continue
            template = str(
                watcher.get("wrapperRecreateCommand")
                or DEFAULT_CLAUDE_WRAPPER_RECREATE_COMMAND
            )
            try:
                wrapper_command = template.format(
                    wrapper=shlex.quote(str(wrapper)),
                    session=shlex.quote(session),
                    command_b64=base64.b64encode(command.encode("utf-8")).decode("ascii"),
                )
            except (KeyError, ValueError) as error:
                defer_wall("replacement-wrapper-template-invalid", str(error))
                log.write(
                    "Claude AUTO-RESUME refused pane=%s: invalid wrapper template: %s"
                    % (pane, error),
                    "ERROR",
                )
                if mode == "shadow":
                    _shadow_resume(
                        state, log, "block", hit, session_id,
                        str(hit.get("home") or ""), target_home or "active-global",
                        guards + ["wrapper-template-invalid"], blocked=True,
                    )
                continue
            guards.append("wrapper-available")

        allowed, attempt_guard = _resume_attempt_allowed(
            pane_state, session_id, fingerprint, now
        )
        if not allowed:
            defer_wall("resume-attempt-" + str(attempt_guard))
            if attempt_guard in ("fingerprint-already-attempted", "attempt-within-5m", "three-attempts-for-fingerprint"):
                _increment_operational_counter(
                    state, "resume_skipped_attempted"
                )
                log.write(
                    "Claude AUTO-RESUME skipped pane=%s reason=%s"
                    % (pane, attempt_guard)
                )
            else:
                _resume_failed(
                    "claude", hit, session_id, attempt_guard, state, now, log,
                    bool(config.get("_notifyEnabled", True)), control_lock,
                )
            if mode == "shadow":
                _shadow_resume(
                    state, log, "block", hit, session_id,
                    str(hit.get("home") or ""), target_home or "active-global",
                    guards + [attempt_guard], blocked=True,
                )
            continue
        guards.append(attempt_guard)
        prefix = "" if enforce else "DRY-RUN "
        live_inventory_source = inventory_source or (lambda: {})
        if not _fresh_claude_resume_authorized(
            hit, pane_state, state, now, log, live_inventory_source,
            session_id, expected_wall, {"watcher": watcher},
        ):
            defer_wall("source-fresh-readiness-unproven")
            if mode == "shadow":
                _shadow_resume(
                    state, log, "block", hit, session_id,
                    str(hit.get("home") or ""), target_home or "active-global",
                    guards + ["fresh-current-idle=no-or-children"], blocked=True,
                )
            continue
        guards.extend(["fresh-current-idle", "fresh-no-children"])
        current_inventory = live_inventory_source()
        live = set(_live_claude_processes_with_uuid(session_id, jsonl_path, current_inventory))
        if live - old_pids:
            defer_wall("uuid-live-elsewhere-before-create")
            _resume_failed(
                "claude", hit, session_id, "UUID became live elsewhere before create",
                state, now, log, bool(config.get("_notifyEnabled", True)), control_lock,
            )
            if mode == "shadow":
                _shadow_resume(
                    state, log, "block", hit, session_id,
                    str(hit.get("home") or ""), target_home or "active-global",
                    guards + ["fresh-uuid-live-elsewhere"], blocked=True,
                )
            continue
        guards.append("fresh-uuid-not-live-elsewhere")
        if target_home and not _claude_resume_history_ready(
            dict(hit, sessionId=session_id, resumeInventory=current_inventory), target_home,
            state, materialize=materialize_history,
        ):
            target_reason = (
                "source-session-history-pending"
                if _claude_source_transcript_pending(dict(hit, sessionId=session_id)) else
                "target-exact-session-history-unavailable: "
                "transcript is absent or differs from source in this target home")
            defer_wall(target_reason)
            if not current_wall:
                pane_state["resumeDeferredReason"] = target_reason
                _one_decision_note_legacy_refusal(pane, target_reason)
            deferred_summary[target_reason] = deferred_summary.get(target_reason, 0) + 1
            if mode == "shadow":
                _shadow_resume(
                    state, log, "block", hit, session_id,
                    str(hit.get("home") or ""), target_home,
                    guards + [target_reason], blocked=True,
                )
            continue
        log.write("%sCLAUDE AUTO-RESUME pane=%s uuidSource=%s target=%s" % (
            prefix, pane, source, target_home or "active-global"))
        if mode == "shadow":
            defer_wall("resume-shadow-mode")
            moved.append("%s shadow session=%s remedy=%s" % (
                pane, hit.get("session") or pane, shadow_remedy
            ))
            _shadow_resume(
                state, log, action, hit, session_id,
                str(hit.get("home") or ""), target_home or "active-global",
                guards,
            )
            continue
        if not enforce:
            defer_wall("resume-dry-run")
            continue
        if current_wall:
            if not wall_cap_available(target_home):
                defer_wall_cap()
                continue
            wall_cap_dispatch(target_home)
        cleanup_kind = "session" if bare_claude else "window"
        reservation, reservation_error = _claim_claude_resume(
            state, pane, session_id, fingerprint, cleanup_kind, session,
            session if bare_claude else window, now, original=hit,
        )
        if reservation is None:
            defer_wall("replacement-reservation-refused", str(reservation_error))
            if reservation_error in ("fingerprint-already-attempted", "attempt-within-5m", "three-attempts-for-fingerprint"):
                _increment_operational_counter(
                    state, "resume_skipped_attempted"
                )
            else:
                _resume_failed(
                    "claude", hit, session_id, reservation_error,
                    state, now, log, bool(config.get("_notifyEnabled", True)),
                    control_lock,
                )
            continue
        prior_attempts = ((pane_state.get("resumeAttempts") or {}).get(session_id) or {})
        if len(((prior_attempts.get("byFingerprint") or {}).get(fingerprint) or [])) > 1:
            _increment_operational_counter(state, "resume_retry_attempts")
        source_transcript = _claude_exact_transcript(str(hit.get("home") or ""), session_id)
        reservation["rearmManifest"] = (
            _claude_rearm_manifest(source_transcript, session_id)
            if source_transcript is not None else []
        )
        reservation["sourceExited"] = bool(pane_state.get("replacementSourceExited"))
        _persist_claude_replacement_reservations(state, None)
        if config.get("_allocationMigration"):
            reservation["allocationMigration"] = True
            reservation["originalArgv"] = list(info[0])
            reservation["originalCwd"] = str(hit.get("cwd") or "")
        reservation["expectedModel"] = next((
            command_parts[index + 1] if arg == "--model" and index + 1 < len(command_parts)
            else arg.split("=", 1)[1]
            for index, arg in enumerate(command_parts)
            if arg == "--model" or arg.startswith("--model=")
        ), None)
        reservation["readyTimeoutSeconds"] = _resume_ready_timeout(watcher)
        reservation["targetHome"] = target_home or str((Path.home() / ".claude").resolve())
        uniqueness = _resolve_claude_replacement(reservation)
        if uniqueness.state != "absent":
            defer_wall("replacement-owner-marker-not-unique", str(uniqueness.detail))
            reservation["status"] = "reservation-failed"
            reservation_error = (
                "replacement owner-marker uniqueness check failed: %s"
                % (uniqueness.detail or uniqueness.state)
            )
            _release_failed_precreate_claim(reservation, state)
            _resume_failed(
                "claude", hit, session_id, reservation_error,
                state, now, log, bool(config.get("_notifyEnabled", True)),
                control_lock,
            )
            continue
        # Selection is read-only and may be old by the time the exclusive
        # replacement claim lands. Refuse a late source append, peer rewrite,
        # or peer replacement before invoking the new Claude process.
        if target_home and not _claude_resume_history_ready(
            dict(hit, sessionId=session_id, resumeInventory=live_inventory_source()), target_home,
            state,
        ):
            defer_wall("target-history-changed-before-create")
            reservation["status"] = "reservation-failed"
            _release_failed_precreate_claim(reservation, state)
            _resume_failed(
                "claude", hit, session_id,
                "target exact session history changed before create",
                state, now, log, bool(config.get("_notifyEnabled", True)),
                control_lock,
            )
            continue
        owner_marker = str(reservation["ownerMarker"])
        replacement_session = ""
        if bare_claude:
            replacement_session = str(reservation["name"])
            cleanup_target = ""
            launch_command = str(wrapper_command)
        else:
            replacement_window = str(reservation["name"])
            cleanup_target = ""
            launch_command = command
        cwd = str(hit["cwd"]) if hit.get("cwd") else None
        create = (
            tmux_argv_new_session(replacement_session, window, launch_command, cwd)
            if bare_claude else tmux_argv_new_window(
                str(reservation.get("originalSessionId") or ""),
                replacement_window, launch_command, cwd,
            )
        )
        reservation["replacementStartedAt"] = time.time()
        reservation["createIdentityUncertain"] = True
        _persist_claude_replacement_reservations(state, None)
        original_action_identity = {
            "paneId": pane,
            "panePid": str(hit.get("pid") or ""),
            "agentPid": str(
                hit.get("claudePid") or hit.get("agentPid") or ""
            ),
            "agentStartedAt": hit.get("agentStartedAt"),
            "home": str(hit.get("home") or ""),
            "sessionId": session_id,
            "jsonlPath": str(hit.get("jsonlPath") or ""),
        }
        if pane_state.get("replacementSourceExited"):
            original_action_identity["sourceExited"] = True
        wall_at = number(pane_state.get("wallHitAt"))
        if (expected_wall and wall_at is not None
                and now - wall_at >= _cfg_num(
                    watcher, "replacementBackgroundGraceSeconds", 600)):
            original_action_identity.update({
                "replacementGraceEnabled": True,
                "replacementGraceWallAt": wall_at,
                "replacementGraceSeconds": _cfg_num(
                    watcher, "replacementBackgroundGraceSeconds", 600),
            })
            # The cutover re-verification must admit the same aged-wall pane
            # the create step admitted, or grace recovery always rolls back.
            reservation.update({
                "replacementGraceWallAt": wall_at,
                "replacementGraceSeconds": original_action_identity[
                    "replacementGraceSeconds"],
            })
        if post_dialog_structured_recovery:
            original_action_identity.update({
                "postDialogStructuredRecovery": True,
                "postDialogStructuredHit": dict(hit),
            })
        elif structured_idle_recovery:
            original_action_identity.update({
                "structuredIdleRecovery": True,
                "structuredIdleHit": dict(hit),
            })
        elif cancelled_wait_recovery:
            original_action_identity.update({
                "cancelledWaitRecovery": True,
                "cancelledWaitHit": dict(hit),
            })
        if config.get("_allocationMigration"):
            original_action_identity["allocationAuthorize"] = config.get("_allocationAuthorize")
        create_result, create_authorization = _run_authorized_claude_action(
            create, pane, expected_wall, "create",
            expected=original_action_identity,
            inventory_source=live_inventory_source,
        )
        if create_result is None:
            defer_wall("replacement-create-authorization-refused",
                       str(create_authorization.reason))
            _increment_operational_counter(state, "create_aborted_stale")
            reservation.update({
                "status": "create-aborted-stale",
                "completedAt": time.time(),
                "completionNote": create_authorization.reason,
            })
            _release_claude_resume_attempt(reservation, state)
            _persist_claude_replacement_reservations(state, None)
            _resume_failed(
                "claude", hit, session_id,
                "replacement create authorization refused: %s"
                % create_authorization.reason,
                state, now, log, bool(config.get("_notifyEnabled", True)),
                control_lock,
            )
            continue
        code, created, stderr = create_result
        fields = created.strip().split("\t")
        expected_fields = 3 if bare_claude else 2
        if (
            code != 0 or len(fields) != expected_fields
            or any(not field for field in fields)
        ):
            defer_wall("replacement-create-failed", stderr.strip())
            failure_detail = "replacement create rc=%s error=%s" % (
                code, stderr.strip()
            )
            if code != 0 and code != 127:
                _release_failed_precreate_claim(reservation, state)
            else:
                cleanup_detail = _cleanup_named_claude_replacement(
                    reservation, state, log, live_inventory_source,
                )
                _persist_claude_replacement_reservations(state, None)
                if cleanup_detail:
                    failure_detail += "; " + cleanup_detail
            _resume_failed(
                "claude", hit, session_id,
                failure_detail,
                state, now, log, bool(config.get("_notifyEnabled", True)), control_lock,
            )
            continue
        if bare_claude:
            new_session_id, new_window, new_pane = fields
            cleanup_target = new_session_id
        else:
            new_window, new_pane = fields
        reservation.update({
            "objectId": cleanup_target if bare_claude else new_window,
            "windowId": new_window,
            "paneId": new_pane,
            "status": "created",
        })
        reservation.pop("createIdentityUncertain", None)
        _persist_claude_replacement_reservations(state, None)
        option_command = tmux_argv_set_owner(
            cleanup_kind, str(reservation["objectId"]), owner_marker,
        )
        option_result, option_authorization = _run_authorized_claude_action(
            option_command, pane, expected_wall, "create",
            expected=original_action_identity,
            inventory_source=live_inventory_source,
        )
        option_code = option_result[0] if option_result is not None else -1
        option_error = (
            option_result[2] if option_result is not None
            else option_authorization.reason
        )
        if option_code != 0:
            defer_wall("replacement-owner-option-failed", option_error)
            reservation["ownerOptionSetFailed"] = True
            reservation["ownerOptionSetError"] = (
                option_error.strip() or "owner option command failed"
            )
            _persist_claude_replacement_reservations(state, None)
            cleanup_detail = _cleanup_claude_replacement(
                cleanup_kind, str(reservation["objectId"]), reservation,
                state, log, live_inventory_source,
            )
            _persist_claude_replacement_reservations(state, None)
            failure_detail = "replacement owner option failed: %s" % (
                reservation.get("ownerOptionSetError") or option_code
            )
            if cleanup_detail:
                failure_detail += "; " + cleanup_detail
            _resume_failed(
                "claude", hit, session_id, failure_detail,
                state, now, log, bool(config.get("_notifyEnabled", True)),
                control_lock,
            )
            continue
        reservation["ownerOptionConfirmed"] = True
        reservation["ownerOptionConfirmedAt"] = time.time()
        reservation.pop("ownerOptionSetFailed", None)
        reservation.pop("ownerOptionSetError", None)
        _persist_claude_replacement_reservations(state, None)
        if cleanup_kind == "session":
            resize_result, resize_authorization = _run_authorized_claude_action(
                tmux_argv_resize_window(new_window), pane, expected_wall, "create",
                expected=original_action_identity,
                inventory_source=live_inventory_source,
            )
            if resize_result is None or resize_result[0] != 0:
                defer_wall("replacement-resize-failed",
                           str(resize_authorization.reason if resize_result is None
                               else resize_result[2]))
                resize_detail = (
                    resize_authorization.reason
                    if resize_result is None else resize_result[2].strip()
                )
                reservation["replacementResizeFailed"] = True
                reservation["replacementResizeError"] = (
                    resize_detail or "replacement window resize failed"
                )
                _persist_claude_replacement_reservations(state, None)
                _cleanup_claude_replacement(
                    cleanup_kind, str(reservation["objectId"]), reservation,
                    state, log, live_inventory_source,
                )
                _persist_claude_replacement_reservations(state, None)
                _resume_failed(
                    "claude", hit, session_id,
                    "replacement window resize failed",
                    state, now, log, bool(config.get("_notifyEnabled", True)),
                    control_lock,
                )
                continue
            reservation["replacementGeometryConfirmedAt"] = time.time()
            reservation["replacementGeometryReleasePending"] = True
            reservation.pop("replacementResizeFailed", None)
            reservation.pop("replacementResizeError", None)
            _persist_claude_replacement_reservations(state, None)
        if cleanup_kind == "window":
            cleanup_target = new_window
            rename_result, rename_authorization = _run_authorized_claude_action(
                tmux_argv_rename_window(new_window, window),
                pane, expected_wall, "create",
                expected=original_action_identity,
                inventory_source=live_inventory_source,
            )
            if rename_result is None or rename_result[0] != 0:
                defer_wall("replacement-rename-failed",
                           str(rename_authorization.reason if rename_result is None
                               else rename_result[2]))
                rename_detail = (
                    rename_authorization.reason
                    if rename_result is None else rename_result[2].strip()
                )
                log.write(
                    "Claude replacement window rename failed: %s"
                    % (rename_detail or "unknown"),
                    "ERROR",
                )
                _cleanup_claude_replacement(
                    cleanup_kind, cleanup_target, reservation, state, log,
                    live_inventory_source,
                )
                _persist_claude_replacement_reservations(state, None)
                _resume_failed(
                    "claude", hit, session_id,
                    "replacement window rename failed",
                    state, now, log, bool(config.get("_notifyEnabled", True)),
                    control_lock,
                )
                continue
        verified, verify_reason = _verify_claude_replacement(
            new_pane, session_id, target_home,
            live_inventory_source, log,
            timeout_seconds=_resume_ready_timeout(watcher),
            reservation=reservation,
        )
        _persist_claude_replacement_reservations(state, None)
        if not verified:
            defer_wall("replacement-target-readiness-failed", str(verify_reason))
            _cleanup_claude_replacement(
                cleanup_kind, cleanup_target, reservation, state, log,
                live_inventory_source,
            )
            _persist_claude_replacement_reservations(state, None)
            _resume_failed(
                "claude", hit, session_id, verify_reason,
                state, now, log, bool(config.get("_notifyEnabled", True)), control_lock,
            )
            continue

        if not config.get("_allocationMigration") and not _prepare_claude_replacement_progress(
            reservation, time.time(),
        ):
            defer_wall("replacement-progress-checkpoint-unavailable")
            _cleanup_claude_replacement(
                cleanup_kind, cleanup_target, reservation, state, log,
                live_inventory_source,
            )
            _persist_claude_replacement_reservations(state, None)
            _resume_failed(
                "claude", hit, session_id, "exact transcript checkpoint unavailable before cutover",
                state, now, log, bool(config.get("_notifyEnabled", True)), control_lock,
            )
            continue
        _persist_claude_replacement_reservations(state, None)

        durable_claim = _reload_claude_replacement_claim(state, reservation)
        if independent_target:
            # Re-read authenticated peer evidence; the global preferred pointer
            # does not own a process launched with an explicit independent home.
            peer_state = merge_state(load_json(STATE_PATH, {}))
            recheck_options = (
                {"required_models": ()} if reservation.get("sourceExited") else {}
            )
            peer = _independent_claude_resume_target(
                result, config, selection_hit, selection_snapshot, peer_state, time.time(),
                **recheck_options,
            )
            landed_still_current = bool(
                peer and peer.account_id == hit_landed_account
                and _claude_permission_settings_match(
                    str(hit.get("home") or ""), str(target_home or ""),
                )
            )
        else:
            landed_still_current = bool(
                not config.get("_requireLandedPointerRecheck")
                or target_home is None
                or strict_claude_pointer(config) == str(Path(target_home).resolve())
            )
        replacement_still_owned = (
            _resolve_claude_replacement(
                reservation, live_inventory_source,
            ).state == "found"
        )
        if not (
            durable_claim and landed_still_current and replacement_still_owned
        ):
            defer_wall("replacement-precutover-proof-failed",
                       "reservation=%s landed=%s owner=%s" % (
                           durable_claim, landed_still_current, replacement_still_owned))
            _cleanup_claude_replacement(
                cleanup_kind, cleanup_target, reservation, state, log,
                live_inventory_source,
            )
            _persist_claude_replacement_reservations(state, None)
            failed = []
            if not durable_claim:
                failed.append("reservation")
            if not landed_still_current:
                failed.append("landed-target")
            if not replacement_still_owned:
                failed.append("replacement-owner")
            _resume_failed(
                "claude", hit, session_id,
                "pre-cutover predicate failed: %s" % ",".join(failed),
                state, now, log, bool(config.get("_notifyEnabled", True)),
                control_lock,
            )
            continue

        original_proof = _reverify_original_claude_pane(
            reservation, hit, session_id, live_inventory_source, log,
            include_identity=True, state=state,
        )
        original_status, original_reason = original_proof[:2]
        original_identity = (
            original_proof[2] if len(original_proof) > 2 else {
                "paneId": str(reservation.get("originalPaneId") or pane),
                "windowId": str(reservation.get("originalWindowId") or ""),
                "sessionId": str(reservation.get("originalSessionId") or ""),
            }
        )
        if original_status in ("changed", "unreadable", "wall-gone"):
            defer_wall("source-reverification-" + original_status, original_reason)
            cleanup_detail = _cleanup_claude_replacement(
                cleanup_kind, cleanup_target, reservation, state, log,
                live_inventory_source,
            )
            _persist_claude_replacement_reservations(state, None)
            if original_status == "wall-gone":
                _increment_operational_counter(
                    state, "resume_aborted_wall_gone"
                )
            original_failure = {
                "wall-gone": "old pane recovered after replacement verification",
                "unreadable": "old pane unreadable after replacement verification",
                "changed": "old pane changed after replacement verification",
            }[original_status]
            if cleanup_detail:
                original_reason = "%s; %s" % (original_reason, cleanup_detail)
            _resume_failed(
                "claude", hit, session_id,
                "%s: %s" % (original_failure, original_reason),
                state, now, log, bool(config.get("_notifyEnabled", True)),
                control_lock,
            )
            continue

        completion_notes = []
        if original_status == "gone":
            completion_notes.append(original_reason)
        latest_source_transcript = _claude_exact_transcript(
            str(hit.get("home") or ""), session_id,
        )
        if latest_source_transcript is not None:
            reservation["rearmManifest"] = _claude_rearm_manifest(
                latest_source_transcript, session_id,
            )
        reservation.update({
            "status": "cutover",
            "cutoverAt": time.time(),
            # The pane is the only destructive unit that was identity-proved.
            # Do not broaden this to its old window/session: it may have moved
            # and a container can hold unrelated sibling panes.
            "originalObjectId": str(original_identity.get("paneId") or pane),
            "originalPaneId": str(original_identity.get("paneId") or pane),
            "originalCurrentWindowId": str(original_identity.get("windowId") or ""),
            "originalCurrentSessionId": str(original_identity.get("sessionId") or ""),
            "replacementId": str(reservation.get("objectId") or cleanup_target),
            "uuid": session_id,
            "handoffPending": bool(bare_claude),
        })
        # This write is the handoff boundary. A restart after it owns the
        # replacement on the user's behalf and may never reap that transcript.
        _persist_claude_replacement_reservations(state, None)

        # Re-read after the durable handoff boundary. A movement, PID reuse, a
        # historical wall, or an observation fault cannot become a stale kill.
        if original_status != "gone":
            original_proof = _reverify_original_claude_pane(
                reservation, hit, session_id, live_inventory_source, log,
                include_identity=True, state=state,
            )
            original_status, original_reason = original_proof[:2]
            original_identity = (
                original_proof[2] if len(original_proof) > 2 else {
                    "paneId": str(reservation.get("originalPaneId") or pane),
                    "windowId": str(reservation.get("originalWindowId") or ""),
                    "sessionId": str(reservation.get("originalSessionId") or ""),
                }
            )
            if original_status in ("changed", "unreadable", "wall-gone"):
                defer_wall("source-final-reverification-" + original_status,
                           original_reason)
                failure_detail = "old pane changed before cutover: %s" % original_reason
                if original_status == "wall-gone":
                    _increment_operational_counter(
                        state, "resume_aborted_wall_gone"
                    )
                reservation.update({
                    "status": "created",
                    "rollbackPending": True,
                    "completionNote": failure_detail,
                })
                cleanup_detail = _cleanup_claude_replacement(
                    cleanup_kind, cleanup_target, reservation, state, log,
                    live_inventory_source,
                )
                if cleanup_detail:
                    failure_detail += "; " + cleanup_detail
                    reservation["completionNote"] = failure_detail
                _persist_claude_replacement_reservations(state, None)
                _resume_failed(
                    "claude", hit, session_id, failure_detail,
                    state, now, log, bool(config.get("_notifyEnabled", True)),
                    control_lock,
                )
                continue
            if original_status == "gone":
                completion_notes.append(original_reason)

        original_target = str(
            original_identity.get("paneId")
            or reservation.get("originalPaneId") or ""
        )
        kill_result: Tuple[int, str, str] = (0, "", "")
        if original_status != "gone":
            kill_identity = dict(
                original_action_identity, paneId=original_target,
            )
            if config.get("_allocationMigration"):
                kill_identity["allocationAuthorize"] = config.get("_allocationAuthorize")
            dispatched_kill, kill_authorization = _run_authorized_claude_action(
                tmux_argv_kill_pane(original_target),
                original_target, expected_wall, "original-kill",
                expected=kill_identity,
                inventory_source=live_inventory_source,
            )
            if dispatched_kill is None:
                defer_wall("source-kill-authorization-refused",
                           str(kill_authorization.reason))
                _increment_operational_counter(
                    state, "original_kill_aborted_stale"
                )
                if (
                    expected_wall
                    and not kill_authorization.readiness.expected_wall_current
                ):
                    _increment_operational_counter(
                        state, "resume_aborted_wall_gone"
                    )
                failure_detail = (
                    "original kill authorization refused after cutover: %s"
                    % kill_authorization.reason
                )
                reservation.update({
                    "status": "created",
                    "rollbackPending": True,
                    "completionNote": failure_detail,
                })
                cleanup_detail = _cleanup_claude_replacement(
                    cleanup_kind, cleanup_target, reservation, state, log,
                    live_inventory_source,
                )
                if cleanup_detail:
                    failure_detail += "; " + cleanup_detail
                    reservation["completionNote"] = failure_detail
                _persist_claude_replacement_reservations(state, None)
                _resume_failed(
                    "claude", hit, session_id, failure_detail,
                    state, now, log, bool(config.get("_notifyEnabled", True)),
                    control_lock,
                )
                continue
            kill_result = dispatched_kill
            if kill_result[0] != 0:
                log.write(
                    "Claude auto-resume stop verified old pane failed: %s"
                    % kill_result[2].strip(),
                    "ERROR",
                )
            # A command success is not absence proof; a failure can still mean
            # the exact pane disappeared. Always use the global+exact probes.
            post_kill_status, post_kill_reason = _reverify_original_claude_pane(
                reservation, hit, session_id, live_inventory_source, log, state=state,
            )
            if post_kill_status == "unreadable":
                defer_wall("source-exit-unreadable", str(post_kill_reason))
                failure_detail = (
                    "original removal result unproved after cutover; "
                    "original state unreadable: %s"
                    % (post_kill_reason or post_kill_status)
                )
                reservation["rollbackPending"] = True
                reservation["originalUnreadable"] = (
                    post_kill_reason or post_kill_status
                )
                reservation["completionNote"] = failure_detail
                _persist_claude_replacement_reservations(state, None)
                _resume_failed(
                    "claude", hit, session_id, failure_detail,
                    state, now, log, bool(config.get("_notifyEnabled", True)),
                    control_lock,
                )
                continue
            if post_kill_status != "gone":
                defer_wall("source-exit-not-proven", str(post_kill_reason))
                failure_detail = (
                    "original removal command did not prove absence after cutover; "
                    "original remains alive or changed: %s"
                    % (post_kill_reason or post_kill_status)
                )
                if post_kill_status == "wall-gone":
                    _increment_operational_counter(
                        state, "resume_aborted_wall_gone"
                    )
                reservation.update({
                    "status": "created",
                    "rollbackPending": True,
                    "completionNote": failure_detail,
                })
                cleanup_detail = _cleanup_claude_replacement(
                    cleanup_kind, cleanup_target, reservation, state, log,
                    live_inventory_source,
                )
                if cleanup_detail:
                    failure_detail += "; " + cleanup_detail
                    reservation["completionNote"] = failure_detail
                _persist_claude_replacement_reservations(state, None)
                _resume_failed(
                    "claude", hit, session_id, failure_detail,
                    state, now, log, bool(config.get("_notifyEnabled", True)),
                    control_lock,
                )
                continue
            if kill_result[0] != 0:
                completion_notes.append(
                    "original removal command failed but the pinned original is gone"
                )

        if bare_claude:
            replacement_identity = {
                "paneId": new_pane,
                "panePid": str(reservation.get("replacementPanePid") or ""),
                "agentPid": str(reservation.get("replacementAgentPid") or ""),
                "agentStartedAt": reservation.get("replacementAgentStartedAt"),
                "home": str(
                    reservation.get("replacementHome")
                    or reservation.get("targetHome") or reservation.get("home") or ""
                ),
                "sessionId": session_id,
            }
            rename_result, rename_authorization = _run_authorized_claude_action(
                tmux_argv_rename_session(cleanup_target, session),
                new_pane, None, "rename", expected=replacement_identity,
                inventory_source=live_inventory_source,
            )
            if rename_result is None or rename_result[0] != 0:
                defer_wall("replacement-session-rename-failed",
                           str(rename_authorization.reason if rename_result is None
                               else rename_result[2]))
                rename_detail = (
                    rename_authorization.reason
                    if rename_result is None else rename_result[2].strip()
                )
                reservation.update({
                    "reclaimFailedAt": time.time(),
                    "completionNote": (
                        "verified replacement could not reclaim session name: %s"
                        % (rename_detail or "unknown")
                    ),
                })
                _persist_claude_replacement_reservations(state, None)
                _resume_failed(
                    "claude", hit, session_id,
                    "replacement session name reclaim failed after cutover",
                    state, now, log, bool(config.get("_notifyEnabled", True)),
                    control_lock,
                )
                log.write(
                    "Claude AUTO-RESUME cutover will retry replacement session=%s "
                    "name reclaim" % replacement_session,
                    "ERROR",
                )
                continue
            _increment_operational_counter(state, "panes_recreated_wrapper")

        replacement_state = panes.setdefault(new_pane, {})
        replacement_state.update({
            "lastResumeAt": now,
            "target": target_home or "active-global",
            "sessionId": session_id,
        })
        handoff_retry_pending = False
        if not config.get("_allocationMigration") and not _claude_prompt_and_message(
            new_pane, log, reservation=reservation, state=state,
            inventory_source=live_inventory_source,
        ):
            completion_notes.append("handoff message failed after cutover")
            reservation["handoffPending"] = True
            handoff_retry_pending = _claude_handoff_known_unsent(reservation)
            if not handoff_retry_pending:
                _release_claude_resume_attempt(reservation, state)
            log.write(
                "Claude AUTO-RESUME cutover completed without handoff message "
                "pane=%s; transcript remains alive" % new_pane,
                "ERROR",
            )
        # `_claim_claude_resume` rebinds this pane's record, so the loop's
        # `pane_state` alias is stale from the claim onwards.
        claimed_pane_state = state.setdefault("claudePanes", {}).setdefault(
            pane, {}
        )
        claimed_pane_state.update({
            "lastResumeAt": now,
            "fingerprint": hit.get("fingerprint", ""),
            "target": target_home or "active-global",
            "sessionId": session_id,
        })
        claimed_pane_state.pop("resumeDeferredReason", None)
        claimed_pane_state.pop("resumeDeferredSessionId", None)
        reservation["status"] = (
            "completed-with-note" if completion_notes else "completed"
        )
        reservation["completedAt"] = time.time()
        if config.get("_allocationMigration"):
            reservation["allocationOutcome"] = "idle-relocated-progress-unobserved"
        if not handoff_retry_pending:
            reservation.pop("handoffPending", None)
        if completion_notes:
            reservation["completionNote"] = "; ".join(completion_notes)
        _persist_claude_replacement_reservations(state, None)
        moved.append("%s->%s@%s" % (
            pane, new_pane, target_home or "active-global"
        ))
        if (hit.get("authDead") and str(hit.get("accountId") or "") in
                (state.get("claudeSubscriptionUnusable") or {})):
            _increment_operational_counter(state, "moved_unusable")
        if config.get("_allocationMigration"):
            log.write("Claude allocation idle relocation pane=%s replacement=%s progress=unobserved" % (pane, new_pane))
        else:
            log.write("Claude AUTO-RESUME dispatched pane=%s replacement=%s source=%s; progress unconfirmed" % (pane, new_pane, source))
    if old_phased_ids:
        reconcile_claude_replacement_reservations(
            state, log, now,
            inventory_source=inventory_source or _system_claude_inventory_source,
            only_attempt_ids=old_phased_ids)
    if phased_records:
        completed = _finish_phased_idle_moves(
            phased_records, state, log,
            inventory_source or _system_claude_inventory_source)
        prepared = {str(record.get("originalPaneId") or "") for record in phased_records}
        moved = [item for item in moved if item.split("->", 1)[0] not in prepared
                 or item.split("->", 1)[0] in completed]
        for record in phased_records:
            if str(record.get("originalPaneId") or "") not in completed:
                _claude_wall_move_refusal(state, log,
                    str(record.get("originalPaneId") or ""),
                    str(record.get("sessionId") or ""), "inplace-finish-pending",
                    str(record.get("status") or ""),
                    rebalance=bool(record.get("rebalance")))
    moved_panes = {entry.split("->", 1)[0] for entry in moved}
    for stuck_pane, stuck_session in stuck_seen.items():
        if stuck_pane in moved_panes:
            continue
        # A stuck pane is someone waiting: say why, every tick it stays.
        log.write("Claude stuck pane not moved this tick pane=%s uuid=%s reason=%s" % (
            stuck_pane, stuck_session or "unknown",
            str(((state.get("claudePanes") or {}).get(stuck_pane) or {}).get(
                "resumeDeferredReason") or stuck_reasons.get(stuck_pane)
                or "no-attempt")), "WARN")
    if deferred_summary:
        # One line per tick, not one per pane.
        log.write("Claude usage-limit panes deferred this tick: total=%d %s" % (
            sum(deferred_summary.values()),
            "; ".join("%s x%d" % (reason, count)
                      for reason, count in sorted(deferred_summary.items()))), "WARN")
    if config.get("_persistResumeOutcome"):
        _persist_claude_resume_outcome(
            state, counter_before, incidents_before, auto_resumes_before
        )
    return moved
