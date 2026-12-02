#!/usr/bin/env bash
# Offline contract: the forge health re-login alert names the dead account's
# own login command, never a hardcoded home (2026-09-29: the hint pointed at
# the retired ~/.claude-6 for every dead account).

set -euo pipefail

repo_dir="$(cd -P "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
source "$repo_dir/tests/shell_delivery_guard.sh"
install_test_delivery_guard

fixture="$(mktemp -d)"
trap 'rm -rf -- "$fixture"' EXIT
export HOME="$fixture/home" TMUX_TMPDIR="$fixture/tmux"
export SUBSWITCH_TEST_DELIVERY_LOG="$fixture/delivery.log"
mkdir -p "$HOME/.config/subswitch/logs" "$HOME/.config/subswitch/claude-store" \
  "$HOME/.claude-4" "$HOME/.claude-3" "$TMUX_TMPDIR" "$fixture/py"
: > "$SUBSWITCH_TEST_DELIVERY_LOG"
printf '{"claudeLaneAccounts":{"d1":{"email":"dead@example.test"}}}' > "$HOME/.config/subswitch/state.json"
printf '{"claudeAiOauth":{"accessToken":"t"}}' > "$HOME/.config/subswitch/claude-store/d1.json"
printf '{"claudeAiOauth":{"accessToken":"t"}}' > "$HOME/.claude-4/.credentials.json"
# Every usage probe answers 401 without touching the network.
cat > "$fixture/py/sitecustomize.py" <<'PY'
import io, urllib.error, urllib.request
def _dead(request, timeout=None):
    raise urllib.error.HTTPError(request.full_url, 401, "Unauthorized", {}, io.BytesIO())
urllib.request.urlopen = _dead
PY

PYTHONPATH="$fixture/py" bash "$repo_dir/integration/forge/subswitch-health.sh"

failures=0
check() {
  if grep -Eq -- "$2" "$SUBSWITCH_TEST_DELIVERY_LOG"; then printf '  ok   %s\n' "$1"
  else printf '  FAIL %s\n' "$1"; failures=$((failures + 1)); fi
}
refute() {
  if grep -Eq -- "$2" "$SUBSWITCH_TEST_DELIVERY_LOG"; then printf '  FAIL %s\n' "$1"; failures=$((failures + 1))
  else printf '  ok   %s\n' "$1"; fi
}
check "store account gets its own relogin command" 'claude-relogin\.sh\\? dead@example\.test'
check "home credential gets its own relogin command" 'claude-relogin\.sh\\? '"$HOME"'/\.claude-4'
refute "no hardcoded config home in the hint" 'CLAUDE_CONFIG_DIR='
[[ "$failures" -eq 0 ]] || { cat "$SUBSWITCH_TEST_DELIVERY_LOG"; exit 1; }
printf 'PASS: health relogin hint\n'
