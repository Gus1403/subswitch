#!/usr/bin/env bash
# systemd timer health check for subswitchd. It observes service state only;
# it never starts, stops, or changes the daemon or any credential home.

set -euo pipefail

config_dir="${SUBSWITCH_CONFIG_HOME:-$HOME/.config/subswitch}"
state="$config_dir/state.json"
max_silence="${SUBSWITCH_HEARTBEAT_MAX_SILENCE:-300}"
alert_command="${SUBSWITCH_ALERT_COMMAND:-}"
incident_marker="$config_dir/.heartbeat-alerted"

failures=0
daemon_inactive=0
sustained_unavailable=0

report_failure() {
  local message="$1" previous=""
  [[ ! -f "$incident_marker" ]] || previous="$(cat "$incident_marker")"
  printf 'subswitch heartbeat: %s\n' "$message" >&2
  failures=$((failures + 1))
  if [[ -n "$alert_command" ]] && { [[ ! -f "$incident_marker" ]] ||
       { [[ "$message" == "engineering escalation required "* ]] &&
         [[ "$previous" != "$message" ]]; }; }; then
    if "$alert_command" "$message"; then
      printf '%s\n' "$message" > "$incident_marker"
    else
      printf 'subswitch heartbeat: alert command failed\n' >&2
    fi
  fi
}

if ! systemctl --user is-active --quiet subswitchd.service; then
  report_failure 'subswitchd.service is not active'
fi

service_status="$(systemctl --user show subswitchd.service \
  --property=ActiveState --property=SubState --property=ExecMainStatus 2>&1)" || \
  report_failure 'could not inspect subswitchd.service'
printf '%s\n' "$service_status"
if [[ "$service_status" == *"ActiveState=failed"* || "$service_status" == *"ActiveState=inactive"* ]]; then
  report_failure 'subswitchd.service is not in active state'
  daemon_inactive=1
elif [[ "$service_status" != *"ActiveState=active"* ]]; then
  report_failure 'could not establish subswitchd.service active state'
fi

# Touch journald on every run: it is both the Linux diagnosis path and proof
# that the user manager can read the daemon's output. Do not infer freshness
# from log lines; state.json is written only after a successful full tick.
journal_tail="$(journalctl --user-unit=subswitchd.service --no-pager -n 20 2>&1)" || \
  report_failure 'could not read subswitchd.service journal'
if [[ -n "$journal_tail" ]]; then
  printf '%s\n' "$journal_tail"
fi

if [[ ! -f "$state" ]]; then
  report_failure "missing daemon state: $state"
else
  probe_counters="$(/usr/bin/python3 - "$state" <<'PY'
import json
import sys

try:
    state = json.load(open(sys.argv[1], encoding="utf-8"))
    counters = state.get("probeCounters") or {}
except (OSError, ValueError):
    state = {}
    counters = {}
names = (
    "probes_direct",
    "probes_switch",
    "probes_skipped_budget",
    "http_429",
    "backoff_active",
)
fields = [
    "%s=%d" % (name, int(counters.get(name, 0))) for name in names
]
by_kind = counters.get("http_429_by_kind") or {}
fields.append(
    "http_429_by_kind="
    + ",".join(
        "%s:%d" % (kind, int(by_kind[kind])) for kind in sorted(by_kind)
    )
)
hygiene = state.get("sessionHygiene") or {}
fields.extend([
    "raw_claude_processes=%d" % int(hygiene.get("raw_claude_processes", 0)),
    "unregistered_claude_panes=%d" % int(hygiene.get("unregistered_claude_panes", 0)),
    "hygiene_scan_ms=%d" % int(hygiene.get("hygiene_scan_ms", 0)),
])
print(" ".join(fields))
PY
)"
  printf 'subswitch heartbeat: %s\n' "$probe_counters"
  delta_reader="$(cd -P "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/daemon/probe_deltas.py"
  if [[ -f "$delta_reader" ]]; then
    probe_deltas="$(/usr/bin/python3 "$delta_reader" "$state" \
      "$config_dir/heartbeat-probe-samples.json" 2>/dev/null || true)"
    [[ -z "$probe_deltas" ]] || printf 'subswitch heartbeat: %s\n' "$probe_deltas"
  fi
  state_age="$(/usr/bin/python3 - "$state" <<'PY'
import os, sys, time
try:
    print(max(0, int(time.time() - os.stat(sys.argv[1]).st_mtime)))
except OSError:
    print(-1)
PY
)"
  if [[ "$state_age" == "-1" ]]; then
    report_failure "could not stat daemon state: $state"
  elif (( state_age > max_silence )); then
    report_failure "daemon state is stale (${state_age}s; limit ${max_silence}s)"
    if (( daemon_inactive )); then
      sustained_unavailable=1
    fi
  fi
fi

# Reuse this timer for operational evidence; no extra probes or pane input.
health_reader="$(cd -P "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/daemon/health.py"
if [[ -f "$health_reader" ]]; then
  health_args=(--root "$config_dir")
  if (( sustained_unavailable )); then
    health_args+=(--service-unavailable)
  fi
  if ! /usr/bin/python3 "$health_reader" "${health_args[@]}"; then
    escalation_message="$(/usr/bin/python3 - "$config_dir/health-report.json" <<'PY' || true
import json
import sys

try:
    report = json.load(open(sys.argv[1], encoding="utf-8"))
    escalations = report.get("engineeringEscalations", [])
    details = ["attempt %d; see %s" % (item["attempt"], item["owner"])
               for item in escalations if isinstance(item, dict)
               and item.get("status") == "escalation-required"
               and isinstance(item.get("attempt"), int)
               and isinstance(item.get("owner"), str)]
    if details:
        print("engineering escalation required (" + "; ".join(details) + ")")
except (OSError, ValueError, TypeError):
    pass
PY
)"
    report_failure "${escalation_message:-operational incident remains unresolved; see health-report/engineering owner}"
  fi
else
  report_failure "missing operational health reader: $health_reader"
fi

if (( failures )); then
  exit 1
fi
rm -f "$incident_marker"
printf 'subswitch heartbeat: healthy\n'
