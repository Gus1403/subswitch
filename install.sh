#!/usr/bin/env bash
# Install subswitch's user-service packaging. Account homes and credentials are
# deliberately outside this script's scope.

set -euo pipefail

repo_dir="$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
local_bin="$HOME/.local/bin"
unit_dir="$HOME/.config/systemd/user"
registry_source="$repo_dir/integration/forge/forge-registry-update"
registry_link="$local_bin/forge-registry-update"
keepalive_source="$repo_dir/bin/claude-keepalive"
keepalive_link="$local_bin/claude-keepalive"
health_source="$repo_dir/integration/forge/subswitch-health.sh"
health_link="$local_bin/subswitch-health"

registry_updater_is_managed() {
  if [[ -L "$registry_link" && "$(readlink "$registry_link")" == "$registry_source" ]]; then
    return 0
  fi
  [[ -f "$registry_link" && ! -L "$registry_link" ]] && cmp -s "$registry_source" "$registry_link"
}

install_link() {
  local source="$repo_dir/bin/$1" target="$local_bin/$1"
  [[ -x "$source" ]] || { printf 'ERROR: missing executable shim: %s\n' "$source" >&2; return 1; }
  if [[ -L "$target" && "$(readlink "$target")" == "$source" ]]; then
    printf 'INFO: shim already installed: %s\n' "$target"
  elif [[ -e "$target" || -L "$target" ]]; then
    printf 'WARN: not replacing existing %s\n' "$target" >&2
  else
    ln -s "$source" "$target"
    printf 'INFO: installed shim: %s\n' "$target"
  fi
}

mkdir -p "$HOME/.config/subswitch/logs" "$HOME/.config/forge" "$local_bin" "$unit_dir"
chmod 700 "$HOME/.config/subswitch" "$HOME/.config/subswitch/logs" 2>/dev/null || :

config_file="$HOME/.config/subswitch/config.json"
if [[ ! -e "$config_file" ]]; then
  # List only the Claude homes that exist here (logged in at least once); the
  # example names five, and a home that does not exist is refused later.
  /usr/bin/python3 - "$repo_dir/config.example.json" "$config_file" <<'PYCONFIG'
import glob, json, os, sys
example, target = sys.argv[1:]
with open(example, encoding="utf-8") as source:
    config = json.load(source)
homes = sorted(path for path in glob.glob(os.path.expanduser("~/.claude*"))
               if os.path.isfile(os.path.join(path, ".credentials.json")))
config.setdefault("claude", {})["homes"] = [
    "~" + home[len(os.path.expanduser("~")):] for home in homes] or ["~/.claude"]
fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
with os.fdopen(fd, "w", encoding="utf-8") as handle:
    json.dump(config, handle, indent=2)
    handle.write("\n")
PYCONFIG
  printf 'INFO: installed initial config: %s\n' "$config_file"
fi

# The service target may be pinned by an operator add-on. The source checkout
# remains the package being installed; no account or credential is copied.
service_repo_dir="$(/usr/bin/python3 "$repo_dir/daemon/addons.py" paths install_repo)"
service_home="$(/usr/bin/python3 "$repo_dir/daemon/addons.py" paths home)"
service_repo_dir="${service_repo_dir:-$repo_dir}"
service_home="${service_home:-$HOME}"

# Bootstrap each selector once. These operations validate and write pointer
# files only; credential files are opened read-only and never serialized.
# A provider without a logged-in home gets no shim yet: the shim would refuse to
# start the CLI, so the person could not even log in. Rerun after logging in.
shims=(cswap subswitchctl)
if SUBSWITCH_CONFIG_HOME="$HOME/.config/subswitch" \
  /usr/bin/python3 "$repo_dir/bin/claude_pointer.py" select >/dev/null; then
  shims+=(claude claude-update)
else
  printf 'INFO: no logged-in Claude Code home yet, so the claude shim is not installed. If you use Claude Code:\n' >&2
  printf '      log in once (run: claude), check claude.homes in %s, then run ./install.sh again.\n' "$config_file" >&2
fi
if /usr/bin/python3 - "$config_file" "$HOME/.config/subswitch/codex-current" <<'PY'
import glob, json, os, stat, sys, tempfile
config_file, pointer = sys.argv[1:]
if os.path.lexists(pointer):
    raise SystemExit(0)
with open(config_file, encoding="utf-8") as source:
    codex = json.load(source).get("codex") or {}
raw = codex.get("homes")
if not isinstance(raw, list):
    pattern = codex.get("homeGlob", "~/.codex*")
    if not isinstance(pattern, str) or not pattern:
        raise SystemExit("codex.homeGlob must be a non-empty string")
    raw = [path for path in sorted(glob.glob(os.path.expanduser(pattern)))
           if os.path.isfile(os.path.join(path, "auth.json"))]
if not raw:
    raise SystemExit("no Codex homes with auth.json were discovered")
home = os.path.realpath(os.path.expanduser(raw[0]))
info = os.stat(home, follow_symlinks=False)
credential = os.path.join(home, "auth.json")
auth = os.stat(credential, follow_symlinks=False)
if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != 0o700):
    raise SystemExit("first Codex home must be an owned 0700 directory")
if (not stat.S_ISREG(auth.st_mode) or auth.st_uid != os.getuid()
        or stat.S_IMODE(auth.st_mode) != 0o600):
    raise SystemExit("first Codex auth.json must be an owned 0600 regular file")
directory = os.path.dirname(pointer)
fd, temporary = tempfile.mkstemp(prefix=".codex-current.", dir=directory)
try:
    os.fchmod(fd, 0o600)
    os.write(fd, (home + "\n").encode())
    os.fsync(fd)
    os.close(fd); fd = -1
    os.replace(temporary, pointer)
    directory_fd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try: os.fsync(directory_fd)
    finally: os.close(directory_fd)
finally:
    if fd >= 0: os.close(fd)
    try: os.unlink(temporary)
    except FileNotFoundError: pass
PY
then
  shims+=(codex)
else
  printf 'INFO: no logged-in Codex home yet, so the codex shim is not installed. If you use Codex:\n' >&2
  printf '      log in once (run: codex login), then run ./install.sh again.\n' >&2
fi

for shim in "${shims[@]}"; do
  install_link "$shim"
done

if registry_updater_is_managed; then
  printf 'INFO: forge registry updater is already installed: %s\n' "$registry_link"
elif [[ -f "$registry_link" && ! -L "$registry_link" ]]; then
  legacy_epoch="$(date +%s)"
  legacy_backup="${registry_link}.legacy-${legacy_epoch}"
  while [[ -e "$legacy_backup" || -L "$legacy_backup" ]]; do
    legacy_epoch=$((legacy_epoch + 1))
    legacy_backup="${registry_link}.legacy-${legacy_epoch}"
  done
  mv "$registry_link" "$legacy_backup"
  ln -s "$registry_source" "$registry_link"
  printf 'INFO: adopted legacy forge registry updater: %s -> %s\n' "$legacy_backup" "$registry_link"
elif [[ -e "$registry_link" || -L "$registry_link" ]]; then
  printf 'WARN: not replacing existing %s\n' "$registry_link" >&2
else
  ln -s "$registry_source" "$registry_link"
  printf 'INFO: installed forge registry updater: %s\n' "$registry_link"
fi

# The forge user timer already executes this exact ~/.local/bin path every
# six hours. Adopt its formerly-untracked script recoverably so future
# installs update the wall observer with the checkout instead of leaving
# the old blind spot.
if [[ -L "$keepalive_link" && "$(readlink "$keepalive_link")" == "$keepalive_source" ]]; then
  printf 'INFO: Claude keepalive is already installed: %s\n' "$keepalive_link"
elif [[ -f "$keepalive_link" && ! -L "$keepalive_link" ]]; then
  keepalive_epoch="$(date +%s)"
  keepalive_backup="${keepalive_link}.legacy-${keepalive_epoch}"
  while [[ -e "$keepalive_backup" || -L "$keepalive_backup" ]]; do
    keepalive_epoch=$((keepalive_epoch + 1))
    keepalive_backup="${keepalive_link}.legacy-${keepalive_epoch}"
  done
  mv "$keepalive_link" "$keepalive_backup"
  ln -s "$keepalive_source" "$keepalive_link"
  printf 'INFO: adopted legacy Claude keepalive: %s -> %s\n' \
    "$keepalive_backup" "$keepalive_link"
elif [[ -e "$keepalive_link" || -L "$keepalive_link" ]]; then
  printf 'WARN: not replacing existing %s\n' "$keepalive_link" >&2
else
  ln -s "$keepalive_source" "$keepalive_link"
  printf 'INFO: installed Claude keepalive: %s\n' "$keepalive_link"
fi

if [[ ! -e "$health_link" && ! -L "$health_link" ]]; then
  ln -s "$health_source" "$health_link"
elif [[ -L "$health_link" && "$(readlink "$health_link")" == "$health_source" ]]; then
  printf 'INFO: Subswitch health is already installed: %s\n' "$health_link"
else
  printf 'WARN: not replacing existing %s\n' "$health_link" >&2
fi

# The Mac client uses both Forge helpers. Adopt legacy standalone copies
# recoverably so client installation cannot leave the remote protocol stale.
for helper in forge-resolve forge-resume; do
resolver_source="$repo_dir/integration/forge/$helper"
resolver_link="$local_bin/$helper"
[[ -x "$resolver_source" ]] || { printf 'ERROR: missing Forge resolver\n' >&2; exit 1; }
if [[ -L "$resolver_link" && "$(readlink "$resolver_link")" == "$resolver_source" ]]; then
  printf 'INFO: Forge resolver is already installed: %s\n' "$resolver_link"
elif [[ -f "$resolver_link" && ! -L "$resolver_link" ]]; then
  resolver_epoch="$(date +%s)"
  resolver_backup="${resolver_link}.legacy-${resolver_epoch}"
  while [[ -e "$resolver_backup" || -L "$resolver_backup" ]]; do
    resolver_epoch=$((resolver_epoch + 1))
    resolver_backup="${resolver_link}.legacy-${resolver_epoch}"
  done
  mv "$resolver_link" "$resolver_backup"
  ln -s "$resolver_source" "$resolver_link"
  printf 'INFO: adopted legacy Forge resolver: %s -> %s\n' "$resolver_backup" "$resolver_link"
elif [[ -e "$resolver_link" || -L "$resolver_link" ]]; then
  printf 'WARN: not replacing existing %s\n' "$resolver_link" >&2
else
  ln -s "$resolver_source" "$resolver_link"
fi
done

case ":${PATH:-}:" in
  *":$local_bin:"*) ;;
  *) printf 'WARN: add %s before the real CLI directories in PATH.\n' "$local_bin" >&2 ;;
esac

for unit in subswitchd.service subswitch-heartbeat.service subswitch-heartbeat.timer \
  claude-update.service claude-update.timer \
  claude-keepalive.service claude-keepalive.timer \
  subswitch-health.service subswitch-health.timer; do
  unit_source="$repo_dir/systemd/$unit"
  if [[ ! -f "$unit_source" ]]; then
    unit_source="$repo_dir/integration/forge/systemd-user/$unit"
  fi
  [[ -f "$unit_source" ]] || { printf 'ERROR: missing user unit: %s\n' "$unit" >&2; exit 1; }
  /usr/bin/python3 - "$unit_source" "$unit_dir/$unit" "$service_repo_dir" "$service_home" <<'PYUNIT'
from pathlib import Path
import os, sys
source, target, repo, home = sys.argv[1:]
text = Path(source).read_text().replace('@REPO@', repo).replace('@HOME@', home)
Path(target).write_text(text)
os.chmod(target, 0o600)
PYUNIT
  printf 'INFO: installed user unit: %s\n' "$unit_dir/$unit"
done

systemd-analyze --user verify \
  "$unit_dir/subswitchd.service" \
  "$unit_dir/subswitch-heartbeat.service" \
  "$unit_dir/subswitch-heartbeat.timer" \
  "$unit_dir/claude-keepalive.service" \
  "$unit_dir/claude-keepalive.timer" \
  "$unit_dir/subswitch-health.service" \
  "$unit_dir/subswitch-health.timer" \
  "$unit_dir/claude-update.service" \
  "$unit_dir/claude-update.timer"
systemctl --user daemon-reload
systemctl --user enable --now subswitchd.service
systemctl --user enable --now subswitch-heartbeat.timer
systemctl --user enable --now claude-keepalive.timer
systemctl --user enable --now subswitch-health.timer

printf 'INFO: verify persistent user services with: loginctl show-user %s -p Linger\n' "${USER:-$(id -un)}"
