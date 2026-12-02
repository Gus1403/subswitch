#!/usr/bin/env bash
# Reject Mac-only runtime commands, paths, and provider dependencies.

set -euo pipefail
repo_dir="$(cd -P "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
source "$repo_dir/tests/shell_delivery_guard.sh"
install_test_delivery_guard

patterns=(
  '/Applic''ations'
  '/opt/home''brew'
  'launch''ctl'
  '/usr/bin/secur''ity'
  'osa''script'
  'Codex''Bar'
  'cm''ux'
  'stat[[:space:]]+-f'
)

failed=0
for pattern in "${patterns[@]}"; do
  if rg -n --hidden -g '!.git/**' -g '!**/__pycache__/**' \
      -g '!docs/**' -g '!tests/**' \
      -e "$pattern" "$repo_dir"; then
    printf 'FORBIDDEN Linux-port dependency matched: %s\n' "$pattern" >&2
    failed=1
  fi
done

if (( failed )); then
  exit 1
fi
printf 'PASS: no forbidden macOS dependency remains\n'
