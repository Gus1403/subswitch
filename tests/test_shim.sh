#!/usr/bin/env bash
# Linux Codex shim selection, isolation, and fail-closed behavior.

set -euo pipefail

# The invoking Codex lane may pin its own home. Each fixture below chooses
# whether to test a pinned override or an unpinned inherited home explicitly.
unset SUBSWITCH_CODEX_HOME_PIN

repo_dir="$(cd -P "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
source "$repo_dir/tests/shell_delivery_guard.sh"
install_test_delivery_guard
fixture_root="$(mktemp -d "${TMPDIR:-/tmp}/subswitch-shim.XXXXXX")"
fixture_root="$(cd -P "$fixture_root" && pwd)"
config_root="$fixture_root/config/subswitch"
fake_codex="$fixture_root/real-codex"
fake_codex_log="$fixture_root/fake-codex.log"
default_home="$fixture_root/home/.codex"
selected_home="$fixture_root/home/.codex-2"
third_home="$fixture_root/home/.codex-3"
fourth_home="$fixture_root/home/.codex-4"
override_home="$fixture_root/operator-override"
admissible_home="$fixture_root/admissible-home"
unavailable_home="$fixture_root/unavailable-home"
hung_home="$fixture_root/hung-home"
attacker_home="$fixture_root/attacker-home"
fake_ctl="$fixture_root/subswitchctl"
fake_ctl_log="$fixture_root/subswitchctl.log"
attacker_home_created=0

[[ ! -e "$attacker_home" ]] || {
  printf 'fixture path already exists: %s\n' "$attacker_home" >&2
  exit 1
}

cleanup() {
  if [[ "$attacker_home_created" == "1" ]]; then
    rm -f "$attacker_home/auth.json"
    rmdir "$attacker_home"
  fi
  rm -rf "$fixture_root"
}
trap cleanup EXIT

mkdir -p "$config_root" "$default_home" "$selected_home" "$third_home" \
  "$fourth_home" "$override_home" "$admissible_home" "$unavailable_home" \
  "$hung_home" "$attacker_home"
attacker_home_created=1
chmod 700 "$default_home" "$selected_home" "$third_home" "$fourth_home" \
  "$override_home" "$admissible_home" "$unavailable_home" "$hung_home" \
  "$attacker_home"
for home in "$default_home" "$selected_home" "$third_home" "$fourth_home" \
  "$override_home" "$admissible_home" "$unavailable_home" "$hung_home" \
  "$attacker_home"; do
  printf '{"tokens":{"account_id":"%s","access_token":"token"}}\n' "$home" > "$home/auth.json"
  chmod 600 "$home/auth.json"
done
# Variables expand when the generated fixture runs.
# shellcheck disable=SC2016
printf '%s\n' '#!/usr/bin/env bash' \
  'printf "home=%s args=%s\n" "${CODEX_HOME-}" "$*" >> "$SUBSWITCH_FAKE_CODEX_LOG"' \
  > "$fake_codex"
chmod +x "$fake_codex"
cat > "$fake_ctl" <<'SH'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$SUBSWITCH_FAKE_CTL_LOG"
[[ "${SUBSWITCH_FAKE_CTL_REFUSE:-0}" == 0 ]] || exit 1
if [[ "$1" == "codex-home" && "${2-}" == "--check" ]]; then
  [[ "${SUBSWITCH_FAKE_HANG_CHECK:-0}" == 0 ]] || sleep 999
  if [[ -n "${SUBSWITCH_FAKE_CHECK_JSON:-}" ]]; then
    printf '%s\n' "$SUBSWITCH_FAKE_CHECK_JSON"
    exit 0
  fi
  if [[ "$3" == "$SUBSWITCH_FAKE_EXHAUSTED_HOME" ]]; then
    printf '%s\n' '{"admissible":false,"reason":"exhausted","resetAt":1234}'
    exit 0
  fi
  if [[ "$3" == "$SUBSWITCH_FAKE_UNAVAILABLE_HOME" ]]; then
    exit 2
  fi
  printf '%s\n' '{"admissible":true,"reason":"ok","resetAt":null}'
  exit 0
fi
if [[ "$1" == "codex-home" && "${2-}" == "--record-stale-redirect" ]]; then
  [[ "${SUBSWITCH_FAKE_HANG_REDIRECT:-0}" == 0 ]] || sleep 999
  [[ -z "${SUBSWITCH_FAKE_REDIRECT_EXIT:-}" ]] || exit "$SUBSWITCH_FAKE_REDIRECT_EXIT"
  printf '%s\n' "$SUBSWITCH_FAKE_CTL_HOME"
  exit 0
fi
printf '%s\n' "$SUBSWITCH_FAKE_CTL_HOME"
SH
chmod +x "$fake_ctl"
printf '{"codex":{"homeGlob":"%s/.codex*"}}\n' "$fixture_root/home" \
  > "$config_root/config.json"
/usr/bin/python3 - "$config_root/state.json" "$default_home" "$selected_home" "$third_home" "$fourth_home" <<'PY'
import json, sys, time
path, *homes = sys.argv[1:]
now = time.time()
state = {
    "codexIdentities": {
        home: {"accountId": home, "email": home + "@example.test"}
        for home in homes
    },
    "snapshots": {
        "codex": {
            "provider": "codex",
            "active_account_id": homes[0],
            "accounts": [
                {
                    "account_id": home,
                    "windows": [{
                        "name": "weekly",
                        "used_percent": 10.0,
                        "kind": "weekly",
                        "resets_at": now + 3600,
                    }],
                    "observed_at": now,
                    "probe_succeeded_at": now,
                    "probe_allowed": True,
                }
                for home in homes
            ],
        }
    },
}
with open(path, "w") as out:
    json.dump(state, out)
PY

run_default() {
  env -u CODEX_HOME HOME="$fixture_root/home" \
    SUBSWITCH_CONFIG_HOME="$config_root" SUBSWITCH_REAL_CODEX="$fake_codex" \
    SUBSWITCH_FAKE_CODEX_LOG="$fake_codex_log" "$repo_dir/bin/codex" "$@"
}

run_override() {
  HOME="$fixture_root/home" CODEX_HOME="$override_home" \
    SUBSWITCH_CODEX_HOME_PIN=1 \
    SUBSWITCH_CONFIG_HOME="$config_root" SUBSWITCH_REAL_CODEX="$fake_codex" \
    SUBSWITCH_FAKE_CODEX_LOG="$fake_codex_log" "$repo_dir/bin/codex" "$@"
}

run_inherited() {
  local inherited_home="$1"
  shift
  HOME="$fixture_root/home" CODEX_HOME="$inherited_home" \
    SUBSWITCH_CONFIG_HOME="$config_root" SUBSWITCH_REAL_CODEX="$fake_codex" \
    SUBSWITCH_FAKE_CODEX_LOG="$fake_codex_log" SUBSWITCHCTL="$fake_ctl" \
    SUBSWITCH_FAKE_CTL_LOG="$fake_ctl_log" SUBSWITCH_FAKE_CTL_HOME="$selected_home" \
    SUBSWITCH_FAKE_EXHAUSTED_HOME="$override_home" \
    SUBSWITCH_FAKE_UNAVAILABLE_HOME="$unavailable_home" \
    "$@" "$repo_dir/bin/codex" --version >/dev/null
}

run_inherited_command() {
  local inherited_home="$1"
  shift
  HOME="$fixture_root/home" CODEX_HOME="$inherited_home" \
    SUBSWITCH_CONFIG_HOME="$config_root" SUBSWITCH_REAL_CODEX="$fake_codex" \
    SUBSWITCH_FAKE_CODEX_LOG="$fake_codex_log" SUBSWITCHCTL="$fake_ctl" \
    SUBSWITCH_FAKE_CTL_LOG="$fake_ctl_log" SUBSWITCH_FAKE_CTL_HOME="$selected_home" \
    SUBSWITCH_FAKE_EXHAUSTED_HOME="$override_home" \
    SUBSWITCH_FAKE_UNAVAILABLE_HOME="$unavailable_home" \
    "$repo_dir/bin/codex" "$@" >/dev/null
}

assert_single_stderr() {
  local expected="$1"
  [[ "$(< "$stderr_file")" == "$expected" ]] || {
    printf 'expected stderr %s, got: %s\n' "$expected" "$(< "$stderr_file")" >&2
    return 1
  }
}

assert_exec_kept_home() {
  local expected_home="$1"
  local expected_args="$2"
  [[ "$(tail -n 1 "$fake_codex_log")" == "home=$expected_home args=$expected_args" ]] || {
    printf 'expected final fake Codex exec with home=%s args=%s, got: %s\n' \
      "$expected_home" "$expected_args" "$(tail -n 1 "$fake_codex_log")" >&2
    return 1
  }
}

run_via_control() {
  env -u CODEX_HOME HOME="$fixture_root/home" \
    SUBSWITCH_CONFIG_HOME="$config_root" SUBSWITCH_REAL_CODEX="$fake_codex" \
    SUBSWITCH_FAKE_CODEX_LOG="$fake_codex_log" SUBSWITCHCTL="$fake_ctl" \
    SUBSWITCH_FAKE_CTL_LOG="$fake_ctl_log" SUBSWITCH_FAKE_CTL_HOME="$selected_home" \
    "$repo_dir/bin/codex" "$@"
}

write_pointer() {
  printf '%s\n' "$1" > "$config_root/codex-current"
  chmod 600 "$config_root/codex-current"
}

expect_rejected() {
  if run_default --version >/dev/null 2>&1; then
    printf 'expected pointer rejection after case %s\n' "${pointer_case:-unknown}" >&2
    return 1
  fi
}

write_pointer "$default_home"
run_default --version
[[ "$(tail -n 1 "$fake_codex_log")" == "home=$default_home args=--version" ]]

write_pointer "$selected_home"
canary='SHIM_SECRET_CANARY_7d2ce'
run_default prompt "$canary"
[[ "$(tail -n 1 "$fake_codex_log")" == "home=$selected_home args=prompt $canary" ]]
if grep -R -F "$canary" "$config_root" >/dev/null; then
  printf 'credential token leaked to subswitch state\n' >&2
  exit 1
fi

run_override --version
[[ "$(tail -n 1 "$fake_codex_log")" == "home=$override_home args=--version" ]]

# S8: an inherited admissible home is retained after the persisted-state check.
stderr_file="$fixture_root/stderr"
: > "$fake_ctl_log"
run_inherited "$admissible_home" env 2> "$stderr_file"
[[ "$(tail -n 1 "$fake_codex_log")" == "home=$admissible_home args=--version" ]]
[[ ! -s "$stderr_file" ]]
[[ "$(< "$fake_ctl_log")" == "codex-home --check $admissible_home" ]]

# S8: PIN=1 deliberately retains a home without consulting control state.
: > "$fake_ctl_log"
run_inherited "$override_home" env SUBSWITCH_CODEX_HOME_PIN=1 2> "$stderr_file"
[[ "$(tail -n 1 "$fake_codex_log")" == "home=$override_home args=--version" ]]
[[ ! -s "$stderr_file" ]]
[[ ! -s "$fake_ctl_log" ]]

# Replacement validation uses the explicit configured roster, while the
# earlier selector fixtures retain Linux homeGlob coverage.
printf '{"codex":{"homes":["%s","%s","%s","%s"]}}\n' \
  "$default_home" "$selected_home" "$third_home" "$fourth_home" \
  > "$config_root/config.json"

printf 'S8 P1-2: valid stale reasons redirect; malformed replies fail open\n'
for stale_reason in exhausted walled excluded mode unknown-home auth login-dead; do
  reset_json=1234
  reset_label=1970-01-01T00:20:34Z
  [[ "$stale_reason" != "excluded" && "$stale_reason" != "auth" &&
     "$stale_reason" != "login-dead" ]] || {
    reset_json=null
    reset_label=n/a
  }
  : > "$fake_ctl_log"
  run_inherited "$override_home" \
    env "SUBSWITCH_FAKE_CHECK_JSON={\"admissible\":false,\"reason\":\"$stale_reason\",\"resetAt\":$reset_json}" \
    2> "$stderr_file"
  [[ "$(tail -n 1 "$fake_codex_log")" == "home=$selected_home args=--version" ]] || {
    printf 'stale reason %s did not redirect to the selected home\n' "$stale_reason" >&2
    exit 1
  }
  assert_single_stderr \
    "subswitch codex: CODEX_HOME=$override_home is $stale_reason (reset $reset_label); using $selected_home"
  [[ "$(sed -n '1p' "$fake_ctl_log")" == "codex-home --check $override_home" ]]
  [[ "$(sed -n '2p' "$fake_ctl_log")" == "codex-home --record-stale-redirect" ]]
done
grep -F "event=stale-home-redirect inherited=$override_home reason=exhausted selected=$selected_home" \
  "$config_root/logs/shim.log" >/dev/null
grep -F "event=stale-home-redirect inherited=$override_home reason=auth selected=$selected_home" \
  "$config_root/logs/shim.log" >/dev/null

printf 'S8 review26 P1-1: exact check schema and non-negative resetAt\n'
for malformed_json in \
  '{"admissible":false,"reason":"exhausted","resetAt":1234,"extra":true}' \
  '{"admissible":false,"reason":"exhausted","resetAt":-1}'
do
  : > "$fake_ctl_log"
  run_inherited "$override_home" \
    env "SUBSWITCH_FAKE_CHECK_JSON=$malformed_json" \
    2> "$stderr_file"
  assert_exec_kept_home "$override_home" '--version'
  assert_single_stderr \
    "subswitch codex: admissibility check unavailable (malformed response); keeping CODEX_HOME=$override_home"
  [[ "$(wc -l < "$fake_ctl_log")" -eq 1 ]]
done

: > "$fake_ctl_log"
run_inherited "$override_home" \
  env 'SUBSWITCH_FAKE_CHECK_JSON={"admissible":false,"reason":"exhausted","resetAt":null}' \
  2> "$stderr_file"
assert_exec_kept_home "$selected_home" '--version'
assert_single_stderr \
  "subswitch codex: CODEX_HOME=$override_home is exhausted (reset n/a); using $selected_home"
[[ "$(wc -l < "$fake_ctl_log")" -eq 2 ]]

printf 'S8 review26 P1-2: replacement home is configured, private, and under HOME\n'
: > "$fake_ctl_log"
run_inherited "$override_home" \
  env \
    "SUBSWITCH_FAKE_CTL_HOME=$attacker_home" \
    'SUBSWITCH_FAKE_CHECK_JSON={"admissible":false,"reason":"exhausted","resetAt":1234}' \
  2> "$stderr_file"
assert_exec_kept_home "$override_home" '--version'
assert_single_stderr \
  "subswitch codex: replacement selection failed (malformed or unsafe response); keeping CODEX_HOME=$override_home"
[[ "$(wc -l < "$fake_ctl_log")" -eq 2 ]]

: > "$fake_ctl_log"
run_inherited "$override_home" \
  env 'SUBSWITCH_FAKE_CHECK_JSON={"admissible":false,"reason":"ok","resetAt":"garbage"}' \
  2> "$stderr_file"
assert_exec_kept_home "$override_home" '--version'
assert_single_stderr \
  "subswitch codex: admissibility check unavailable (malformed response); keeping CODEX_HOME=$override_home"
[[ "$(wc -l < "$fake_ctl_log")" -eq 1 ]]

# S8: a failed control check is fail-open and never requests a replacement.
: > "$fake_ctl_log"
run_inherited "$unavailable_home" env 2> "$stderr_file"
[[ "$(tail -n 1 "$fake_codex_log")" == "home=$unavailable_home args=--version" ]]
assert_single_stderr \
  "subswitch codex: admissibility check unavailable (exit 2); keeping CODEX_HOME=$unavailable_home"
[[ "$(< "$fake_ctl_log")" == "codex-home --check $unavailable_home" ]]

printf 'S8 P1-1: each control invocation has a five-second deadline\n'
: > "$fake_ctl_log"
: > "$fake_codex_log"
started_at="$(date +%s)"
run_inherited "$hung_home" env SUBSWITCH_FAKE_HANG_CHECK=1 2> "$stderr_file"
elapsed_seconds="$(( $(date +%s) - started_at ))"
[[ "$elapsed_seconds" -le 6 ]] || {
  printf 'S8 P1-1 FAIL: check deadline took %ss\n' "$elapsed_seconds" >&2
  exit 1
}
assert_single_stderr \
  "subswitch codex: admissibility check unavailable (timed out after 5s); keeping CODEX_HOME=$hung_home"
assert_exec_kept_home "$hung_home" '--version'

: > "$fake_ctl_log"
: > "$fake_codex_log"
started_at="$(date +%s)"
run_inherited "$override_home" \
  env SUBSWITCH_FAKE_HANG_REDIRECT=1 \
  'SUBSWITCH_FAKE_CHECK_JSON={"admissible":false,"reason":"exhausted","resetAt":1234}' \
  2> "$stderr_file"
elapsed_seconds="$(( $(date +%s) - started_at ))"
[[ "$elapsed_seconds" -le 6 ]] || {
  printf 'S8 P1-1 FAIL: replacement deadline took %ss\n' "$elapsed_seconds" >&2
  exit 1
}
assert_single_stderr \
  "subswitch codex: replacement selection failed (timed out after 5s); keeping CODEX_HOME=$override_home"
assert_exec_kept_home "$override_home" '--version'

: > "$fake_ctl_log"
: > "$fake_codex_log"
run_inherited "$override_home" \
  env SUBSWITCH_FAKE_REDIRECT_EXIT=23 \
  'SUBSWITCH_FAKE_CHECK_JSON={"admissible":false,"reason":"exhausted","resetAt":1234}' \
  2> "$stderr_file"
assert_single_stderr \
  "subswitch codex: replacement selection failed (exit 23); keeping CODEX_HOME=$override_home"
assert_exec_kept_home "$override_home" '--version'

printf 'S8 P1-3: explicit auth commands pin inherited CODEX_HOME\n'
: > "$fake_ctl_log"
: > "$fake_codex_log"
run_inherited_command "$override_home" exec auth 2> "$stderr_file"
assert_exec_kept_home "$selected_home" 'exec auth'
assert_single_stderr \
  "subswitch codex: CODEX_HOME=$override_home is exhausted (reset 1970-01-01T00:20:34Z); using $selected_home"
[[ "$(wc -l < "$fake_ctl_log")" -eq 2 ]]

: > "$fake_ctl_log"
: > "$fake_codex_log"
HOME="$fixture_root/home" CODEX_HOME="$override_home" \
  SUBSWITCH_CONFIG_HOME="$config_root" SUBSWITCH_REAL_CODEX="$fake_codex" \
  SUBSWITCH_FAKE_CODEX_LOG="$fake_codex_log" SUBSWITCHCTL="$fake_ctl" \
  SUBSWITCH_FAKE_CTL_LOG="$fake_ctl_log" SUBSWITCH_FAKE_CTL_HOME="$selected_home" \
  SUBSWITCH_FAKE_EXHAUSTED_HOME="$override_home" \
  "$repo_dir/bin/codex" login 2> "$stderr_file"
[[ ! -s "$stderr_file" ]]
[[ ! -s "$fake_ctl_log" ]]
assert_exec_kept_home "$override_home" 'login'

: > "$fake_ctl_log"
: > "$fake_codex_log"
SUBSWITCH_ALLOW_LOGOUT=1 \
  run_inherited_command "$override_home" logout 2> "$stderr_file"
[[ ! -s "$fake_ctl_log" ]]
grep -F 'codex logout REVOKES a login' "$stderr_file" >/dev/null
grep -F 'proceeding: SUBSWITCH_ALLOW_LOGOUT=1' "$stderr_file" >/dev/null
assert_exec_kept_home "$override_home" 'logout'

printf '%s\n%s\n' "$selected_home" extra > "$config_root/codex-current"
chmod 600 "$config_root/codex-current"
pointer_case=multiple-lines
expect_rejected
write_pointer "$fixture_root/outside"
pointer_case=outside-roster
expect_rejected
write_pointer "$selected_home/.."
pointer_case=noncanonical
expect_rejected
write_pointer "$selected_home"
chmod 644 "$config_root/codex-current"
pointer_case=mode
expect_rejected
rm -f "$config_root/codex-current"
ln -s "$fixture_root/pointer-target" "$config_root/codex-current"
printf '%s\n' "$selected_home" > "$fixture_root/pointer-target"
chmod 600 "$fixture_root/pointer-target"
pointer_case=symlink
expect_rejected

rm -f "$config_root/codex-current"
write_pointer "$selected_home"
chmod 644 "$selected_home/auth.json"
run_default --version
[[ "$(tail -n 1 "$fake_codex_log")" == "home=$default_home args=--version" ]]
[[ "$(< "$config_root/codex-current")" == "$default_home" ]]
chmod 600 "$selected_home/auth.json"
mv "$selected_home/auth.json" "$selected_home/auth.real"
ln -s auth.real "$selected_home/auth.json"
write_pointer "$selected_home"
run_default --version
[[ "$(tail -n 1 "$fake_codex_log")" == "home=$default_home args=--version" ]]
[[ "$(< "$config_root/codex-current")" == "$default_home" ]]

rm -f "$selected_home/auth.json"
mv "$selected_home/auth.real" "$selected_home/auth.json"
chmod 600 "$selected_home/auth.json"
write_pointer "$selected_home"
run_via_control --version
[[ "$(tail -n 1 "$fake_ctl_log")" == "codex-home" ]]
[[ "$(tail -n 1 "$fake_codex_log")" == "home=$selected_home args=--version" ]]
before_lines="$(wc -l < "$fake_codex_log")"
if SUBSWITCH_FAKE_CTL_REFUSE=1 run_via_control --version >/dev/null 2>&1; then
  printf 'expected subswitchctl refusal to fail closed\n' >&2
  exit 1
fi
[[ "$(wc -l < "$fake_codex_log")" == "$before_lines" ]]

printf 'PASS: Linux Codex shim selection and isolation fixtures\n'
