#!/usr/bin/env bash
# Installer on a fresh machine: before any login it succeeds without the claude/codex shims (so the real CLIs can
# still log in); after one Claude login, a rerun lists only that home and installs only the claude shim.

set -euo pipefail
repo_dir="$(cd -P "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
source "$repo_dir/tests/shell_delivery_guard.sh"
install_test_delivery_guard
fixture="$(mktemp -d /tmp/subswitch-fresh.XXXXXX)"
fixture="$(cd -P "$fixture" && pwd)"
trap 'rm -rf "$fixture"' EXIT
fake_bin="$fixture/fake-bin"
mkdir -p "$fake_bin"
export SUBSWITCH_TEST_DELIVERY_LOG="$fixture/deliveries.log"
printf '%s\n' '#!/usr/bin/env bash' 'exit 0' > "$fake_bin/systemctl"
printf '%s\n' '#!/usr/bin/env bash' 'exit 0' > "$fake_bin/systemd-analyze"
chmod +x "$fake_bin/systemctl" "$fake_bin/systemd-analyze"

output="$(HOME="$fixture" USER=fixture PATH="$fake_bin:$PATH" "$repo_dir/install.sh" 2>&1)"
grep -q 'claude shim is not installed' <<<"$output"
grep -q 'codex shim is not installed' <<<"$output"
[[ ! -e "$fixture/.local/bin/claude" && ! -e "$fixture/.local/bin/codex" ]]
# Every installed unit's command exists (systemd-analyze verify refuses a unit whose ExecStart is missing).
[[ -L "$fixture/.local/bin/subswitchctl" && -L "$fixture/.local/bin/cswap" && -L "$fixture/.local/bin/claude-update" ]]
[[ -f "$fixture/.config/systemd/user/subswitchd.service" ]]
for unit in "$fixture/.config/systemd/user/"*.service; do
  command="$(sed -n 's/^ExecStart=\([^ ]*\).*/\1/p' "$unit" | sed "s|%h|$fixture|")"
  [[ -x "$command" ]] || { printf 'FAIL: %s runs a missing %s\n' "${unit##*/}" "$command" >&2; exit 1; }
done
[[ "$(/usr/bin/python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["claude"]["homes"])' "$fixture/.config/subswitch/config.json")" == "['~/.claude']" ]]

# One Claude account logged in: the next install (with a new config) lists it and installs only the claude shim.
rm "$fixture/.config/subswitch/config.json"
mkdir -m 700 "$fixture/.claude-2"
printf '{"accessToken":"claude-2"}\n' > "$fixture/.claude-2/.credentials.json"
chmod 600 "$fixture/.claude-2/.credentials.json"
output="$(HOME="$fixture" USER=fixture PATH="$fake_bin:$PATH" "$repo_dir/install.sh" 2>&1)"
[[ "$(/usr/bin/python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["claude"]["homes"])' "$fixture/.config/subswitch/config.json")" == "['~/.claude-2']" ]]
[[ "$(cat "$fixture/.config/subswitch/claude-current")" == "$fixture/.claude-2" ]]
[[ -L "$fixture/.local/bin/claude" && ! -e "$fixture/.local/bin/codex" ]]
grep -q 'codex shim is not installed' <<<"$output"

printf 'PASS: installer works before any login and adds each shim once its provider is logged in\n'
