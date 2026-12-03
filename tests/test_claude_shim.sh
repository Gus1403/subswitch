#!/usr/bin/env bash
set -euo pipefail

repo_dir="$(cd -P "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
source "$repo_dir/tests/shell_delivery_guard.sh"
install_test_delivery_guard
fixture_root="$(cd -P "$(mktemp -d /tmp/subswitch-claude-shim.XXXXXX)" && pwd)"
config_root="$fixture_root/config/subswitch"
home_one="$fixture_root/claude-one"
home_two="$fixture_root/claude-two"
fake_claude="$fixture_root/real-claude"
log="$fixture_root/real-claude.log"
cleanup() { rm -rf "$fixture_root"; }
trap cleanup EXIT

mkdir -p "$config_root" "$home_one" "$home_two"
chmod 700 "$home_one" "$home_two"
printf '%s\n' '{"email":"one@example.test","organizationUuid":"org-one","accessToken":"canary-one"}' > "$home_one/.credentials.json"
printf '%s\n' '{"email":"two@example.test","organizationUuid":"org-two","accessToken":"canary-two"}' > "$home_two/.credentials.json"
chmod 600 "$home_one/.credentials.json" "$home_two/.credentials.json"
# JSON escaping is unnecessary for mktemp paths.
printf '{"claude":{"homes":["%s","%s"]}}\n' "$home_one" "$home_two" > "$config_root/config.json"
# Variables expand when the generated fixture runs.
# shellcheck disable=SC2016
printf '%s\n' '#!/usr/bin/env bash' 'printf "%s|%s\n" "$CLAUDE_CONFIG_DIR" "$*" >> "$SUBSWITCH_FAKE_CLAUDE_LOG"' > "$fake_claude"
chmod +x "$fake_claude"

run_shim() {
  env -u CLAUDE_CONFIG_DIR -u ANTHROPIC_API_KEY -u ANTHROPIC_AUTH_TOKEN \
    SUBSWITCH_CONFIG_HOME="$config_root" SUBSWITCH_REAL_CLAUDE="$fake_claude" \
    SUBSWITCH_FAKE_CLAUDE_LOG="$log" "$repo_dir/bin/claude" "$@"
}

# Missing pointer bootstraps exactly once to the first configured home.
run_shim --version
[[ "$(tail -n 1 "$log")" == "$home_one|--settings {\"effortLevel\":\"high\"} --version" ]]
[[ "$(cat "$config_root/claude-current")" == "$home_one" ]]
[[ "$(/usr/bin/python3 - "$config_root/claude-current" <<'PY'
import os, stat, sys
print(oct(stat.S_IMODE(os.stat(sys.argv[1]).st_mode))[2:])
PY
)" == 600 ]]

printf '%s\n' "$home_two" > "$config_root/claude-current"
chmod 600 "$config_root/claude-current"
run_shim status
[[ "$(tail -n 1 "$log")" == "$home_two|--settings {\"effortLevel\":\"high\"} status" ]]
run_shim --settings '{"effortLevel":"high"}' --model opus
[[ "$(tail -n 1 "$log")" == "$home_two|--settings {\"effortLevel\":\"high\"} --model opus" ]]
run_shim --settings '{"effortLevel":"high","env":{"CLAUDE_CODE_AUTO_COMPACT_WINDOW":"300k"}}' --model sonnet
[[ "$(tail -n 1 "$log")" == "$home_two|--settings {\"effortLevel\":\"high\",\"env\":{\"CLAUDE_CODE_AUTO_COMPACT_WINDOW\":\"300k\"}} --model sonnet" ]]
run_shim --settings /work/settings.json --model opus
[[ "$(tail -n 1 "$log")" == "$home_two|--settings /work/settings.json --model opus" ]]
run_shim --settings=/work/settings.json --model opus
[[ "$(tail -n 1 "$log")" == "$home_two|--settings=/work/settings.json --model opus" ]]
run_shim --effort xhigh --model opus
[[ "$(tail -n 1 "$log")" == "$home_two|--effort xhigh --model opus" ]]
run_shim --effort=xhigh --model opus
[[ "$(tail -n 1 "$log")" == "$home_two|--effort=xhigh --model opus" ]]

# Explicit callers retain their selected home and do not hit pointer checks.
CLAUDE_CONFIG_DIR="$fixture_root/operator-home" SUBSWITCH_CONFIG_HOME="$config_root" \
  SUBSWITCH_REAL_CLAUDE="$fake_claude" SUBSWITCH_FAKE_CLAUDE_LOG="$log" \
  "$repo_dir/bin/claude" auth status
[[ "$(tail -n 1 "$log")" == "$fixture_root/operator-home|--settings {\"effortLevel\":\"high\"} auth status" ]]
CLAUDE_CONFIG_DIR="$fixture_root/operator-home" SUBSWITCH_CONFIG_HOME="$config_root" \
  SUBSWITCH_REAL_CLAUDE="$fake_claude" SUBSWITCH_FAKE_CLAUDE_LOG="$log" \
  "$repo_dir/bin/claude" --model opus status
[[ "$(tail -n 1 "$log")" == "$fixture_root/operator-home|--settings {\"effortLevel\":\"high\"} --model opus status" ]]

if ANTHROPIC_API_KEY=override SUBSWITCH_CONFIG_HOME="$config_root" SUBSWITCH_REAL_CLAUDE="$fake_claude" \
  "$repo_dir/bin/claude" status >/dev/null 2>"$fixture_root/override.err"; then
  echo 'pointer-driven identity override unexpectedly ran' >&2; exit 1
fi
grep -q 'identity override' "$fixture_root/override.err"

# Corrupt and symlink pointers fail closed. A removed pointer cannot re-bootstrap.
printf '%s\nextra' "$home_one" > "$config_root/claude-current"
chmod 600 "$config_root/claude-current"
if run_shim status >/dev/null 2>"$fixture_root/corrupt.err"; then exit 1; fi
grep -q 'exactly one' "$fixture_root/corrupt.err"
rm "$config_root/claude-current"
if run_shim status >/dev/null 2>"$fixture_root/missing.err"; then exit 1; fi
grep -q 'pointer is missing' "$fixture_root/missing.err"
ln -s "$home_one" "$config_root/claude-current"
if run_shim status >/dev/null 2>"$fixture_root/pointer-symlink.err"; then exit 1; fi
grep -q 'regular file' "$fixture_root/pointer-symlink.err"
rm "$config_root/claude-current"
ln -s "$home_one/.credentials.json" "$home_two/.credentials.json.link"
rm "$home_two/.credentials.json"
ln -s "$home_one/.credentials.json" "$home_two/.credentials.json"
printf '%s\n' "$home_two" > "$config_root/claude-current"
chmod 600 "$config_root/claude-current"
if run_shim status >/dev/null 2>"$fixture_root/symlink.err"; then exit 1; fi
grep -q 'credential' "$fixture_root/symlink.err"

if grep -R -q 'canary-one\|canary-two' "$config_root" "$log"; then
  echo 'credential token leaked' >&2
  exit 1
fi
# Relogin pins the selected home directly and never calls cswap/add/switch.
SUBSWITCH_CONFIG_HOME="$config_root" SUBSWITCH_REAL_CLAUDE="$fake_claude" \
  SUBSWITCH_FAKE_CLAUDE_LOG="$log" "$repo_dir/bin/claude-relogin.sh" 1
[[ "$(tail -n 1 "$log")" == "$home_one|auth login" ]]
printf 'PASS: Claude shim pointer selection and failure safety\n'
