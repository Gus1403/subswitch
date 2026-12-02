# Forge integration for Linux

These adapters let Forge register Claude sessions and use subswitch's resume
command. The installer places the user services and links under `$HOME`.
The daemon remains the only automatic resume actor. Keep the existing tmux
server outside the subswitch unit's cgroup and use the launcher shim for new
sessions so account selection applies.

`forge-unstick` is a compatibility wrapper around `subswitchctl resume`.
Retire any previous timer with `systemctl --user disable --now forge-unstick.timer` after a proven enforce resume from the daemon.

The registry stores conversation UUIDs and generation checked receipts; an
argument resembling a UUID is prompt content until the launcher confirms it.
