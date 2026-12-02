#!/usr/bin/env bash
# forge-registry's own re-alert clock: one alert per reason per window, stamp only on confirmed delivery.
set -euo pipefail
repo_dir=$(cd "$(dirname "$0")/.." && pwd)
source "$repo_dir/tests/shell_delivery_guard.sh"
install_test_delivery_guard
t=$(mktemp -d); trap 'rm -rf "$t"' EXIT
start=$(grep -n '^registry_alert(){' "$repo_dir/integration/forge/forge-registry-update" | cut -d: -f1)
end=$(awk -v s="$start" 'NR>s && /^}$/{print NR; exit}' "$repo_dir/integration/forge/forge-registry-update")
sed -n "${start},${end}p" "$repo_dir/integration/forge/forge-registry-update" > "$t/fn.sh"
source "$t/fn.sh"
export FORGE_REGISTRY_ALERT_STATE="$t/state"
printf '#!/bin/sh\necho sent >> "%s/calls"\nexit 0\n' "$t" > "$t/ok"; chmod +x "$t/ok"
printf '#!/bin/sh\necho fail >> "%s/calls"\nexit 1\n' "$t" > "$t/bad"; chmod +x "$t/bad"
FORGE_ALERT_BIN="$t/ok" registry_alert zero-rows "m1" | grep -q "alert_sent=zero-rows"
[ -s "$t/state/alert-zero-rows" ]
FORGE_ALERT_BIN="$t/ok" registry_alert zero-rows "m2" | grep -q "alert_suppressed=zero-rows"
[ "$(grep -c sent "$t/calls")" -eq 1 ]
FORGE_ALERT_BIN="$t/bad" registry_alert tmux-down "m3" | grep -q "alert_failed=tmux-down"
[ ! -e "$t/state/alert-tmux-down" ]
FORGE_REGISTRY_REALERT_SECONDS=0 FORGE_ALERT_BIN="$t/ok" registry_alert zero-rows "m4" | grep -q "alert_sent=zero-rows"
echo "PASS: forge registry re-alert clock"
