#!/usr/bin/env bash
# Offline contract tests for the systemd heartbeat.

set -euo pipefail

repo_dir="$(cd -P "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
source "$repo_dir/tests/shell_delivery_guard.sh"
install_test_delivery_guard
failures=0

check() {
  if [[ "$2" == "$3" ]]; then
    printf '  ok   %s\n' "$1"
  else
    printf '  FAIL %s (expected %s, got %s)\n' "$1" "$2" "$3"
    failures=$((failures + 1))
  fi
}

make_fixture() {
  local root="$1" active="$2" age="$3"
  mkdir -p "$root/bin" "$root/config"
  cat > "$root/bin/systemctl" <<EOF
#!/usr/bin/env bash
if [[ "\$*" == *"is-active"* ]]; then
  [[ "$active" == 1 ]] && exit 0 || exit 3
fi
if [[ "\$*" == *" show "* ]]; then
  [[ "$active" == 1 ]] && echo 'ActiveState=active' || echo 'ActiveState=failed'
  echo 'SubState=running'
  echo 'ExecMainStatus=0'
  exit 0
fi
exit 0
EOF
  cat > "$root/bin/journalctl" <<'EOF'
#!/usr/bin/env bash
echo 'subswitchd: provider=claude reason=healthy'
EOF
  chmod +x "$root/bin/systemctl" "$root/bin/journalctl"
  /usr/bin/python3 - "$root/config/state.json" "$age" <<'PY'
import json, os, sys, time
with open(sys.argv[1], "w") as output:
    json.dump({"probeCounters": {
        "probes_direct": 7,
        "probes_switch": 2,
        "probes_skipped_budget": 11,
        "http_429": 3,
        "http_429_by_kind": {"direct": 2, "telemetry": 1},
        "backoff_active": 5,
    }}, output)
when = time.time() - int(sys.argv[2])
os.utime(sys.argv[1], (when, when))
PY
}

set_journal_failure() {
  local root="$1"
  cat > "$root/bin/journalctl" <<'EOF'
#!/usr/bin/env bash
echo 'journal unavailable' >&2
exit 1
EOF
  chmod +x "$root/bin/journalctl"
}

run() {
  local root="$1"
  PATH="$root/bin:$PATH" SUBSWITCH_CONFIG_HOME="$root/config" \
    "$repo_dir/bin/heartbeat.sh" >"$root/out" 2>"$root/err"
}

printf 'heartbeat: systemd health\n'
root="$(mktemp -d)"; make_fixture "$root" 1 1
if run "$root"; then rc=0; else rc=$?; fi
check 'healthy service succeeds' 0 "$rc"
check 'uses systemctl status' 1 "$(grep -c 'ActiveState=active' "$root/out")"
check 'uses daemon journal' 1 "$(grep -c 'provider=claude' "$root/out")"
check 'exposes all counters in one line' 1 "$(grep -c 'probes_direct=7 probes_switch=2 probes_skipped_budget=11 http_429=3 backoff_active=5 http_429_by_kind=direct:2,telemetry:1 raw_claude_processes=0 unregistered_claude_panes=0 hygiene_scan_ms=0' "$root/out")"
check 'first heartbeat includes zero rolling deltas' 1 "$(grep -c 'http_429_delta_1h=0' "$root/out")"
printf 'broken' > "$root/config/heartbeat-probe-samples.json"
if run "$root"; then rc=0; else rc=$?; fi
check 'corrupt probe history does not fail heartbeat' 0 "$rc"
check 'corrupt history starts fresh' 1 "$(grep -c 'http_429_delta_24h=0' "$root/out")"

root="$(mktemp -d)"; make_fixture "$root" 0 1
if run "$root"; then rc=0; else rc=$?; fi
check 'inactive service fails' 1 "$([[ "$rc" -ne 0 ]] && echo 1 || echo 0)"
check 'inactive service diagnosis' 1 "$(grep -c 'not active' "$root/err")"

root="$(mktemp -d)"; make_fixture "$root" 1 301
if run "$root"; then rc=0; else rc=$?; fi
check 'stale completed tick fails' 1 "$([[ "$rc" -ne 0 ]] && echo 1 || echo 0)"
check 'stale state diagnosis' 1 "$(grep -c 'state is stale' "$root/err")"

root="$(mktemp -d)"; make_fixture "$root" 1 1; rm "$root/config/state.json"
if run "$root"; then rc=0; else rc=$?; fi
check 'missing state fails closed' 1 "$([[ "$rc" -ne 0 ]] && echo 1 || echo 0)"

root="$(mktemp -d)"; make_fixture "$root" 1 1; set_journal_failure "$root"
if run "$root"; then rc=0; else rc=$?; fi
check 'journal failure remains diagnostic failure' 1 "$([[ "$rc" -ne 0 ]] && echo 1 || echo 0)"
check 'journal failure does not label daemon unavailable' 0 "$(grep -c 'service-unavailable' "$root/config/health-report.json")"

root="$(mktemp -d)"; make_fixture "$root" 0 1
if run "$root"; then rc=0; else rc=$?; fi
check 'fresh inactive service has no sustained-unavailable evidence' 0 "$(grep -c 'service-unavailable' "$root/config/health-report.json")"

root="$(mktemp -d)"; make_fixture "$root" 0 301
if run "$root"; then rc=0; else rc=$?; fi
check 'inactive service past normal max age is unavailable' 1 "$(grep -c 'service-unavailable' "$root/config/health-report.json")"

if (( failures )); then
  printf 'FAIL: heartbeat suite (%d)\n' "$failures"
  exit 1
fi
printf 'PASS: heartbeat suite\n'
