#!/usr/bin/env bash
# Codex keepalive must refresh every idle discovered fleet home without mutating
# selection state or credentials itself.

set -euo pipefail

repo_dir="$(cd -P "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
source "$repo_dir/tests/shell_delivery_guard.sh"
install_test_delivery_guard
fixture="$(mktemp -d /tmp/subswitch-keepalive.XXXXXX)"
trap 'rm -rf "$fixture"' EXIT
config_root="$fixture/.config/subswitch"
selected="$fixture/.codex"
idle_one="$fixture/.codex-2"
idle_two="$fixture/.codex-3"
not_a_home="$fixture/.codex-ignored"
mkdir -p "$config_root/logs" "$fixture/.local/bin" "$selected" "$idle_one" "$idle_two" "$not_a_home"
for home in "$selected" "$idle_one" "$idle_two" "$not_a_home"; do
  chmod 700 "$home"
done
printf '{"tokens":{"account_id":"active","access_token":"active-old"}}\n' > "$selected/auth.json"
printf '{"tokens":{"account_id":"idle-one","access_token":"one-old"}}\n' > "$idle_one/auth.json"
printf '{"tokens":{"account_id":"idle-two","access_token":"two-old"}}\n' > "$idle_two/auth.json"
chmod 600 "$selected/auth.json" "$idle_one/auth.json" "$idle_two/auth.json"
printf '{"codex":{"homeGlob":"%s/.codex*"}}\n' "$fixture" > "$config_root/config.json"
printf '%s\n' "$selected" > "$config_root/codex-current"
printf '{"providers":{"codex":{"exhausted":["keep-this-latch"]}}}\n' > "$config_root/state.json"

cat > "$fixture/.local/bin/codex" <<'SH'
#!/usr/bin/env bash
printf 'home=%s args=%s\n' "${CODEX_HOME-}" "$*" >> "$SUBSWITCH_FAKE_CODEX_LOG"
python3 - "$CODEX_HOME/auth.json" <<'PY'
import json
import sys
from pathlib import Path
path = Path(sys.argv[1])
data = json.loads(path.read_text())
data["refreshed"] = data.get("refreshed", 0) + 1
data["tokens"]["access_token"] += "-new"
path.write_text(json.dumps(data))
PY
SH
chmod +x "$fixture/.local/bin/codex"
cat > "$fixture/.local/bin/subswitchctl" <<'SH'
#!/usr/bin/env bash
printf 'subswitchctl %s\n' "$*" >> "${SUBSWITCH_FAKE_CTL_LOG:?}"
exit 1
SH
chmod +x "$fixture/.local/bin/subswitchctl"

run_keepalive() {
  PATH="$fixture/.local/bin:$PATH" HOME="$fixture" SUBSWITCH_CONFIG_HOME="$config_root" \
    SUBSWITCH_FAKE_CODEX_LOG="$fixture/codex.log" SUBSWITCH_FAKE_CTL_LOG="$fixture/ctl.log" \
    SUBSWITCH_KEEPALIVE_MAX_IDLE_DAYS=3 \
    "$repo_dir/bin/codex-keepalive.sh"
}

canonical_path() {
  python3 - "$1" <<'PY'
import os
import sys
print(os.path.realpath(sys.argv[1]))
PY
}

file_mtime() {
  python3 - "$1" <<'PY'
import os
import sys
print(int(os.stat(sys.argv[1]).st_mtime))
PY
}

make_idle() {
  python3 - "$@" <<'PY'
import os
import sys
import time
when = time.time() - 4 * 86400
for path in sys.argv[1:]:
    os.utime(path, (when, when))
PY
}

# An in-use home has just refreshed itself, so the reference implementation
# leaves its current auth mtime alone while refreshing every other idle home.
make_idle "$idle_one/auth.json" "$idle_two/auth.json"
selected_canonical="$(canonical_path "$selected")"
idle_one_canonical="$(canonical_path "$idle_one")"
idle_two_canonical="$(canonical_path "$idle_two")"
not_a_home_canonical="$(canonical_path "$not_a_home")"
selected_before_mtime="$(file_mtime "$selected/auth.json")"
idle_one_before_mtime="$(file_mtime "$idle_one/auth.json")"
idle_two_before_mtime="$(file_mtime "$idle_two/auth.json")"
pointer_before="$(cksum "$config_root/codex-current")"
state_before="$(cksum "$config_root/state.json")"
selected_auth_before="$(cksum "$selected/auth.json")"

run_keepalive

[[ ! -e "$fixture/ctl.log" ]]
[[ "$(grep -c '^home=' "$fixture/codex.log")" == 2 ]]
grep -Fx "home=$idle_one_canonical args=exec -s read-only -c model=\"gpt-5.6-terra\" -c model_reasoning_effort=\"low\" Reply with exactly: OK" "$fixture/codex.log"
grep -Fx "home=$idle_two_canonical args=exec -s read-only -c model=\"gpt-5.6-terra\" -c model_reasoning_effort=\"low\" Reply with exactly: OK" "$fixture/codex.log"
! grep -Fq "home=$selected_canonical " "$fixture/codex.log"
! grep -Fq "home=$not_a_home_canonical " "$fixture/codex.log"
[[ "$(file_mtime "$selected/auth.json")" == "$selected_before_mtime" ]]
[[ "$(file_mtime "$idle_one/auth.json")" -gt "$idle_one_before_mtime" ]]
[[ "$(file_mtime "$idle_two/auth.json")" -gt "$idle_two_before_mtime" ]]
[[ "$(cksum "$config_root/codex-current")" == "$pointer_before" ]]
[[ "$(cksum "$config_root/state.json")" == "$state_before" ]]
[[ "$(cksum "$selected/auth.json")" == "$selected_auth_before" ]]
[[ "$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("refreshed"))' "$idle_one/auth.json")" == 1 ]]
[[ "$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("refreshed"))' "$idle_two/auth.json")" == 1 ]]

# Explicit homes list: an entry without auth.json must never be launched (reference rule).
printf '{"codex":{"homes":["%s","%s","%s"]}}\n' "$selected" "$idle_one" "$not_a_home" > "$config_root/config.json"
rm -f "$fixture/codex.log"
make_idle "$idle_one/auth.json"
run_keepalive
[[ ! -e "$fixture/ctl.log" ]]
[[ "$(grep -c '^home=' "$fixture/codex.log")" == 1 ]]
grep -Fq "home=$idle_one_canonical " "$fixture/codex.log"
! grep -Fq "home=$not_a_home_canonical " "$fixture/codex.log"
! grep -Fq "home=$selected_canonical " "$fixture/codex.log"

printf 'PASS: Codex keepalive fleet suite\n'
