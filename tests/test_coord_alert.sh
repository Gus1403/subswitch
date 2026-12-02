#!/usr/bin/env bash
# coord-alert writes one COORD line per call into the configured coord log.
set -uo pipefail
repo_dir="$(cd "$(dirname "$0")/.." && pwd)"
source "$repo_dir/tests/shell_delivery_guard.sh"
install_test_delivery_guard
tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"' EXIT
log="$tmp/nested/coord.log"
SUBSWITCH_COORD_LOG="$log" "$repo_dir/bin/coord-alert" $'engineering escalation\nrequired' || { echo "FAIL: coord-alert rc"; exit 1; }
SUBSWITCH_COORD_LOG="$log" "$repo_dir/bin/coord-alert" 'second' || { echo "FAIL: coord-alert rc 2"; exit 1; }
[[ $(wc -l < "$log") -eq 2 ]] || { echo "FAIL: expected 2 lines"; cat "$log"; exit 1; }
prefix="$(/usr/bin/python3 "$repo_dir/daemon/addons.py" remote_host coord_prefix)"
prefix="${prefix:-[subswitch]}"
[[ "$(head -n 1 "$log")" =~ ^"$prefix"\ heartbeat\ [0-9T:Z-]+:\ engineering\ escalation\ required$ ]] || { echo "FAIL: line format"; cat "$log"; exit 1; }
"$repo_dir/bin/coord-alert" >/dev/null 2>&1 && { echo "FAIL: missing message accepted"; exit 1; }
SUBSWITCH_COORD_LOG=/proc/forbidden/coord.log "$repo_dir/bin/coord-alert" x 2>/dev/null && { echo "FAIL: unwritable log reported success"; exit 1; }
# Default resolution matches the daemon: config watcher.coordLog, else /tmp/watch-orchestrator.log.
mkdir -p "$tmp/cfg"; printf '{"watcher":{"coordLog":"%s"}}' "$tmp/from-config.log" > "$tmp/cfg/config.json"
env -u SUBSWITCH_COORD_LOG SUBSWITCH_CONFIG_HOME="$tmp/cfg" "$repo_dir/bin/coord-alert" cfg || { echo "FAIL: config path rc"; exit 1; }
grep -q 'heartbeat .*: cfg$' "$tmp/from-config.log" || { echo "FAIL: config coordLog not used"; exit 1; }
grep -q '/tmp/subswitch-alerts.log' "$repo_dir/bin/coord-alert" || { echo "FAIL: generic default feed missing"; exit 1; }
grep -q "/tmp/subswitch-alerts.log" "$repo_dir/daemon/subswitchd.py" || { echo "FAIL: daemon generic feed changed; update coord-alert"; exit 1; }
echo "PASS: coord-alert suite"
