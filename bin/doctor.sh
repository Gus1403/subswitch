#!/usr/bin/env bash
# Read-only Linux capability report. This script deliberately never refreshes,
# copies, prints, or otherwise changes credentials.

set -euo pipefail

repo_dir="$(cd -P "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
config_dir="${SUBSWITCH_CONFIG_HOME:-$HOME/.config/subswitch}"
json_output=0
quick=0

for arg in "$@"; do
  case "$arg" in
    --json) json_output=1 ;;
    --quick) quick=1 ;;
    *) printf 'Usage: %s [--json] [--quick]\n' "${BASH_SOURCE[0]}" >&2; exit 2 ;;
  esac
done

report="$(/usr/bin/python3 - "$HOME" "$config_dir" "$repo_dir" "$quick" <<'PY'
import base64
import glob
import json
import os
import stat
import sys
import time
from datetime import datetime, timezone

home_root, config_dir, repo_dir, quick = sys.argv[1:]
sys.path.insert(0, os.path.join(repo_dir, "daemon"))
from policy import claude_observation_freshness_seconds
uid = os.getuid()
state_path = os.path.join(config_dir, "state.json")
config_path = os.path.join(config_dir, "config.json")
claude_homes = [os.path.join(home_root, ".claude" if n == 1 else ".claude-%d" % n)
                for n in range(1, 6)]

def canonical(path):
    return os.path.realpath(os.path.expanduser(path))

def mode(path):
    try:
        return stat.S_IMODE(os.lstat(path).st_mode)
    except OSError:
        return None

def regular_owned(path, expected_mode):
    try:
        info = os.lstat(path)
        return (stat.S_ISREG(info.st_mode) and not stat.S_ISLNK(info.st_mode)
                and info.st_uid == uid and stat.S_IMODE(info.st_mode) == expected_mode)
    except OSError:
        return False

def directory_owned(path):
    try:
        info = os.lstat(path)
        return (stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode)
                and info.st_uid == uid and stat.S_IMODE(info.st_mode) == 0o700)
    except OSError:
        return False

def load_json(path):
    try:
        with open(path, encoding="utf-8") as source:
            return json.load(source)
    except (OSError, ValueError):
        return None

def credential_valid(provider, payload):
    if not isinstance(payload, dict):
        return False
    if provider == "claude":
        oauth = payload.get("claudeAiOauth")
        oauth = oauth if isinstance(oauth, dict) else payload
        token = oauth.get("accessToken") or oauth.get("access_token")
        return isinstance(token, str) and bool(token)
    return False

state = load_json(state_path) or {}
config = load_json(config_path) or {}
codex_config = config.get("codex") or {}
raw_codex_homes = codex_config.get("homes")
codex_uses_explicit_homes = isinstance(raw_codex_homes, list)
if not codex_uses_explicit_homes:
    pattern = codex_config.get("homeGlob", "~/.codex*")
    raw_codex_homes = ([path for path in sorted(glob.glob(os.path.expanduser(pattern)))
                        if os.path.isfile(os.path.join(path, "auth.json"))]
                       if isinstance(pattern, str) and pattern else [])
codex_homes = [canonical(path) for path in raw_codex_homes if isinstance(path, str)]
state_age = None
try:
    state_age = max(0, int(time.time() - os.stat(state_path).st_mtime))
except OSError:
    pass

def claude_identity(payload, slot):
    saved = (state.get("claudeIdentities") or {}).get(str(slot)) or {}
    candidates = [saved.get("email"), payload.get("email") if isinstance(payload, dict) else None]
    if isinstance(payload, dict):
        for key in ("account", "claudeAiOauth", "oauth"):
            value = payload.get(key)
            if isinstance(value, dict):
                candidates.append(value.get("email"))
    return next((item for item in candidates if isinstance(item, str) and item), None)

def codex_identity(home):
    saved = (state.get("codexIdentities") or {}).get(canonical(home)) or {}
    return saved.get("email") if isinstance(saved.get("email"), str) else None

# Mirrors CODEX_AUTH_FAILURE_TTL_SECONDS in daemon/subswitchd.py: a
# consumer-reported 401 excludes its home for this long after the report.
CODEX_AUTH_FAILURE_TTL_SECONDS = 6 * 3600.0

def utc(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

def claim_epoch(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    except ValueError:
        return None
    return parsed.timestamp() if parsed.tzinfo is not None else None

def codex_auth_failure(home):
    """A live `codex-rotate --reason auth` record, or None (state only)."""
    record = (state.get("codexAuthFailures") or {}).get(canonical(home))
    at = record.get("at") if isinstance(record, dict) else None
    if isinstance(at, bool) or not isinstance(at, (int, float)):
        return None
    until = float(at) + CODEX_AUTH_FAILURE_TTL_SECONDS
    if time.time() >= until:
        return None
    return {"at": utc(float(at)), "excludedUntil": utc(until)}

def codex_token_claim_past(home):
    """Observation only: the id_token claim lags renewals and is never acted on.

    Reads one claim date from the local id_token; no token is printed.
    """
    payload = load_json(os.path.join(canonical(home), "auth.json"))
    tokens = payload.get("tokens") if isinstance(payload, dict) else None
    parts = str((tokens or {}).get("id_token") or "").split(".") if isinstance(tokens, dict) else []
    if len(parts) != 3:
        return None
    try:
        claims = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
    except (ValueError, TypeError):
        return None
    auth = claims.get("https://api.openai.com/auth") if isinstance(claims, dict) else None
    value = auth.get("chatgpt_subscription_active_until") if isinstance(auth, dict) else None
    epoch = claim_epoch(value)
    if epoch is None or epoch >= time.time():
        return None
    return value if isinstance(value, str) else utc(epoch)

snapshots = state.get("snapshots") or {}
def quota_fresh(provider, account_id):
    snapshot = snapshots.get(provider) or {}
    for account in snapshot.get("accounts") or []:
        if str(account.get("account_id", account.get("id", account.get("number", "")))) != str(account_id):
            continue
        observed_at = account.get("observed_at")
        windows = account.get("windows")
        if isinstance(observed_at, (int, float)):
            kinds = {str(window.get("kind")) for window in windows or []
                     if isinstance(window, dict)}
            required = {"five_hour", "weekly"} if provider == "claude" else {"weekly"}
            stale_max = claude_observation_freshness_seconds(config)
            fresh = (
                time.time() - observed_at <= stale_max
                and not account.get("error")
                and required.issubset(kinds)
            )
            if provider == "codex":
                provider_state = (
                    (state.get("providers") or {}).get("codex") or {}
                )
                exhausted = provider_state.get("exhausted") or {}
                return bool(
                    fresh
                    and account.get("probe_allowed") is True
                    and isinstance(
                        account.get("probe_succeeded_at"), (int, float)
                    )
                    and time.time() - account["probe_succeeded_at"]
                    <= stale_max
                    and canonical(account_id) not in exhausted
                )
            return fresh
        age = account.get("usageAgeSeconds")
        status = account.get("usageStatus", "ok")
        return isinstance(age, (int, float)) and age <= 900 and status == "ok"
    return False

def inspect(provider, homes, credential):
    rows = []
    seen = set()
    for position, raw_home in enumerate(homes, 1):
        path = canonical(raw_home)
        credential_path = os.path.join(path, credential)
        payload = load_json(credential_path) if provider == "claude" else None
        identity = (claude_identity(payload, position) if provider == "claude"
                    else codex_identity(path))
        identifier = str(position) if provider == "claude" else path
        identity_ok = bool(identity) and identity.lower() not in seen
        if identity:
            seen.add(identity.lower())
        rows.append({
            "slot": position,
            "home": path,
            "homePermissions": directory_owned(path),
            "credentialPermissions": regular_owned(credential_path, 0o600),
            "credentialJson": (payload is not None if provider == "claude"
                               else regular_owned(credential_path, 0o600)),
            "credentialValid": (credential_valid(provider, payload) if provider == "claude"
                                else bool(identity) and regular_owned(credential_path, 0o600)),
            "identity": identity,
            "uniqueIdentity": identity_ok,
            "freshQuota": quota_fresh(provider, identifier),
            "authFailure": codex_auth_failure(path) if provider == "codex" else None,
            "authHealthy": provider != "codex" or codex_auth_failure(path) is None,
            "tokenClaimActiveUntilPast": (codex_token_claim_past(path)
                                         if provider == "codex" else None),
            "credentialSource": ("home-local-access-token-only" if provider == "claude"
                                 else "daemon-selector-and-persisted-identity"),
        })
    return rows

def service(name):
    if quick == "1":
        return {"name": name, "checked": False}
    try:
        import subprocess
        result = subprocess.run(["systemctl", "--user", "is-active", "--quiet", name],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                timeout=10)
        return {"name": name, "active": result.returncode == 0, "checked": True}
    except (OSError, subprocess.TimeoutExpired):
        return {"name": name, "active": False, "checked": True}

report = {
    "schemaVersion": 1,
    "stateAgeSeconds": state_age,
    "claude": inspect("claude", claude_homes, ".credentials.json"),
    "codex": inspect("codex", codex_homes, "auth.json"),
    "services": [service("subswitchd.service"), service("subswitch-heartbeat.timer")],
}
session_hygiene = state.get("sessionHygiene") or {}
report["sessionHygiene"] = {
    "raw_claude_processes": int(session_hygiene.get("raw_claude_processes", 0)),
    "unregistered_claude_panes": int(session_hygiene.get("unregistered_claude_panes", 0)),
    "raw_sessions": [str(item) for item in session_hygiene.get("raw_sessions", [])],
    "raw_panes": [str(item) for item in session_hygiene.get("raw_panes", [])],
}
configured_claude = [canonical(item) for item in ((config.get("claude") or {}).get("homes") or [])]
configured_codex = [canonical(item) for item in (raw_codex_homes or [])
                    if isinstance(item, str)]
report["configuredHomesValid"] = (configured_claude == list(map(canonical, claude_homes))
                                  and (configured_codex == codex_homes
                                       if codex_uses_explicit_homes
                                       else bool(codex_homes)))
report["legacyFallbacks"] = False
accounts = report["claude"] + report["codex"]
report["ok"] = (len(report["claude"]) == 5 and bool(report["codex"])
                and report["configuredHomesValid"] and not report["legacyFallbacks"]
                and all(row[check] for row in accounts for check in
                        ("homePermissions", "credentialPermissions", "credentialJson", "credentialValid", "uniqueIdentity", "freshQuota", "authHealthy"))
                and all(not item.get("checked") or item.get("active") for item in report["services"])
                and report["sessionHygiene"]["raw_claude_processes"] == 0)
print(json.dumps(report, sort_keys=True))
PY
)"

if (( json_output )); then
  printf '%s\n' "$report"
else
  /usr/bin/python3 -c '
import json, sys
report = json.load(sys.stdin)
for provider in ("claude", "codex"):
    rows = report[provider]
    good = sum(all(row[key] for key in ("homePermissions", "credentialPermissions", "credentialJson", "credentialValid", "uniqueIdentity", "freshQuota", "authHealthy")) for row in rows)
    print("%s: %d/%d accounts healthy" % (provider, good, len(rows)))
    for row in rows:
        label = "%s (%s)" % (row["home"], row.get("identity") or "unknown")
        failure = row.get("authFailure")
        if failure:
            print("%s unhealthy: %s: auth 401 at %s, excluded until %s"
                  % (provider, label, failure["at"], failure["excludedUntil"]))
        if row.get("tokenClaimActiveUntilPast"):
            print("INFO %s: %s: token claim active_until %s (stale claims are common; not acted on)"
                  % (provider, label, row["tokenClaimActiveUntilPast"]))
for service in report["services"]:
    state = "skipped" if not service.get("checked") else ("active" if service.get("active") else "inactive")
    print("%s: %s" % (service["name"], state))
hygiene = report["sessionHygiene"]
print("raw_claude_processes: %d" % hygiene["raw_claude_processes"])
print("unregistered_claude_panes: %d" % hygiene["unregistered_claude_panes"])
if hygiene["raw_claude_processes"]:
    sessions = hygiene.get("raw_sessions") or []
    if sessions:
        commands = ", ".join("forge %s" % item for item in sessions)
        print("Fix: %s  # attach each unmanaged session through forge" % commands)
    else:
        panes = ", ".join(hygiene.get("raw_panes") or ["unknown"])
        print("Fix: attach with forge pane=%s" % panes)
print("PASS: capability doctor" if report["ok"] else "FAIL: capability doctor")
' <<< "$report"
fi

[[ "$(/usr/bin/python3 -c 'import json, sys; print("1" if json.load(sys.stdin).get("ok") else "0")' <<< "$report")" == 1 ]]
