"""Claude action authorization's closed modal and predicate grammar.

The daemon retains fresh authorization and owns state persistence; guarded
Escape dispatch uses its patchable action entry point.
"""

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
