#!/usr/bin/env bash
# Remove files installed by this checkout. Account homes, pointers, state, and
# credentials are intentionally retained.

set -euo pipefail

repo_dir="$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
local_bin="$HOME/.local/bin"
unit_dir="$HOME/.config/systemd/user"
registry_source="$repo_dir/integration/forge/forge-registry-update"
registry_link="$local_bin/forge-registry-update"
keepalive_source="$repo_dir/bin/claude-keepalive"
keepalive_link="$local_bin/claude-keepalive"
health_link="$local_bin/subswitch-health"

registry_updater_is_managed() {
  if [[ -L "$registry_link" && "$(readlink "$registry_link")" == "$registry_source" ]]; then
    return 0
  fi
  [[ -f "$registry_link" && ! -L "$registry_link" ]] && cmp -s "$registry_source" "$registry_link"
}

restore_legacy_registry_updater() {
  local legacy_backup='' candidate
  for candidate in "$registry_link".legacy-*; do
    [[ -f "$candidate" && ! -L "$candidate" ]] || continue
    if [[ -z "$legacy_backup" || "$candidate" > "$legacy_backup" ]]; then
      legacy_backup="$candidate"
    fi
  done
  if [[ -n "$legacy_backup" ]]; then
    mv "$legacy_backup" "$registry_link"
    printf 'INFO: restored legacy forge registry updater: %s\n' "$registry_link"
  fi
}

systemctl --user disable --now subswitch-health.timer subswitch-heartbeat.timer subswitchd.service claude-update.timer 2>/dev/null || :

for unit in subswitchd.service subswitch-heartbeat.service subswitch-heartbeat.timer \
  claude-update.service claude-update.timer; do
  target="$unit_dir/$unit"
  if [[ -f "$target" ]] && cmp -s "$repo_dir/systemd/$unit" "$target"; then
    rm "$target"
    printf 'INFO: removed user unit: %s\n' "$target"
  elif [[ -e "$target" ]]; then
    printf 'INFO: leaving user unit not owned by this checkout: %s\n' "$target"
  fi
done
for unit in subswitch-health.service subswitch-health.timer; do
  target="$unit_dir/$unit"
  if [[ -f "$target" ]] && cmp -s "$repo_dir/integration/forge/systemd-user/$unit" "$target"; then
    rm "$target"
    printf 'INFO: removed user unit: %s\n' "$target"
  elif [[ -e "$target" ]]; then
    printf 'INFO: leaving user unit not owned by this checkout: %s\n' "$target"
  fi
done
systemctl --user daemon-reload 2>/dev/null || :

for shim in claude codex cswap subswitchctl claude-update; do
  target="$local_bin/$shim"
  if [[ -L "$target" && "$(readlink "$target")" == "$repo_dir/bin/$shim" ]]; then
    rm "$target"
    printf 'INFO: removed shim: %s\n' "$target"
  elif [[ -e "$target" || -L "$target" ]]; then
    printf 'INFO: leaving shim not owned by this checkout: %s\n' "$target"
  fi
done

if registry_updater_is_managed; then
  rm "$registry_link"
  printf 'INFO: removed forge registry updater: %s\n' "$registry_link"
  restore_legacy_registry_updater
elif [[ -e "$registry_link" || -L "$registry_link" ]]; then
  printf 'INFO: leaving forge registry updater not owned by this checkout: %s\n' \
    "$registry_link"
fi

if [[ -L "$keepalive_link" && "$(readlink "$keepalive_link")" == "$keepalive_source" ]]; then
  rm "$keepalive_link"
  printf 'INFO: removed Claude keepalive: %s\n' "$keepalive_link"
  keepalive_backup=''
  for candidate in "$keepalive_link".legacy-*; do
    [[ -f "$candidate" && ! -L "$candidate" ]] || continue
    if [[ -z "$keepalive_backup" || "$candidate" > "$keepalive_backup" ]]; then
      keepalive_backup="$candidate"
    fi
  done
  if [[ -n "$keepalive_backup" ]]; then
    mv "$keepalive_backup" "$keepalive_link"
    printf 'INFO: restored legacy Claude keepalive: %s\n' "$keepalive_link"
  fi
elif [[ -e "$keepalive_link" || -L "$keepalive_link" ]]; then
  printf 'INFO: leaving Claude keepalive not owned by this checkout: %s\n' \
    "$keepalive_link"
fi

if [[ -L "$health_link" && "$(readlink "$health_link")" == "$repo_dir/integration/forge/subswitch-health.sh" ]]; then
  rm "$health_link"
  printf 'INFO: removed Subswitch health: %s\n' "$health_link"
fi

for helper in forge-resolve forge-resume; do
resolver_link="$local_bin/$helper"
if [[ -L "$resolver_link" && "$(readlink "$resolver_link")" == "$repo_dir/integration/forge/$helper" ]]; then
  rm "$resolver_link"
  resolver_backup=''
  for candidate in "$resolver_link".legacy-*; do
    [[ -f "$candidate" && ! -L "$candidate" ]] || continue
    if [[ -z "$resolver_backup" || "$candidate" > "$resolver_backup" ]]; then
      resolver_backup="$candidate"
    fi
  done
  if [[ -n "$resolver_backup" ]]; then
    mv "$resolver_backup" "$resolver_link"
    printf 'INFO: restored legacy Forge resolver: %s\n' "$resolver_link"
  fi
fi
done

printf 'INFO: account homes, credentials, pointers, state, and logs were retained.\n'
