#!/usr/bin/env bash
# Static Linux packaging checks; no unit is installed or started.

set -euo pipefail

repo_dir="$(cd -P "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
source "$repo_dir/tests/shell_delivery_guard.sh"
install_test_delivery_guard
failures=0

need() {
  if rg -q --fixed-strings "$2" "$1"; then
    printf '  ok   %s\n' "$3"
  else
    printf '  FAIL %s\n' "$3"
    failures=$((failures + 1))
  fi
}

need "$repo_dir/systemd/subswitchd.service" 'Restart=always' 'daemon restarts'
need "$repo_dir/systemd/subswitchd.service" 'UMask=0077' 'daemon umask is private'
need "$repo_dir/systemd/subswitchd.service" 'PrivateTmp=false' 'daemon can reach the host tmux socket'
need "$repo_dir/systemd/subswitch-heartbeat.service" 'PrivateTmp=false' 'heartbeat sees host tmux socket (pane-liveness retirement)'
need "$repo_dir/systemd/subswitch-heartbeat.service" 'SUBSWITCH_ALERT_COMMAND=%h/Code/subswitch/bin/coord-alert' 'heartbeat alerts go to the coordinator, not WhatsApp'
need "$repo_dir/systemd/subswitch-heartbeat.timer" 'OnUnitActiveSec=5min' 'heartbeat cadence'
need "$repo_dir/systemd/subswitch-heartbeat.timer" 'Persistent=true' 'heartbeat catch-up'
need "$repo_dir/integration/forge/systemd-user/subswitch-health.timer" 'OnUnitActiveSec=5min' 'health cadence'
need "$repo_dir/integration/forge/systemd-user/subswitch-health.timer" 'Persistent=true' 'health catch-up'
need "$repo_dir/integration/forge/systemd-user/subswitch-health.service" 'PrivateTmp=false' 'health sees host tmux socket'
need "$repo_dir/integration/forge/systemd-user/subswitch-health.service" 'ExecStart=%h/.local/bin/subswitch-health' 'health runs installed script'
need "$repo_dir/integration/forge/subswitch-health.sh" 'weekly|Fable' 'health recognizes weekly and Fable walls'
need "$repo_dir/integration/forge/subswitch-health.sh" '/usage-credits to (continue|finish)' 'health recognizes finish helper'
need "$repo_dir/bin/heartbeat.sh" 'systemctl --user is-active --quiet subswitchd.service' 'heartbeat checks active state'
need "$repo_dir/bin/heartbeat.sh" 'systemctl --user show subswitchd.service' 'heartbeat inspects unit details'
need "$repo_dir/bin/heartbeat.sh" 'journalctl --user-unit=subswitchd.service' 'heartbeat reads journal'
need "$repo_dir/install.sh" 'systemctl --user enable --now subswitchd.service' 'installer enables daemon'
need "$repo_dir/install.sh" 'systemctl --user enable --now subswitch-heartbeat.timer' 'installer enables heartbeat timer'
need "$repo_dir/install.sh" 'systemctl --user enable --now subswitch-health.timer' 'installer enables health timer'
need "$repo_dir/uninstall.sh" 'systemctl --user disable --now subswitch-health.timer' 'uninstaller disables health timer'
need "$repo_dir/uninstall.sh" 'subswitch-heartbeat.timer subswitchd.service' 'uninstaller disables units'

fixture="$(mktemp -d /tmp/subswitch-health-packaging.XXXXXX)"
trap 'rm -rf "$fixture"' EXIT
mkdir -p "$fixture/.config/subswitch/logs" "$fixture/bin"
cat > "$fixture/bin/tmux" <<'SH'
#!/usr/bin/env bash
if [[ "${1:-}" == list-panes ]]; then
  printf '%%1\n'
else
  printf '%s\n' "$HEALTH_CAPTURE"
fi
SH
chmod +x "$fixture/bin/tmux"
for capture in \
  "You've hit your session limit" \
  "You've hit your usage limit" \
  "You've hit your weekly limit" \
  "You've hit your Fable 5.1 limit" \
  "You've reached your Fable limit" \
  'Usage limit reached' \
  '/usage-credits to finish what you are working on.'; do
  HEALTH_CAPTURE="$capture" HOME="$fixture" PATH="$fixture/bin:$PATH" \
    "$repo_dir/integration/forge/subswitch-health.sh"
done
if [[ "$(/usr/bin/python3 - "$fixture/.config/subswitch/health-counters.json" <<'PY'
import json, sys
print(json.load(open(sys.argv[1])).get('walled_seen', 0))
PY
)" == 7 ]]; then
  printf '  ok   health detects all product wall families\n'
else
  printf '  FAIL health detects all product wall families\n'
  failures=$((failures + 1))
fi

if (( failures )); then
  printf 'FAIL: systemd packaging suite (%d)\n' "$failures"
  exit 1
fi
printf 'PASS: systemd packaging suite\n'
