# Architecture

The Linux daemon reads local provider observations and persists account state under `~/.config/subswitch`. Policy evaluates each account's identity, credential generation, quota windows, and eligibility. A launcher pointer selects a home only for a new unpinned process. Exact-session continuation uses separate authorization, cutover, and later-progress evidence. The heartbeat checks the daemon and exposes incidents. Optional host-specific integrations are loaded through [add-ons](addons.md).

Account identity, home directory, slot label, credential file, process, and launch pointer are different concepts. A pointer change does not change a running process. Missing or stale provider evidence is unknown capacity.

The public Linux package uses systemd user units. Native macOS is a distinct host adapter and needs its own installation and tests.
