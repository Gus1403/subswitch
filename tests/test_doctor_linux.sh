#!/usr/bin/env bash
# The doctor reads a nine-home fixture without touching a credential owner.

set -euo pipefail

repo_dir="$(cd -P "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
source "$repo_dir/tests/shell_delivery_guard.sh"
install_test_delivery_guard
fixture="$(mktemp -d)"
mkdir -p "$fixture/.config/subswitch"

/usr/bin/python3 - "$fixture" <<'PY'
import base64, json, os, sys, time
root = sys.argv[1]
claude, codex = [], []
state = {"claudeIdentities": {}, "codexIdentities": {}, "snapshots": {"claude": {"accounts": []}, "codex": {"accounts": []}}}
for slot in range(1, 6):
    path = os.path.join(root, ".claude" if slot == 1 else ".claude-%d" % slot)
    os.mkdir(path, 0o700)
    with open(os.path.join(path, ".credentials.json"), "w") as out:
        json.dump({"email": "claude%d@example.test" % slot,
                   "claudeAiOauth": {"accessToken": "claude-token-%d" % slot}}, out)
    os.chmod(os.path.join(path, ".credentials.json"), 0o600)
    state["claudeIdentities"][str(slot)] = {"email": "claude%d@example.test" % slot}
    state["snapshots"]["claude"]["accounts"].append({"account_id": str(slot), "observed_at": time.time(), "windows": [{"kind": "five_hour"}, {"kind": "weekly"}]})
for slot in range(1, 5):
    path = os.path.join(root, ".codex" if slot == 1 else ".codex-%d" % slot)
    os.mkdir(path, 0o700)
    email = "codex%d@example.test" % slot
    body = base64.urlsafe_b64encode(json.dumps({"email": email}).encode()).decode().rstrip("=")
    with open(os.path.join(path, "auth.json"), "w") as out:
        json.dump({"tokens": {"id_token": "x.%s.x" % body,
                              "access_token": "codex-token-%d" % slot,
                              "account_id": "account-%d" % slot}}, out)
    os.chmod(os.path.join(path, "auth.json"), 0o600)
    state["codexIdentities"][os.path.realpath(path)] = {"email": email}
    state["snapshots"]["codex"]["accounts"].append({"account_id": os.path.realpath(path), "observed_at": time.time(), "probe_succeeded_at": time.time(), "probe_allowed": True, "windows": [{"name": "weekly", "used_percent": 10.0, "kind": "weekly", "resets_at": time.time() + 3600}]})
with open(os.path.join(root, ".config/subswitch/state.json"), "w") as out:
    json.dump(state, out)
with open(os.path.join(root, ".config/subswitch/config.json"), "w") as out:
    json.dump({"probing": {"directMinIntervalSeconds": 900},
               "claude": {"homes": [os.path.join(root, ".claude" if slot == 1 else ".claude-%d" % slot) for slot in range(1, 6)]},
               "codex": {"homeGlob": os.path.join(root, ".codex*"), "staleMaxSeconds": 30}}, out)
PY

result="$(HOME="$fixture" SUBSWITCH_CONFIG_HOME="$fixture/.config/subswitch" "$repo_dir/bin/doctor.sh" --quick --json)"
/usr/bin/python3 -c '
import json, sys
report = json.load(sys.stdin)
assert report["ok"] is True, report
assert len(report["claude"]) == 5, report
assert len(report["codex"]) == 4, report
assert all(row["identity"] for row in report["claude"] + report["codex"]), report
' <<< "$result"

/usr/bin/python3 - "$fixture" <<'PY'
import json, os, sys, time
path = os.path.join(sys.argv[1], ".config/subswitch/state.json")
state = json.load(open(path))
state["snapshots"]["codex"]["accounts"][0]["observed_at"] = time.time() - 1080
state["snapshots"]["codex"]["accounts"][0]["probe_succeeded_at"] = time.time() - 1080
with open(path, "w") as out:
    json.dump(state, out)
PY
legacy_result="$(HOME="$fixture" SUBSWITCH_CONFIG_HOME="$fixture/.config/subswitch" "$repo_dir/bin/doctor.sh" --quick --json)"
/usr/bin/python3 -c '
import json, sys
report = json.load(sys.stdin)
assert report["codex"][0]["freshQuota"] is True, report
' <<< "$legacy_result"

/usr/bin/python3 - "$fixture" <<'PY'
import json, os, sys, time
path = os.path.join(sys.argv[1], ".config/subswitch/state.json")
state = json.load(open(path))
state["snapshots"]["codex"]["accounts"][0]["observed_at"] = time.time() - 1201
state["snapshots"]["codex"]["accounts"][0]["probe_succeeded_at"] = time.time() - 1201
with open(path, "w") as out:
    json.dump(state, out)
PY
if stale_result="$(HOME="$fixture" SUBSWITCH_CONFIG_HOME="$fixture/.config/subswitch" "$repo_dir/bin/doctor.sh" --quick --json)"; then
  printf 'expected doctor to reject quota older than configured predicate\n' >&2
  exit 1
fi
/usr/bin/python3 -c '
import json, sys
report = json.load(sys.stdin)
assert report["codex"][0]["freshQuota"] is False, report
' <<< "$stale_result"

/usr/bin/python3 - "$fixture" <<'PY'
import json, os, sys, time
path = os.path.join(sys.argv[1], ".config/subswitch/state.json")
state = json.load(open(path))
account = state["snapshots"]["codex"]["accounts"][0]
account["observed_at"] = time.time()
account["probe_succeeded_at"] = time.time()
account["probe_allowed"] = False
with open(path, "w") as out:
    json.dump(state, out)
PY
if blocked_result="$(HOME="$fixture" SUBSWITCH_CONFIG_HOME="$fixture/.config/subswitch" "$repo_dir/bin/doctor.sh" --quick --json)"; then
  printf 'expected doctor to reject allowed=false home\n' >&2
  exit 1
fi
/usr/bin/python3 -c '
import json, sys
report = json.load(sys.stdin)
assert report["codex"][0]["freshQuota"] is False, report
' <<< "$blocked_result"
printf 'PASS: doctor Linux roster suite\n'
