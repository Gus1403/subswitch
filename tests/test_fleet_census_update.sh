#!/usr/bin/env bash
set -euo pipefail
repo_dir="$(cd "$(dirname "$0")/.." && pwd)"
source "$repo_dir/tests/shell_delivery_guard.sh"
install_test_delivery_guard
script="${FLEET_CENSUS_SCRIPT:-}"
if [[ -z "$script" ]]; then
  script="$(/usr/bin/python3 "$repo_dir/daemon/addons.py" paths fleet_census_script)"
fi
if [[ -z "$script" ]]; then
  printf 'PASS: optional fleet census has no configured integration\n'
  exit 0
fi
coord_prefix="$(/usr/bin/python3 "$repo_dir/daemon/addons.py" paths fleet_census_coord_prefix)"
[[ -n "$coord_prefix" ]] || { printf 'FAIL: configured census missing alert prefix\n' >&2; exit 1; }
if ! grep -q '^claude_code_update_once()' "$script"; then
  echo 'FAIL: census has no Claude update step' >&2
  exit 1
fi
root=$(mktemp -d /tmp/subswitch-fleet-update.XXXXXX)
trap 'rm -rf "$root"' EXIT
mkdir -p "$root/bin"
cat > "$root/bin/npm" <<'SH'
#!/usr/bin/env bash
case "$1 $2" in
  'ls -g') printf '{"dependencies":{"@anthropic-ai/claude-code":{"version":"%s"}}}\n' "$TEST_INSTALLED" ;;
  'view @anthropic-ai/claude-code@latest') printf '%s\n' "$TEST_LATEST" ;;
  'install --global') printf 'install %s\n' "$3" >> "$TEST_CALLS"; sleep "${TEST_SLEEP:-0}"
    [[ "${TEST_REMOVE_BIN:-0}" == 1 ]] && rm -f "$TEST_CLAUDE_BIN"
    exit "${TEST_INSTALL_RC:-0}" ;;
  *) exit 77 ;;
esac
SH
# Transient-unit launcher stub: record the options, then run the command synchronously.
cat > "$root/bin/systemd-run" <<'SH'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$TEST_LAUNCHES"
[[ "${TEST_LAUNCH_RC:-0}" == 0 ]] || exit "$TEST_LAUNCH_RC"
while [[ $# -gt 0 && "$1" == -* ]]; do shift; done
exec "$@"
SH
cat > "$root/bin/claude" <<'SH'
#!/usr/bin/env bash
echo 'unexpected claude invocation' >&2
exit 77
SH
chmod +x "$root/bin/npm" "$root/bin/systemd-run" "$root/bin/claude"
export PATH="$root/bin:$PATH" TEST_INSTALLED=2.1.280 TEST_LATEST=2.1.281

reset_bin() {
  export TEST_CLAUDE_BIN="$root/real-claude" FLEET_CENSUS_CLAUDE_BIN="$root/real-claude"
  printf '#!/usr/bin/env bash\nprintf "%%s (Claude Code)\\n" "${TEST_POST_VERSION:-2.1.281}"\n' > "$TEST_CLAUDE_BIN"
  chmod +x "$TEST_CLAUDE_BIN"
}
run_case() {
  local name=$1 clock=$2
  export FLEET_CENSUS_STATE_DIR="$root/$name" FLEET_CENSUS_LOG="$root/$name.log"
  export FLEET_CENSUS_NOW_UTC="2026-09-24T${clock}:00Z" TEST_CALLS="$root/$name.calls"
  export TEST_LAUNCHES="$root/$name.launches"
  mkdir -p "$FLEET_CENSUS_STATE_DIR"
  reset_bin
  bash "$script" --claude-update-only
}

run_case early 09:29
[[ ! -e "$root/early.calls" && ! -e "$root/early.launches" ]]

run_case behind 09:30
[[ "$(cat "$root/behind.calls")" == 'install @anthropic-ai/claude-code@2.1.281' ]]
grep -q -- '--unit=claude-daily-update-2026-09-24' "$root/behind.launches"
grep -q -- '--claude-update-install 2.1.280 2.1.281' "$root/behind.launches"
grep -q 'claude-code update launched unit=claude-daily-update-2026-09-24 2.1.280->2.1.281' "$root/behind.log"
grep -q 'claude-code update 2.1.280->2.1.281 verified' "$root/behind.log"
run_case behind 10:00
[[ "$(wc -l < "$root/behind.calls")" == 1 ]]

export TEST_INSTALLED=2.1.281
run_case current 09:30
[[ ! -e "$root/current.calls" && ! -e "$root/current.launches" ]]
grep -q 'claude-code current 2.1.281' "$root/current.log"
export TEST_INSTALLED=2.1.280

export TEST_SLEEP=1
export FLEET_CENSUS_STATE_DIR="$root/concurrent" FLEET_CENSUS_LOG="$root/concurrent.log"
export FLEET_CENSUS_NOW_UTC=2026-09-24T09:30:00Z TEST_CALLS="$root/concurrent.calls" TEST_LAUNCHES="$root/concurrent.launches"
mkdir -p "$FLEET_CENSUS_STATE_DIR"; reset_bin
bash "$script" --claude-update-only & first=$!
bash "$script" --claude-update-only & second=$!
wait "$first"; wait "$second"
[[ "$(wc -l < "$root/concurrent.calls")" == 1 ]]
export TEST_SLEEP=0

export TEST_INSTALL_RC=42
run_case failure 09:30 || true
grep -Fq "$coord_prefix CLAUDE-UPDATE-FAILED npm-install 2.1.280->2.1.281 rc=42" "$root/failure.log"
run_case failure 10:00
[[ "$(wc -l < "$root/failure.calls")" == 1 ]]
export TEST_INSTALL_RC=0

export TEST_REMOVE_BIN=1
run_case missing 09:30 || true
grep -Fq "$coord_prefix CLAUDE-UPDATE-FAILED missing $root/real-claude after 2.1.280->2.1.281" "$root/missing.log"
export TEST_REMOVE_BIN=0

export TEST_POST_VERSION=2.1.280
run_case wrongver 09:30 || true
grep -Fq "$coord_prefix CLAUDE-UPDATE-FAILED version expected=2.1.281 got=2.1.280 (Claude Code)" "$root/wrongver.log"
! grep -q 'verified' "$root/wrongver.log"
unset TEST_POST_VERSION

export TEST_LAUNCH_RC=5
if run_case launchfail 09:30; then echo 'launch failure unexpectedly succeeded' >&2; exit 1; fi
[[ ! -e "$root/launchfail.calls" ]]
grep -Fq "$coord_prefix CLAUDE-UPDATE-FAILED launch unit=claude-daily-update-2026-09-24 2.1.280->2.1.281 rc=5" "$root/launchfail.log"
export TEST_LAUNCH_RC=0

printf 'PASS: daily Claude update runs in its own unit, time gate, flock, verification, failure logs\n'
