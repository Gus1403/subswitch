#!/usr/bin/env bash
# Perform an explicit, isolated Claude login in one configured account home.
# There is deliberately no snapshot/add/copy workflow: the CLI owns exactly
# one credential file, in the home selected below.
set -euo pipefail

script_dir="$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
target="${1:-}"
if [[ -z "$target" || $# -ne 1 ]]; then
  printf '%s\n' 'usage: claude-relogin.sh <number|email|absolute-home>' >&2
  exit 2
fi

selected_home="$(/usr/bin/env python3 - "$script_dir/claude_pointer.py" "$target" <<'PY'
import importlib.util
import sys

spec = importlib.util.spec_from_file_location("claude_pointer", sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
try:
    print(module.resolve_target(sys.argv[2]))
except module.PointerError as exc:
    print("claude-relogin: %s" % exc, file=sys.stderr)
    raise SystemExit(1)
PY
)" || exit $?

real_claude="${SUBSWITCH_REAL_CLAUDE:-/usr/bin/claude}"
if [[ ! -x "$real_claude" ]]; then
  printf '%s\n' 'claude-relogin: real Claude executable not found; set SUBSWITCH_REAL_CLAUDE' >&2
  exit 1
fi
exec env DISABLE_AUTOUPDATER=1 CLAUDE_CONFIG_DIR="$selected_home" "$real_claude" auth login
