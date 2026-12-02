#!/usr/bin/env bash
set -euo pipefail

repo_dir="$(cd -P "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
source "$repo_dir/tests/shell_delivery_guard.sh"
install_test_delivery_guard
grep -F 'registry_link="$local_bin/forge-registry-update"' "$repo_dir/install.sh" >/dev/null
grep -F '"$HOME/.config/forge"' "$repo_dir/install.sh" >/dev/null
fixture="$(mktemp -d)"
scan_pid=
upsert_pid=
early_scan_pid=
writer_two_pid=

wait_within_five() {
  local child_pid="$1"
  local label="$2"
  local timeout_marker="$fixture/${label}.timeout"
  local watchdog_pid
  local wait_status=0
  (
    sleep 5
    : > "$timeout_marker"
    kill -KILL "$child_pid" 2>/dev/null || true
  ) &
  watchdog_pid=$!
  wait "$child_pid" || wait_status=$?
  if [ -e "$timeout_marker" ]; then
    wait "$watchdog_pid" || true
    echo "FAIL: $label did not exit within 5 seconds" >&2
    return 1
  fi
  kill "$watchdog_pid" 2>/dev/null || true
  wait "$watchdog_pid" 2>/dev/null || true
  return "$wait_status"
}

cleanup() {
  local status=$?
  local child_pid
  local watchdog_pid
  trap - EXIT
  for fd in "${release_fd:-}" "${early_release_fd:-}"; do
    [ -n "$fd" ] && printf '1' 2>/dev/null >&"$fd" || true
  done
  (
    sleep 5
    for child_pid in "$scan_pid" "$upsert_pid" "$early_scan_pid" "$writer_two_pid"; do
      [ -n "$child_pid" ] && kill -KILL "$child_pid" 2>/dev/null || true
    done
  ) &
  watchdog_pid=$!
  for child_pid in "$scan_pid" "$upsert_pid" "$early_scan_pid" "$writer_two_pid"; do
    [ -n "$child_pid" ] && kill -TERM "$child_pid" 2>/dev/null || true
  done
  for child_pid in "$scan_pid" "$upsert_pid" "$early_scan_pid" "$writer_two_pid"; do
    [ -n "$child_pid" ] && wait "$child_pid" 2>/dev/null || true
  done
  kill "$watchdog_pid" 2>/dev/null || true
  wait "$watchdog_pid" 2>/dev/null || true
  rm -rf "$fixture"
  exit "$status"
}
trap cleanup EXIT
mkdir -p "$fixture/.config/forge"

uuid_one=123e4567-e89b-12d3-a456-426614174000
uuid_two=123e4567-e89b-12d3-a456-426614174001

# Preserve complete sibling rows, including Codex's fifth-column discriminator.
printf 'shell-139\tsibling\t/work/sibling\t123e4567-e89b-12d3-a456-426614174099\n' \
  > "$fixture/.config/forge/registry.tsv"
printf 'codex-shell\tagent\t/work/codex\t123e4567-e89b-12d3-a456-426614174098\tcodex\n' \
  >> "$fixture/.config/forge/registry.tsv"

HOME="$fixture" bash "$repo_dir/integration/forge/forge-registry-update" \
  --upsert shell-139 agent /work "$uuid_one" >/dev/null 2>&1
expected=$(printf 'shell-139\tagent\t/work\t%s' "$uuid_one")
grep -Fx "$expected" "$fixture/.config/forge/registry.tsv" >/dev/null
grep -Fx $'shell-139\tsibling\t/work/sibling\t123e4567-e89b-12d3-a456-426614174099' \
  "$fixture/.config/forge/registry.tsv" >/dev/null
grep -Fx $'codex-shell\tagent\t/work/codex\t123e4567-e89b-12d3-a456-426614174098\tcodex' \
  "$fixture/.config/forge/registry.tsv" >/dev/null

# Re-resolving the same pane replaces its binding instead of leaving an
# ambiguous pair that the daemon's conservative registry fallback would reject.
HOME="$fixture" bash "$repo_dir/integration/forge/forge-registry-update" \
  --upsert shell-139 agent /work "$uuid_two" >/dev/null 2>&1
expected=$(printf 'shell-139\tagent\t/work\t%s' "$uuid_two")
grep -Fx "$expected" "$fixture/.config/forge/registry.tsv" >/dev/null
grep -Fx $'shell-139\tsibling\t/work/sibling\t123e4567-e89b-12d3-a456-426614174099' \
  "$fixture/.config/forge/registry.tsv" >/dev/null
grep -Fx $'codex-shell\tagent\t/work/codex\t123e4567-e89b-12d3-a456-426614174098\tcodex' \
  "$fixture/.config/forge/registry.tsv" >/dev/null

if HOME="$fixture" bash "$repo_dir/integration/forge/forge-registry-update" \
  --upsert shell-139 agent /work not-a-uuid >/dev/null 2>&1; then
  echo "FAIL: malformed UUID was accepted" >&2
  exit 1
fi

# Pause a live scan after it owns both locks, then start an upsert. The upsert
# must remain blocked until release, and its later transaction must re-read and
# preserve the scan row rather than replacing a stale pre-scan snapshot.
mkdir -p "$fixture/bin" "$fixture/proc/777"
printf 'claude\n' > "$fixture/proc/777/comm"
python3 - "$fixture/proc" <<'PYFIXTURE'
import sys
from pathlib import Path
root = Path(sys.argv[1])
(root / "stat").write_text("btime 1700000000\n")
(root / "777/stat").write_text("777 (claude) S " + "0 " * 18 + "100\n")
(root / "777/status").write_text("PPid:\t1\n")
PYFIXTURE
printf 'claude\000--resume\000123e4567-e89b-12d3-a456-426614174097\000' \
  > "$fixture/proc/777/cmdline"
# Behave like tmux 3.4: render the -F format by substituting the fields and
# emit it with NO escape processing (a literal backslash-t stays literal).
cat > "$fixture/bin/tmux" <<'STUB'
#!/usr/bin/env bash
if [ "$1" = list-panes ]; then
  fmt=""
  while [ $# -gt 0 ]; do [ "$1" = -F ] && { fmt=$2; shift; }; shift; done
  fmt=${fmt//'#{session_name}'/scanned}
  fmt=${fmt//'#{window_name}'/agent}
  fmt=${fmt//'#{pane_pid}'/777}
  fmt=${fmt//'#{pane_current_path}'//work/scanned}
  printf '%s\n' "$fmt"
fi
STUB
chmod +x "$fixture/bin/tmux"

# A second writer that exits before opening the blocked FIFO must not leave
# the first writer held by inherited parent endpoints.
early_ready="$fixture/early-scan.locked.fifo"
early_release="$fixture/early-scan.release.fifo"
early_blocked="$fixture/early-upsert.blocked.fifo"
mkfifo "$early_ready" "$early_release" "$early_blocked"
exec {early_ready_guard_fd}<>"$early_ready"
exec {early_release_fd}<>"$early_release"
exec {early_blocked_guard_fd}<>"$early_blocked"
(
  exec {early_ready_guard_fd}>&- {early_release_fd}>&- {early_blocked_guard_fd}>&-
  HOME="$fixture" FORGE_PROC_ROOT="$fixture/proc" PATH="$fixture/bin:$PATH" \
    FORGE_REGISTRY_TEST_LOCK_READY="$early_ready" \
    FORGE_REGISTRY_TEST_LOCK_RELEASE="$early_release" \
    bash "$repo_dir/integration/forge/forge-registry-update" >/dev/null 2>&1
) &
early_scan_pid=$!
IFS= read -r -t 5 locked <&$early_ready_guard_fd || {
  echo "FAIL: early-exit scan did not reach registry lock" >&2
  exit 1
}
[ "$locked" = locked ] || { echo "FAIL: invalid early-exit scan handshake" >&2; exit 1; }
exec {early_ready_guard_fd}>&-

(
  exec {early_ready_guard_fd}>&- {early_release_fd}>&- {early_blocked_guard_fd}>&-
  exit 0
) &
writer_two_pid=$!
exec {early_blocked_read_fd}<"$early_blocked"
exec {early_blocked_guard_fd}>&-
if IFS= read -r -t 5 unexpected <&$early_blocked_read_fd; then
  echo "FAIL: early-exit writer unexpectedly signaled blocked" >&2
  exit 1
fi
wait "$writer_two_pid"
writer_two_pid=
printf '1' >&$early_release_fd
wait_within_five "$early_scan_pid" early-exit-scan || exit 1
early_scan_pid=
exec {early_release_fd}>&- {early_blocked_read_fd}<&-

# Pause a live scan after it owns both locks, then start an upsert. The upsert
# must remain blocked until release, and its later transaction must re-read and
# preserve the scan row rather than replacing a stale pre-scan snapshot.
ready="$fixture/scan.locked.fifo"
release="$fixture/scan.release.fifo"
blocked="$fixture/upsert.blocked.fifo"
mkfifo "$ready" "$release" "$blocked"
exec {ready_guard_fd}<>"$ready"
exec {release_fd}<>"$release"
exec {blocked_guard_fd}<>"$blocked"
(
  exec {ready_guard_fd}>&- {release_fd}>&- {blocked_guard_fd}>&-
  HOME="$fixture" FORGE_PROC_ROOT="$fixture/proc" PATH="$fixture/bin:$PATH" \
    FORGE_REGISTRY_TEST_LOCK_READY="$ready" \
    FORGE_REGISTRY_TEST_LOCK_RELEASE="$release" \
    bash "$repo_dir/integration/forge/forge-registry-update" >/dev/null 2>&1
) &
scan_pid=$!
IFS= read -r -t 5 locked <&$ready_guard_fd || {
  echo "FAIL: scan did not reach registry lock" >&2
  exit 1
}
[ "$locked" = locked ] || { echo "FAIL: invalid scan handshake" >&2; exit 1; }
exec {ready_guard_fd}>&-

(
  exec {ready_guard_fd}>&- {release_fd}>&- {blocked_guard_fd}>&-
  HOME="$fixture" FORGE_PROC_ROOT="$fixture/proc" PATH="$fixture/bin:$PATH" \
    FORGE_REGISTRY_TEST_BLOCKED="$blocked" \
    bash "$repo_dir/integration/forge/forge-registry-update" --upsert \
      concurrent agent /work/concurrent \
      123e4567-e89b-12d3-a456-000000000001 >/dev/null 2>&1
) &
upsert_pid=$!
IFS= read -r -t 5 lock_state <&$blocked_guard_fd || {
  echo "FAIL: concurrent upsert did not block on the registry lock" >&2
  exit 1
}
[ "$lock_state" = blocked ] || { echo "FAIL: invalid blocked handshake" >&2; exit 1; }
exec {blocked_guard_fd}>&-
if grep -F $'concurrent\tagent\t' "$fixture/.config/forge/registry.tsv" >/dev/null; then
  echo "FAIL: blocked upsert changed registry before lock release" >&2
  exit 1
fi
printf '1' >&$release_fd
wait_within_five "$scan_pid" scan-writer || exit 1
scan_pid=
wait_within_five "$upsert_pid" upsert-writer || exit 1
upsert_pid=
exec {release_fd}>&-

grep -Fx $'scanned\tagent\t/work/scanned\t123e4567-e89b-12d3-a456-426614174097' \
  "$fixture/.config/forge/registry.tsv" >/dev/null
grep -Fx $'concurrent\tagent\t/work/concurrent\t123e4567-e89b-12d3-a456-000000000001' \
  "$fixture/.config/forge/registry.tsv" >/dev/null

echo "PASS: forge registry live-process upsert"
