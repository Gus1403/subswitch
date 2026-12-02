#!/usr/bin/env bash
# Installer fixture: pointers/services are created while credentials stay byte-identical.

set -euo pipefail
repo_dir="$(cd -P "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
source "$repo_dir/tests/shell_delivery_guard.sh"
install_test_delivery_guard
fixture="$(mktemp -d /tmp/subswitch-install.XXXXXX)"
fixture="$(cd -P "$fixture" && pwd)"
trap 'rm -rf "$fixture"' EXIT
fake_bin="$fixture/fake-bin"
mkdir -p "$fake_bin"
delivery_log="$fixture/deliveries.log"
export SUBSWITCH_TEST_DELIVERY_LOG="$delivery_log"

for slot in 1 2 3 4 5; do
  home="$fixture/$([[ "$slot" == 1 ]] && printf .claude || printf '.claude-%s' "$slot")"
  mkdir -m 700 "$home"
  printf '{"accessToken":"claude-%s"}\n' "$slot" > "$home/.credentials.json"
  chmod 600 "$home/.credentials.json"
done
for slot in 1 2 3 4; do
  home="$fixture/$([[ "$slot" == 1 ]] && printf .codex || printf '.codex-%s' "$slot")"
  mkdir -m 700 "$home"
  printf '{"tokens":{"access_token":"codex-%s","account_id":"account-%s"}}\n' "$slot" "$slot" > "$home/auth.json"
  chmod 600 "$home/auth.json"
done

before="$(find "$fixture" -name .credentials.json -o -name auth.json | sort | xargs sha256sum)"
printf '%s\n' '#!/usr/bin/env bash' 'printf "%s\\n" "$*" >> "$HOME/systemctl-calls"' 'exit 0' > "$fake_bin/systemctl"
printf '%s\n' '#!/usr/bin/env bash' 'exit 0' > "$fake_bin/systemd-analyze"
chmod +x "$fake_bin/systemctl" "$fake_bin/systemd-analyze"

mkdir -p "$fixture/.local/bin"
printf '%s\n' 'legacy forge registry updater' > "$fixture/.local/bin/forge-registry-update"
printf '%s\n' 'legacy claude keepalive' > "$fixture/.local/bin/claude-keepalive"
printf '%s\n' 'legacy forge resolver' > "$fixture/.local/bin/forge-resolve"
printf '%s\n' 'legacy forge resume' > "$fixture/.local/bin/forge-resume"
HOME="$fixture" USER=fixture PATH="$fake_bin:$PATH" "$repo_dir/install.sh" >/dev/null
legacy_backups=("$fixture/.local/bin/forge-registry-update.legacy-"*)
[[ "${#legacy_backups[@]}" == 1 ]]
[[ "$(cat "${legacy_backups[0]}")" == 'legacy forge registry updater' ]]
[[ -L "$fixture/.local/bin/forge-registry-update" ]]
HOME="$fixture" USER=fixture PATH="$fake_bin:$PATH" "$repo_dir/install.sh" >/dev/null
legacy_backups_after_second_install=("$fixture/.local/bin/forge-registry-update.legacy-"*)
[[ "${#legacy_backups_after_second_install[@]}" == 1 ]]
keepalive_backups=("$fixture/.local/bin/claude-keepalive.legacy-"*)
[[ "${#keepalive_backups[@]}" == 1 ]]
[[ "$(cat "${keepalive_backups[0]}")" == 'legacy claude keepalive' ]]
[[ -L "$fixture/.local/bin/claude-keepalive" ]]
[[ "$(readlink "$fixture/.local/bin/claude-keepalive")" == "$repo_dir/bin/claude-keepalive" ]]
resolver_backups=("$fixture/.local/bin/forge-resolve.legacy-"*)
[[ "${#resolver_backups[@]}" == 1 ]]
[[ "$(cat "${resolver_backups[0]}")" == 'legacy forge resolver' ]]
[[ -L "$fixture/.local/bin/forge-resolve" ]]
[[ "$(readlink "$fixture/.local/bin/forge-resolve")" == "$repo_dir/integration/forge/forge-resolve" ]]
resume_backups=("$fixture/.local/bin/forge-resume.legacy-"*)
[[ "${#resume_backups[@]}" == 1 ]]
[[ -L "$fixture/.local/bin/forge-resume" ]]
[[ "$(cat "${resume_backups[0]}")" == 'legacy forge resume' ]]
[[ "$(readlink "$fixture/.local/bin/forge-resume")" == "$repo_dir/integration/forge/forge-resume" ]]


[[ "$(cat "$fixture/.config/subswitch/claude-current")" == "$fixture/.claude" ]]
[[ "$(cat "$fixture/.config/subswitch/codex-current")" == "$fixture/.codex" ]]
file_mode() {
  stat -c %a "$1" 2>/dev/null || stat -f %Lp "$1"
}
[[ "$(file_mode "$fixture/.config/subswitch/claude-current")" == 600 ]]
[[ "$(file_mode "$fixture/.config/subswitch/codex-current")" == 600 ]]
[[ -L "$fixture/.local/bin/claude" && -L "$fixture/.local/bin/codex" && -L "$fixture/.local/bin/cswap" && -L "$fixture/.local/bin/subswitchctl" ]]
[[ -L "$fixture/.local/bin/forge-registry-update" ]]
[[ -f "$fixture/.config/systemd/user/subswitchd.service" ]]
[[ -f "$fixture/.config/systemd/user/claude-keepalive.service" ]]
[[ -f "$fixture/.config/systemd/user/claude-keepalive.timer" ]]
[[ -f "$fixture/.config/systemd/user/subswitch-health.service" ]]
[[ -f "$fixture/.config/systemd/user/subswitch-health.timer" ]]
[[ -f "$fixture/.config/systemd/user/claude-update.service" ]]
[[ -f "$fixture/.config/systemd/user/claude-update.timer" ]]
[[ -L "$fixture/.local/bin/claude-update" ]]
if grep -Eq 'enable .*claude-update\.timer' "$fixture/systemctl-calls"; then
  printf 'FAIL: installer enabled Claude update timer without operator action\n' >&2
  exit 1
fi
[[ -L "$fixture/.local/bin/subswitch-health" ]]
[[ "$(readlink "$fixture/.local/bin/subswitch-health")" == "$repo_dir/integration/forge/subswitch-health.sh" ]]
grep -qx 'Environment=SUBSWITCH_PREVENTIVE_REFRESH=1' "$fixture/.config/systemd/user/claude-keepalive.service"
"$fixture/.local/bin/cswap" --help >/dev/null
printf '%s\n' '#!/usr/bin/env bash' 'exit 0' > "$fixture/fake-claude"
chmod +x "$fixture/fake-claude"
HOME="$fixture" SUBSWITCH_CONFIG_HOME="$fixture/.config/subswitch" \
  SUBSWITCH_REAL_CLAUDE="$fixture/fake-claude" "$fixture/.local/bin/claude" --version
after="$(find "$fixture" -name .credentials.json -o -name auth.json | sort | xargs sha256sum)"
[[ "$before" == "$after" ]]

# The run-all transport assertion resolves both bare and absolute commands,
# including the checkout-specific updater alert name and a custom sender.
assert_fake_delivery_transports
if SUBSWITCH_ALERT_COMMAND="/usr/bin/forge-alert" assert_fake_delivery_transports 2>/dev/null; then
  printf 'FAIL: absolute forge-alert escaped delivery isolation\n' >&2
  exit 1
fi
if SUBSWITCH_ALERT_COMMAND="$fixture/custom-alert" assert_fake_delivery_transports 2>/dev/null; then
  printf 'FAIL: custom alert command escaped delivery isolation\n' >&2
  exit 1
fi

osascript -e 'display notification test'
wacli send text --to fixture --message 'hello world'
forge-alert 'fixture alert'
mapfile -t deliveries < "$delivery_log"
[[ "${#deliveries[@]}" == 3 ]]
[[ "${deliveries[0]}" == 'osascript -e display\ notification\ test' ]]
[[ "${deliveries[1]}" == 'wacli send text --to fixture --message hello\ world' ]]
[[ "${deliveries[2]}" == 'forge-alert fixture\ alert' ]]

HOME="$fixture" PATH="$fake_bin:$PATH" "$repo_dir/uninstall.sh" >/dev/null
[[ ! -e "$fixture/.config/systemd/user/subswitch-health.timer" ]]
[[ ! -e "$fixture/.local/bin/subswitch-health" ]]
[[ -f "$fixture/.local/bin/forge-registry-update" && ! -L "$fixture/.local/bin/forge-registry-update" ]]
[[ "$(cat "$fixture/.local/bin/forge-registry-update")" == 'legacy forge registry updater' ]]
[[ -f "$fixture/.local/bin/claude-keepalive" && ! -L "$fixture/.local/bin/claude-keepalive" ]]
[[ "$(cat "$fixture/.local/bin/claude-keepalive")" == 'legacy claude keepalive' ]]

[[ -f "$fixture/.local/bin/forge-resolve" && ! -L "$fixture/.local/bin/forge-resolve" ]]
[[ "$(cat "$fixture/.local/bin/forge-resolve")" == 'legacy forge resolver' ]]
[[ -f "$fixture/.local/bin/forge-resume" && ! -L "$fixture/.local/bin/forge-resume" ]]
[[ "$(cat "$fixture/.local/bin/forge-resume")" == 'legacy forge resume' ]]

printf 'PASS: Linux installer bootstraps pointers without credential mutation\n'
