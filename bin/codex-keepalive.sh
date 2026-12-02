#!/usr/bin/env bash
# Keep idle Codex logins alive.
#
# An account nobody uses for roughly a week has its login quietly expire, and
# nothing automated can revive it — the refresh token is gone, so it needs an
# interactive browser sign-in. Measured three times: `.codex-3` twice (~10 days,
# then ~4 days) and Claude slot 6 (~7 days). The last one cost two days of a paid
# Pro account at the exact moment the other two were exhausted.
#
# Polling usage is NOT enough — the daemon reads every home's usage each tick and
# `.codex-3` died anyway. Only starting a session performs the OAuth refresh, so
# this runs the smallest possible one. auth.json's mtime is the liveness signal:
# it is rewritten when the token refreshes, without bookkeeping of our own.
#
set -uo pipefail
export SUBSWITCH_CODEX_HOME_PIN=1

config_dir="${SUBSWITCH_CONFIG_HOME:-$HOME/.config/subswitch}"
shim="$HOME/.local/bin/codex"
log_file="$config_dir/logs/keepalive.log"
# Well inside the ~7-day death window, and far enough out that an actively used
# account never triggers this.
MAX_IDLE_DAYS="${SUBSWITCH_KEEPALIVE_MAX_IDLE_DAYS:-3}"

note() {
    printf '%s codex-keepalive: %s\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" "$1" \
        >> "$log_file" 2>/dev/null || :
}

[[ -x "$shim" ]] || { note "no shim at $shim"; exit 1; }

# Match resolve_codex_homes(): an explicit homes list remains an upgrade
# compatibility path; otherwise discover every auth-bearing ~/.codex* home.
homes="$(/usr/bin/python3 - "$config_dir/config.json" <<'PY' 2>/dev/null || :
import glob
import json
import os
import sys

try:
    config = json.load(open(sys.argv[1]))
except Exception:
    raise SystemExit
codex = config.get("codex") if isinstance(config, dict) else None
if not isinstance(codex, dict):
    raise SystemExit
raw_homes = codex.get("homes")
discovered = not isinstance(raw_homes, list)
if discovered:
    pattern = codex.get("homeGlob", "~/.codex*")
    if not isinstance(pattern, str) or not pattern:
        raise SystemExit
    raw_homes = sorted(glob.glob(os.path.expanduser(pattern)))
seen = set()
for item in raw_homes:
    if not isinstance(item, str):
        continue
    home = os.path.realpath(os.path.expanduser(item))
    # Explicit and discovered homes alike must hold a credential file (reference rule).
    if not os.path.isfile(os.path.join(home, "auth.json")):
        continue
    if home not in seen:
        seen.add(home)
        print(home)
PY
)"

now_epoch=$(date +%s)
cutoff=$(( MAX_IDLE_DAYS * 86400 ))

requested_home="${1:-}"
if [[ -n "$requested_home" ]]; then
    homes="$requested_home"
fi

auth_receipt() {
    /usr/bin/python3 - "$1" <<'PY' 2>/dev/null
import hashlib
import json
import sys
try:
    with open(sys.argv[1], encoding="utf-8") as stream:
        tokens = json.load(stream).get("tokens") or {}
    account = tokens.get("account_id")
    access = tokens.get("access_token")
    if isinstance(account, str) and account and isinstance(access, str) and access:
        digest = lambda value: hashlib.sha256(value.encode()).hexdigest()
        print(digest(account), digest(access))
except (OSError, ValueError, AttributeError):
    pass
PY
}

failed=0
unchanged=0
while IFS= read -r home || [[ -n "$home" ]]; do
    [[ -n "$home" ]] || continue
    mtime=$(/usr/bin/python3 - "$home/auth.json" <<'PY' 2>/dev/null || echo 0
import os
import sys
print(int(os.stat(sys.argv[1]).st_mtime))
PY
)
    idle=$(( now_epoch - mtime ))
    # A daemon-observed 401 is an explicit repair request even if a recent
    # file write left the ordinary idle timer below its cutoff.
    (( idle < cutoff )) && [[ -z "$requested_home" ]] && continue

    # A live session has refreshed its own auth.json, so the idle check above
    # already skips it. CODEX_HOME is an environment variable and cannot be
    # safely found by searching process argv.
    note "refreshing $home (idle $(( idle / 86400 ))d)"
    before=$(auth_receipt "$home/auth.json")
    SUBSWITCH_PROBE=1 CODEX_HOME="$home" "$shim" exec -s read-only \
        -c 'model="gpt-5.6-terra"' -c 'model_reasoning_effort="low"' \
        'Reply with exactly: OK' < /dev/null > /dev/null 2>&1
    status=$?
    after=$(auth_receipt "$home/auth.json")
    if [[ -n "$before" && -n "$after" && "$before" != "$after" && \
          "${before%% *}" == "${after%% *}" ]]; then
        note "refreshed $home"
    elif [[ "$status" -eq 0 && -n "$before" && "$before" == "$after" ]]; then
        note "unchanged $home (exec succeeded; auth.json was not refreshed)"
        unchanged=1
    else
        note "refresh FAILED for $home (exit $status; auth.json unchanged) — dead-auth scan will report it"
        failed=1
    fi
done <<< "$homes"

(( failed )) && exit 1
(( unchanged )) && exit 2
exit 0
