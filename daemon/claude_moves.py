"""Pure, per-pane Claude move decision. The daemon observes and executes separately."""

from dataclasses import dataclass
from typing import Mapping, Optional, Tuple


@dataclass(frozen=True)
class PaneFacts:
    pane: str
    home: str
    model: str = ""
    status: str = "unknown"
    tool_running: bool = False
    working_spinner: bool = False
    background_work: bool = False
    draft: str = ""
    draft_ambiguous: bool = False
    dialog: str = ""  # "", "usage-limit", "monthly-spend", or "other"
    # The native limit wait, or that wait after Esc cancelled it, is the
    # pane's current status: the pane sits at its wall.
    wall_wait: bool = False
    escape_only: bool = True
    last_rejected: bool = False
    cannot_work: bool = False
    lifecycle_owned: bool = False
    customer: bool = False
    own_dead_screen: bool = False
    other_live_holder: bool = False
    account_id: str = ""
    recent_failed_targets: Tuple[str, ...] = ()
    pane_dead: bool = False


@dataclass(frozen=True)
class AccountState:
    home: str
    account_id: str = ""
    managed: bool = True
    logged_in: bool = True
    usable: Optional[bool] = None
    scope: str = ""
    blocked_until: Optional[float] = None
    headroom: Optional[float] = None
    fable_headroom: Optional[float] = None
    switch_model_usable: bool = False
    launch_ready: bool = True
    last_read_at: Optional[float] = None
    last_read_weekly: Optional[float] = None
    last_read_five_hour: Optional[float] = None
    wall_since_last_read: bool = False
    plan_usable: bool = False
    last_read_recently_failed: bool = False


@dataclass(frozen=True)
class MovePolicy:
    now: float
    idle_block_seconds: float = 1800.0
    fable_floor_percent: float = 20.0
    model_switch_target: str = "claude-opus-5-5"
    last_read_target_max_age_seconds: float = 21600.0
    last_read_target_max_pct: float = 50.0


@dataclass(frozen=True)
class Decision:
    action: str  # stay, move, switch_model, refuse
    reason: str = ""
    target_home: str = ""
    kind: str = ""
    handoff: bool = False
    model_override: str = ""
    reset_at: Optional[float] = None
    # The move stops the pane's background shells/agents/monitors (a walled
    # pane with a far reset); the handoff lists them for relaunch.
    stop_background: bool = False
    target_on_last_read: bool = False


def admissible_last_read(account: AccountState, policy: MovePolicy) -> bool:
    return bool(
        account.usable is None and account.logged_in and account.plan_usable
        and not account.wall_since_last_read
        and account.last_read_at is not None
        and 0 <= policy.now - account.last_read_at <= policy.last_read_target_max_age_seconds
        and account.last_read_weekly is not None
        and account.last_read_five_hour is not None
        and account.last_read_weekly <= policy.last_read_target_max_pct
        and account.last_read_five_hour <= policy.last_read_target_max_pct
    )


def decide_claude_pane(
    pane: PaneFacts, accounts: Mapping[str, AccountState], policy: MovePolicy,
) -> Decision:
    """Choose one candidate and one outcome from already observed facts.

    No I/O, clock read, or mutation occurs here. An unknown capacity is not a
    target. A model-scoped block may switch on the same logged-in account.
    """
    source = accounts.get(pane.home)
    blocked = bool(source and source.usable is False)
    login_dead = bool(source and not source.logged_in)
    unmanaged = source is None or not source.managed
    working = pane.status.lower() in ("busy", "working", "running") or pane.tool_running
    # A blocked account's idle pane cannot work even if detached background
    # tasks remain. A busy pane needs its own rejection to establish this.
    lifecycle_blocked_idle = bool(
        pane.lifecycle_owned and pane.status.lower() in ("idle", "waiting")
        and (login_dead or (blocked and source.scope == "account")))
    stuck = (pane.last_rejected or (blocked and pane.cannot_work)
             or (login_dead and pane.cannot_work))
    prolonged = bool(source and blocked and source.scope == "account"
                     and (source.blocked_until is None
                          or source.blocked_until - policy.now > policy.idle_block_seconds))
    evacuate = unmanaged or login_dead or prolonged

    if pane.pane_dead:
        return Decision("stay", "dead-pane")

    if pane.customer and (login_dead or unmanaged) and not pane.own_dead_screen:
        return Decision("stay", "lifecycle-owned")

    if pane.dialog and (pane.dialog not in ("usage-limit", "monthly-spend")
                        or not pane.escape_only):
        return Decision("refuse", "unsafe-dialog")
    if stuck and (pane.working_spinner or pane.draft or pane.draft_ambiguous):
        return Decision("refuse", "working-or-draft")
    # A current limit dialog on a blocked account can be dismissed with Esc;
    # the stopped work is named in the handoff. A pane frozen at its wall
    # (the native wait or its Esc-cancelled form) on an account whose reset is
    # more than the idle-block span away cannot use its background work until
    # then (2026-11-17: four panes with 1-3 shells sat at a Nov 23 reset).
    # Other live background work stays with its process.
    limit_dialog = pane.dialog in ("usage-limit", "monthly-spend")
    walled_far = bool(
        stuck and blocked and source.scope == "account"
        and (limit_dialog or pane.wall_wait) and source.blocked_until is not None
        and source.blocked_until - policy.now > policy.idle_block_seconds)
    transcript_blocked = bool(pane.last_rejected and blocked
                              and source.scope == "account")
    if pane.background_work and not (limit_dialog and stuck) and not walled_far \
            and not transcript_blocked:
        return Decision("stay", "background-active")
    if not stuck and working and evacuate:
        return Decision("refuse", "working-or-draft")
    if pane.other_live_holder:
        return Decision("refuse", "other-live-holder")
    if not stuck and (working or pane.draft or pane.draft_ambiguous):
        return Decision("stay", "background-or-draft" if evacuate else "working-or-draft")
    if not stuck and pane.dialog:
        return Decision("stay", "open-dialog")
    if not pane.home:
        return Decision("stay", "unknown-home")
    if pane.lifecycle_owned and not (
            (pane.customer and pane.own_dead_screen and (login_dead or unmanaged))
            or ((stuck or lifecycle_blocked_idle) and
                (login_dead or bool(source and source.scope == "account")))):
        return Decision("stay", "lifecycle-owned")
    if not stuck and not evacuate:
        return Decision("stay", "healthy")
    if not stuck and pane.status.lower() not in ("idle", "waiting"):
        return Decision("stay", "idle-unproven")

    if (stuck and source and source.scope.startswith("model:")
            and source.logged_in and source.switch_model_usable):
        return Decision("switch_model", "model-scoped-block",
                        model_override=policy.model_switch_target)

    model_is_fable = "fable" in pane.model.lower()
    def admissible(account: AccountState) -> bool:
        if account.usable is True:
            return account.headroom is not None and account.headroom > 0
        return admissible_last_read(account, policy)

    candidates = [account for home, account in accounts.items()
                  if home != pane.home and account.managed and account.logged_in
                  and admissible(account) and account.launch_ready
                  and home not in pane.recent_failed_targets
                  and not (account.usable is None and account.last_read_recently_failed)
                  and (not model_is_fable or
                       account.fable_headroom is not None and
                       account.fable_headroom >= policy.fable_floor_percent)]
    if not candidates:
        resets = [account.blocked_until for account in accounts.values()
                  if account.blocked_until is not None and account.blocked_until > policy.now]
        return Decision("stay", "no-target", reset_at=min(resets) if resets else None)
    # The source account's other home is preferred only during evacuation.
    target = min(candidates, key=lambda account: (
        0 if evacuate and pane.account_id and account.account_id == pane.account_id else 1,
        -(account.headroom if account.headroom is not None else
          100.0 - max(account.last_read_weekly or 0, account.last_read_five_hour or 0)),
        account.home))
    return Decision("move", "stuck" if stuck else "evacuate", target.home,
                    "stuck" if stuck else "idle", handoff=stuck,
                    stop_background=bool((walled_far or transcript_blocked) and pane.background_work
                                         and not limit_dialog),
                    target_on_last_read=target.usable is None)
