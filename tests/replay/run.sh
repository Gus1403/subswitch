#!/usr/bin/env bash
set -euo pipefail
repo_dir="$(cd -P "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
source "$repo_dir/tests/shell_delivery_guard.sh"
install_test_delivery_guard
assert_fake_delivery_transports
cd "$repo_dir"
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest -v tests.replay.test_episodes
