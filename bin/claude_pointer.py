#!/usr/bin/env python3
"""Safe Claude-home pointer operations used by ``claude`` and ``cswap``.

This adapter intentionally never refreshes, copies, or writes credentials. The
daemon is the only writer of ``claude-store`` files; a live lane credential is
co-owned with Claude Code under that home's refresh locks.  This adapter owns
``claude-current`` and new-process dispatch credits.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import fcntl
import math
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'daemon'))
from allocation import capacity, model_key, usage_windows, timestamp
from claude_lanes import LaneError, account_digest, interactive_home_onboarding_complete
from policy import claude_observation_freshness_seconds, claude_wall_kind

DEFAULT_HOMES = ("~/.claude", "~/.claude-2", "~/.claude-3", "~/.claude-4", "~/.claude-5")
USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
PROFILE_URL = "https://api.anthropic.com/api/oauth/profile"
OAUTH_BETA = "oauth-2025-04-20"


class PointerError(RuntimeError):
    pass


class ProbeDenied(PointerError):
    def __init__(self, reason: str, cached_usage: Any = None) -> None:
        super().__init__("provider probe denied: %s" % reason)
        self.reason = reason
        self.cached_usage = cached_usage


class ProviderNetworkBypass(PointerError):
    pass


_PROBE_EPISODE = "cswap:%s:%s" % (os.getpid(), time.monotonic_ns())
_PROBE_ADMISSION_DEPTH = 0
_LAUNCH_REQUESTED_MODEL: Optional[str] = None
_LAUNCH_HEADLESS = False
_LAUNCH_RESUME_SESSION_ID: Optional[str] = None

_PARSER_VALUE_OPTIONS = frozenset((
    "--add-dir", "--agent", "--agents", "--allowedTools", "--allowed-tools",
    "--append-system-prompt", "--autocompact", "--betas", "--debug-file",
    "--disallowedTools", "--disallowed-tools", "--effort", "--environment",
    "--fallback-model", "--file", "--input-format", "--json-schema",
    "--max-budget-usd", "--mcp-config", "--model", "--name", "-n",
    "--output-format", "--permission-mode", "--permission-prompts",
    "--plugin-dir", "--plugin-url", "--remote-control-session-name-prefix",
    "--session-id", "--setting-sources", "--settings", "--system-prompt",
    "--system-prompt-snapshot", "--tools",
    "--system-prompt-file", "--append-system-prompt-file",
    "--permission-prompt-tool", "--append-subagent-system-prompt",
    "--append-subagent-system-prompt-file", "--agent-id", "--agent-name",
    "--agent-type", "--resume-session-at",
))


def _requested_launch_model(argv: List[str]) -> Optional[str]:
    """Return the last explicit CLI model, without interpreting prompt text."""
    raw: Optional[str] = None
    index = 0
    while index < len(argv):
        argument = argv[index]
        if argument == "--":
            break
        if argument == "--model":
            if index + 1 < len(argv):
                raw = argv[index + 1]
            index += 1
        elif argument.startswith("--model="):
            raw = argument.split("=", 1)[1]
        elif argument in _PARSER_VALUE_OPTIONS:
            index += 2
            continue
        index += 1
    if not isinstance(raw, str) or not raw.strip():
        return None
    key = model_key(raw)
    labels = {"fable": "Fable", "opus": "Opus", "sonnet": "Sonnet", "haiku": "Haiku"}
    return labels.get(key)


def _session_targeted_launch(argv: List[str]) -> bool:
    """A resumed, preassigned, or detached conversation keeps its home."""
    index = 0
    while index < len(argv):
        argument = argv[index]
        if argument == "--":
            break
        if (argument in ("--resume", "-r", "--continue", "-c", "--from-pr",
                         "--resume-session-at", "--session-id", "--background", "--bg")
                or argument.startswith("--resume=")
                or argument.startswith("--from-pr=")
                or argument.startswith("--resume-session-at=")
                or argument.startswith("--session-id=")
                or (argument.startswith("-") and not argument.startswith("--")
                    and any(flag in argument[1:] for flag in ("r", "c")))):
            return True
        index += 2 if argument in _PARSER_VALUE_OPTIONS else 1
    return False


_CLAUDE_MANAGEMENT_COMMANDS = frozenset((
    "agents", "attach", "auth", "auto-mode", "config", "doctor", "gateway",
    "import", "install", "logs", "mcp", "plugin", "plugins", "project",
    "respawn", "rm", "setup-token", "stop", "kill", "ultrareview",
    "update", "upgrade",
))


def _management_command(argv: List[str]) -> bool:
    """Management CLI output is not a new model inference launch."""
    index = 0
    while index < len(argv):
        argument = argv[index]
        if argument == "--":
            return False
        if argument in ("-p", "--print"):
            return False
        if argument in ("--help", "-h", "--version", "-v"):
            return True
        if argument in _PARSER_VALUE_OPTIONS:
            index += 2
            continue
        if argument.startswith("-"):
            index += 1
            continue
        return argument in _CLAUDE_MANAGEMENT_COMMANDS
    return False


def _exact_resume_session_id(argv: List[str]) -> Optional[str]:
    """Return the last exact ``--resume`` UUID, never picker text."""
    index = 0
    session_id: Optional[str] = None
    while index < len(argv):
        argument = argv[index]
        if argument == "--":
            break
        if argument in ("--resume", "-r"):
            value = argv[index + 1] if index + 1 < len(argv) and not argv[index + 1].startswith("-") else None
            session_id = value.lower() if _exact_resume_uuid(value) else None
            index += 2 if index + 1 < len(argv) and not argv[index + 1].startswith("-") else 1
            continue
        if argument.startswith("--resume="):
            value = argument.split("=", 1)[1]
            session_id = value.lower() if _exact_resume_uuid(value) else None
            index += 1
            continue
        if argument.startswith("-r") and len(argument) > 2:
            # The short optional value retains a leading equals sign, so
            # ``-r=UUID`` is picker text rather than the UUID spelling.
            value = argument[2:]
            session_id = value.lower() if _exact_resume_uuid(value) else None
            index += 1
            continue
        index += 2 if argument in _PARSER_VALUE_OPTIONS else 1
    return session_id


def _exact_resume_launch(argv: List[str]) -> bool:
    """Whether argv is a session-pinned ``--resume`` launch, not the picker."""
    return _exact_resume_session_id(argv) is not None


def _exact_resume_uuid(value: Any) -> bool:
    """Accept only the CLI's canonical UUID spelling, never picker text."""
    if not isinstance(value, str):
        return False
    try:
        return str(uuid.UUID(value)) == value.lower()
    except (AttributeError, ValueError):
        return False


def _headless_launch(argv: List[str]) -> bool:
    """Whether parsed launch options request Claude's non-interactive mode."""
    index = 0
    while index < len(argv):
        argument = argv[index]
        if argument == "--":
            break
        if argument in ("--print", "-p", "--background", "--bg"):
            return True
        index += 2 if argument in _PARSER_VALUE_OPTIONS else 1
    try:
        return not sys.stdout.isatty()
    except AttributeError:
        return True


@contextlib.contextmanager
def _launch_model_context(model: Optional[str], argv: List[str]) -> Iterable[None]:
    """Expose one launch argv's model and resume semantics to the selector."""
    global _LAUNCH_REQUESTED_MODEL, _LAUNCH_HEADLESS, _LAUNCH_RESUME_SESSION_ID
    previous = _LAUNCH_REQUESTED_MODEL
    previous_headless = _LAUNCH_HEADLESS
    previous_session_id = _LAUNCH_RESUME_SESSION_ID
    _LAUNCH_REQUESTED_MODEL = model
    _LAUNCH_RESUME_SESSION_ID = _exact_resume_session_id(argv)
    _LAUNCH_HEADLESS = _headless_launch(argv)
    try:
        yield
    finally:
        _LAUNCH_REQUESTED_MODEL = previous
        _LAUNCH_HEADLESS = previous_headless
        _LAUNCH_RESUME_SESSION_ID = previous_session_id


def _interactive_resume_home_ready(home: Path, session_id: Optional[str] = None) -> bool:
    """Require onboarding and, for exact resume, the confined UUID transcript."""
    try:
        raw = (home / ".claude.json").read_text(encoding="utf-8")
        preferences = json.loads(raw)
    except (OSError, TypeError, ValueError, UnicodeError):
        return False
    if not interactive_home_onboarding_complete(preferences):
        return False
    if session_id is None:
        return True
    from subswitchd import _claude_exact_transcript

    transcript = _claude_exact_transcript(str(home), session_id)
    if transcript is None:
        return False
    try:
        if not transcript.is_file():
            return False
        with transcript.open(encoding="utf-8") as stream:
            for line in stream:
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if (isinstance(record, dict)
                        and record.get("sessionId") == session_id
                        and record.get("type") in ("user", "assistant")
                        and isinstance(record.get("message"), dict)
                        and record["message"].get("content")):
                    return True
    except (OSError, UnicodeError):
        return False
    return False


def config_root() -> Path:
    return Path(os.environ.get("SUBSWITCH_CONFIG_HOME", "~/.config/subswitch")).expanduser()


def _runtime_config() -> Dict[str, Any]:
    try:
        payload = json.loads((config_root() / "config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _observation_freshness_seconds(runtime_config: Optional[Dict[str, Any]] = None) -> float:
    return claude_observation_freshness_seconds(
        runtime_config if runtime_config is not None else _runtime_config()
    )


def _claude_harvest_horizon_seconds(runtime_config: Optional[Dict[str, Any]] = None) -> float:
    """Read the existing Claude harvest setting for selector weighting only."""
    claude = (runtime_config if runtime_config is not None else _runtime_config()).get("claude")
    claude = claude if isinstance(claude, dict) else {}
    harvest = claude.get("harvest")
    harvest = harvest if isinstance(harvest, dict) else {}
    try:
        hours = float(harvest.get("windowHours", 24))
    except (TypeError, ValueError):
        hours = 24.0
    return max(1.0, hours) * 3600.0


def pointer_path() -> Path:
    return config_root() / "claude-current"


def bootstrap_marker_path() -> Path:
    # Deleting a previously-created pointer must not become a silent fallback.
    return config_root() / ".claude-current-initialized"


def _canonical_path(value: str) -> Path:
    candidate = Path(value).expanduser()
    if not candidate.is_absolute():
        raise PointerError("Claude home must be an absolute path")
    try:
        resolved = candidate.resolve(strict=True)
    except OSError as exc:
        raise PointerError("Claude home does not exist") from exc
    if str(candidate) != str(resolved):
        raise PointerError("Claude home must be canonical (not a symlink)")
    return resolved


def load_claude_homes(*, allow_unavailable: bool = False) -> Tuple[Path, ...]:
    configured: Iterable[Any] = DEFAULT_HOMES
    config_file = config_root() / "config.json"
    if config_file.exists():
        try:
            data = json.loads(config_file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise PointerError("invalid subswitch config.json") from exc
        section = data.get("claude") if isinstance(data, dict) else None
        if isinstance(section, dict) and "homes" in section:
            configured = section["homes"]
    if not isinstance(configured, (list, tuple)):
        raise PointerError("claude.homes must be a list")
    homes: List[Path] = []
    for raw in configured:
        if not isinstance(raw, str):
            raise PointerError("claude.homes contains a non-string value")
        if allow_unavailable:
            home = Path(raw).expanduser()
            if not home.is_absolute():
                raise PointerError("Claude home must be an absolute path")
        else:
            home = _canonical_path(raw)
        if home not in homes:
            homes.append(home)
    if not homes:
        raise PointerError("claude.homes is empty")
    return tuple(homes)


def _open_credentials(home: Path) -> Dict[str, Any]:
    credential = home / ".credentials.json"
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(credential, flags)
    except OSError as exc:
        raise PointerError("invalid Claude credential file") from exc
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise PointerError("Claude credential must be a regular file")
        if info.st_uid != os.getuid():
            raise PointerError("Claude credential is not owned by this user")
        if stat.S_IMODE(info.st_mode) != 0o600:
            raise PointerError("Claude credential must have mode 0600")
        with os.fdopen(descriptor, "r", encoding="utf-8") as handle:
            descriptor = -1
            try:
                content = handle.read()
            except UnicodeError as exc:
                raise PointerError("Claude credential contains invalid UTF-8") from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    try:
        payload = json.loads(content)
    except ValueError as exc:
        raise PointerError("Claude credential contains invalid JSON") from exc
    if not isinstance(payload, dict):
        raise PointerError("Claude credential must contain an object")
    return payload


def validate_claude_home(value: str | Path, homes: Optional[Tuple[Path, ...]] = None) -> Tuple[Path, Dict[str, Any]]:
    home = _canonical_path(str(value))
    allowlist = homes if homes is not None else load_claude_homes()
    if home not in allowlist:
        raise PointerError("Claude home is not in the configured allowlist")
    info = home.lstat()
    if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
        raise PointerError("Claude home must be a regular directory")
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise PointerError("Claude home must be owner-owned mode 0700")
    return home, _open_credentials(home)


def _credential_error_record(number: int, active: bool, error: PointerError) -> Dict[str, Any]:
    """Keep a bad inactive slot visible without turning the whole roster stale."""
    message = str(error)
    if not (message in ("invalid Claude credential file", "Claude home must be owner-owned mode 0700")
            or message.startswith("Claude credential ")):
        raise error
    return {
        "number": number,
        "active": active,
        "usageStatus": "invalid-credential",
        "usageAgeSeconds": None,
    }


def read_active_pointer(*, allow_bootstrap: bool = False, allow_dangling: bool = False) -> Optional[Path]:
    path = pointer_path()
    if path.is_symlink():
        raise PointerError("Claude pointer must be a regular file")
    if not path.exists():
        if not allow_bootstrap or bootstrap_marker_path().exists():
            raise PointerError("Claude pointer is missing")
        homes = load_claude_homes()
        default = homes[0]
        validate_claude_home(default, homes)
        atomic_write_active_pointer(default)
        _write_bootstrap_marker()
        return default
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
            raise PointerError("Claude pointer must be a regular file")
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
            raise PointerError("Claude pointer must be owner-owned mode 0600")
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise PointerError("cannot read Claude pointer") from exc
    if not raw.endswith("\n") or raw.count("\n") != 1:
        raise PointerError("Claude pointer must contain exactly one newline-terminated path")
    if allow_dangling and raw[:-1] not in {str(home) for home in load_claude_homes()}:
        return None
    home, _ = validate_claude_home(raw[:-1])
    return home


def _fsync_directory(directory: Path) -> None:
    descriptor = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def atomic_write_active_pointer(home: str | Path) -> Path:
    homes = load_claude_homes()
    selected, _ = validate_claude_home(home, homes)
    directory = config_root()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = pointer_path()
    descriptor, temporary = tempfile.mkstemp(prefix=".claude-current.", dir=directory)
    try:
        os.fchmod(descriptor, 0o600)
        os.write(descriptor, (str(selected) + "\n").encode("utf-8"))
        os.fsync(descriptor)
        os.close(descriptor)
        descriptor = -1
        os.replace(temporary, path)
        _fsync_directory(directory)
    except BaseException:
        if descriptor >= 0:
            os.close(descriptor)
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise
    return selected


def _write_bootstrap_marker() -> None:
    marker = bootstrap_marker_path()
    descriptor, temporary = tempfile.mkstemp(prefix=".claude-current-init.", dir=config_root())
    try:
        os.fchmod(descriptor, 0o600)
        os.write(descriptor, b"initialized\n")
        os.fsync(descriptor)
        os.close(descriptor)
        descriptor = -1
        os.replace(temporary, marker)
        _fsync_directory(config_root())
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def _oauth(payload: Dict[str, Any]) -> Dict[str, Any]:
    nested = payload.get("claudeAiOauth")
    return nested if isinstance(nested, dict) else payload


def _metadata(payload: Dict[str, Any]) -> Dict[str, Any]:
    oauth = _oauth(payload)
    return {
        "email": payload.get("email") or oauth.get("email"),
        "organizationUuid": (payload.get("organizationUuid") or payload.get("organization_uuid")
                             or oauth.get("organizationUuid") or oauth.get("organization_uuid")),
        "tier": payload.get("tier") or payload.get("subscriptionType") or oauth.get("tier"),
        "accessToken": oauth.get("accessToken") or oauth.get("access_token"),
        "expiresAt": oauth.get("expiresAt") or oauth.get("expires_at"),
    }


def _cache_path() -> Path:
    return config_root() / "claude-usage-cache.json"


def _load_cache() -> Dict[str, Dict[str, Any]]:
    try:
        data = json.loads(_cache_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(key): value for key, value in data.items() if isinstance(value, dict)}


def _write_cache(cache: Dict[str, Dict[str, Any]]) -> None:
    """Persist normalized probe state only; credentials/tokens are never cached."""
    directory = config_root()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".claude-usage-cache.", dir=directory)
    try:
        os.fchmod(descriptor, 0o600)
        content = json.dumps(cache, separators=(",", ":"), sort_keys=True).encode("utf-8")
        os.write(descriptor, content)
        os.fsync(descriptor)
        os.close(descriptor)
        descriptor = -1
        os.replace(temporary, _cache_path())
        _fsync_directory(directory)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def _subswitchctl_path() -> str:
    configured = os.environ.get("SUBSWITCHCTL")
    if configured:
        return configured
    return str(Path(__file__).resolve().with_name("subswitchctl"))


def _probe_cli(arguments: List[str], episode: Optional[str] = None) -> Tuple[int, Dict[str, Any]]:
    env = dict(os.environ)
    env["SUBSWITCH_PROBE_EPISODE"] = _PROBE_EPISODE
    env["SUBSWITCH_PROBE"] = "1"
    if episode:
        arguments = [*arguments, "--episode", episode]
    try:
        completed = subprocess.run(
            [_subswitchctl_path(), *arguments],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise PointerError("provider probe ledger is unavailable") from exc
    try:
        payload = json.loads(completed.stdout)
    except ValueError as exc:
        raise PointerError(
            "provider probe ledger returned invalid JSON: %s"
            % completed.stderr.strip()
        ) from exc
    if not isinstance(payload, dict):
        raise PointerError("provider probe ledger returned a non-object")
    return completed.returncode, payload


def _probe_admit(
    slot: int, kind: str, episode: Optional[str] = None,
    identity: Optional[str] = None,
) -> None:
    arguments = [
        "probe-admit", "--provider", "claude", "--slot", str(slot),
        "--kind", kind,
    ]
    if identity:
        arguments.extend(("--identity", identity))
    code, payload = _probe_cli(arguments, episode)
    if code == 0 and payload.get("admitted") is True:
        return
    if code == 75 and payload.get("admitted") is False:
        raise ProbeDenied(
            str(payload.get("reason") or "denied"), payload.get("cachedUsage")
        )
    raise PointerError("provider probe admission failed")


def _probe_record(
    slot: int, kind: str, status: str, resets_at: Optional[str] = None,
    episode: Optional[str] = None, identity: Optional[str] = None,
    usage: Optional[Dict[str, Any]] = None,
    identity_evidence: Optional[Dict[str, str]] = None,
) -> None:
    arguments = [
        "probe-record", "--provider", "claude", "--slot", str(slot),
        "--kind", kind, "--status", status,
    ]
    if resets_at:
        arguments.extend(("--resets-at", resets_at))
    if identity:
        arguments.extend(("--identity", identity))
    if usage is not None:
        arguments.extend((
            "--usage-json", json.dumps(usage, separators=(",", ":"), sort_keys=True),
        ))
    if identity_evidence is not None:
        arguments.extend((
            "--identity-json",
            json.dumps(identity_evidence, separators=(",", ":"), sort_keys=True),
        ))
    code, payload = _probe_cli(arguments, episode)
    if code != 0 or payload.get("recorded") is not True:
        raise PointerError("provider probe outcome was not recorded")


@contextlib.contextmanager
def _admitted_provider_http():
    global _PROBE_ADMISSION_DEPTH
    _PROBE_ADMISSION_DEPTH += 1
    try:
        yield
    finally:
        _PROBE_ADMISSION_DEPTH -= 1


def _request_json(url: str, token: str) -> Dict[str, Any]:
    if os.environ.get("SUBSWITCH_NETWORK_GUARD") == "1" and not _PROBE_ADMISSION_DEPTH:
        raise ProviderNetworkBypass(
            "provider HTTP escaped probe-admit in the cswap process"
        )
    request = urllib.request.Request(url, headers={"Authorization": "Bearer " + token,
        "anthropic-beta": OAUTH_BETA, "User-Agent": "subswitch/1.0"})
    with urllib.request.urlopen(request, timeout=10) as response:
        result = json.loads(response.read().decode("utf-8"))
    if not isinstance(result, dict):
        raise ValueError("response is not an object")
    return result


def _reset_hint(payload: Dict[str, Any]) -> Optional[str]:
    values: List[str] = []
    for value in payload.values():
        if isinstance(value, dict):
            reset = value.get("resets_at")
            if isinstance(reset, str) and reset:
                values.append(reset)
        elif isinstance(value, list):
            for item in value:
                reset = item.get("resets_at") if isinstance(item, dict) else None
                if isinstance(reset, str) and reset:
                    values.append(reset)
    return min(values) if values else None


def _provider_request_json(
    url: str, token: str, slot: int, kind: str, episode: Optional[str] = None,
    identity: Optional[str] = None,
) -> Dict[str, Any]:
    _probe_admit(slot, kind, episode, identity)
    try:
        with _admitted_provider_http():
            payload = _request_json(url, token)
    except urllib.error.HTTPError as exc:
        _probe_record(
            slot, kind, "429" if exc.code == 429 else "error",
            episode=episode, identity=identity,
        )
        raise
    except Exception:
        _probe_record(slot, kind, "error", episode=episode, identity=identity)
        raise
    usage = _usage_from_response(payload) if kind == "usage" else None
    if kind == "usage" and usage is None:
        limits = payload.get("limits") if isinstance(payload, dict) else None
        kinds = [str(item.get("kind")) for item in limits
                 if isinstance(item, dict) and isinstance(item.get("kind"), str)] \
            if isinstance(limits, list) else []
        print("Claude usage incomplete schema=%s" % json.dumps({
            "topLevelKeys": sorted(str(key) for key in payload) if isinstance(payload, dict) else [],
            "limitKinds": kinds,
            "fiveHourPresent": payload.get("five_hour") is not None if isinstance(payload, dict) else False,
        }), file=sys.stderr)
    profile = payload.get("account") if isinstance(payload.get("account"), dict) else {}
    organization = payload.get("organization") if isinstance(payload.get("organization"), dict) else {}
    identity_evidence = None
    if kind == "identity":
        email = str(profile.get("email") or payload.get("email") or "")
        organization_uuid = str(
            organization.get("uuid") or organization.get("id")
            or payload.get("organizationUuid") or ""
        )
        if email and organization_uuid:
            identity_evidence = {
                "email": email,
                "organizationUuid": organization_uuid,
                "accessTokenDigest": hashlib.sha256(token.encode("utf-8")).hexdigest(),
            }
    _probe_record(
        slot, kind, "error" if kind == "usage" and usage is None else "ok",
        _reset_hint(payload), episode,
        identity=identity, usage=usage, identity_evidence=identity_evidence,
    )
    return payload


def _iso(value: Any) -> Optional[str]:
    return value if isinstance(value, str) and value else None


def _usage_from_response(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    limits = payload.get("limits")
    five_present = payload.get("five_hour") is not None
    five = weekly = None
    scoped: List[Dict[str, Any]] = []
    unknown_limit = False
    for item in limits if isinstance(limits, list) else []:
        if not isinstance(item, dict):
            continue
        kind = item.get("kind")
        if kind in ("session", "five_hour", "five-hour", "fiveHour"):
            five_present = True
        if kind not in ("session", "weekly_all", "weekly_scoped") and (
            item.get("severity") == "critical"
            or (isinstance(item.get("percent"), (int, float))
                and item.get("group") != "weekly")
        ):
            unknown_limit = True
        if not isinstance(item.get("percent"), (int, float)) and item.get("severity") != "critical":
            continue
        pct = float(item["percent"]) if isinstance(item.get("percent"), (int, float)) else 0.0
        if item.get("severity") == "critical": pct = max(pct, 100.0)
        record = {"pct": pct, "resetsAt": _iso(item.get("resets_at"))}
        if kind == "session": five = record
        elif kind == "weekly_all": weekly = record
        elif kind == "weekly_scoped":
            scope = item.get("scope") if isinstance(item.get("scope"), dict) else {}
            model = scope.get("model") if isinstance(scope.get("model"), dict) else {}
            name = model.get("display_name")
            if isinstance(name, str) and name: scoped.append(dict(record, name=name))
    def top_level(name: str) -> Optional[Dict[str, Any]]:
        value = payload.get(name)
        if not isinstance(value, dict) or not isinstance(value.get("utilization"), (int, float)): return None
        return {"pct": float(value["utilization"]), "resetsAt": _iso(value.get("resets_at"))}
    five = five or top_level("five_hour")
    weekly = weekly or top_level("seven_day")
    if unknown_limit or weekly is None or (five_present and five is None): return None
    for window in [five, weekly, *scoped]:
        if window is None or window["pct"] == 0.0: continue
        reset = window.get("resetsAt")
        try:
            if reset is None: return None
            datetime.fromisoformat(reset.replace("Z", "+00:00"))
        except ValueError:
            return None
    result: Dict[str, Any] = {"scoped": scoped, "sevenDay": weekly}
    if five is not None: result["fiveHour"] = five
    return result


def _usage_from_ledger_cache(payload: Any) -> Tuple[Optional[Dict[str, Any]], Optional[float]]:
    """Convert subswitchctl's serialized Window records to cswap's roster shape."""

    if not isinstance(payload, dict):
        return None, None
    observed_at = payload.get("observedAt")
    if not isinstance(observed_at, (int, float)):
        return None, None
    usage: Dict[str, Any] = {"scoped": []}
    for raw in payload.get("windows") or []:
        if not isinstance(raw, dict) or not isinstance(raw.get("usedPercent"), (int, float)):
            return None, None
        reset = raw.get("resetsAt")
        if isinstance(reset, (int, float)):
            reset = datetime.fromtimestamp(float(reset), timezone.utc).isoformat().replace(
                "+00:00", "Z"
            )
        record = {
            "pct": float(raw["usedPercent"]),
            "resetsAt": _iso(reset),
        }
        name = str(raw.get("name") or "")
        if name == "fiveHour":
            usage["fiveHour"] = record
        elif name == "sevenDay":
            usage["sevenDay"] = record
        elif name.startswith("scoped:"):
            usage["scoped"].append(dict(record, name=name.split(":", 1)[1]))
    if "sevenDay" not in usage:
        return None, None
    return usage, float(observed_at)


def _direct_ledger_usage(state: Any, slot: int, *, allow_stale: bool = False) -> Tuple[Optional[Dict[str, Any]], Optional[float]]:
    """Return a successful daemon direct observation in the roster cache shape."""

    ledger = state.get("probeLedger") if isinstance(state, dict) else None
    claude = ledger.get("claude") if isinstance(ledger, dict) else None
    entry = claude.get(str(slot)) if isinstance(claude, dict) else None
    if (
        not isinstance(entry, dict)
        or not ((entry.get("source") == "direct" and entry.get("direct_reason") == "success")
                or (allow_stale and entry.get("direct_reason") == "429"))
    ):
        return None, None
    observed_at = entry.get("observed_at")
    if not isinstance(observed_at, (int, float)):
        return None, None
    windows = []
    for raw in entry.get("windows") or []:
        if not isinstance(raw, dict):
            return None, None
        name = raw.get("name")
        used_percent = raw.get("used_percent", raw.get("usedPercent"))
        resets_at = raw.get("resets_at", raw.get("resetsAt"))
        if not isinstance(name, str) or not isinstance(used_percent, (int, float)):
            return None, None
        if isinstance(resets_at, (int, float)):
            resets_at = datetime.fromtimestamp(
                float(resets_at), timezone.utc
            ).isoformat().replace("+00:00", "Z")
        windows.append({
            "name": name,
            "usedPercent": float(used_percent),
            "resetsAt": resets_at,
        })
    return _usage_from_ledger_cache({
        "observedAt": float(observed_at), "windows": windows,
    })


def _profile_identity(token: str, slot: int, episode: Optional[str] = None) -> Dict[str, Any]:
    profile = _provider_request_json(
        os.environ.get("SUBSWITCH_CLAUDE_PROFILE_URL", PROFILE_URL),
        token, slot, "identity", episode,
    )
    account = profile.get("account") if isinstance(profile.get("account"), dict) else {}
    organization = profile.get("organization") if isinstance(profile.get("organization"), dict) else {}
    return {"email": account.get("email") or profile.get("email"),
            "organizationUuid": organization.get("uuid") or organization.get("id") or profile.get("organizationUuid"),
            "tier": organization.get("rate_limit_tier") or account.get("subscription_type")}


def _token_is_expired(value: Any, now: float) -> bool:
    """Accept Claude's epoch-millisecond expiry while failing closed if expired."""
    if value is None:
        return False
    if isinstance(value, (int, float)):
        seconds = float(value) / 1000 if value > 10_000_000_000 else float(value)
        return seconds <= now
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).replace(tzinfo=timezone.utc).timestamp() <= now
        except ValueError:
            return True
    return True


def _complete_identity(identity: Dict[str, Any]) -> bool:
    return bool(identity.get("email") and identity.get("organizationUuid"))


def _cached_identity(entry: Any) -> Dict[str, Any]:
    if not isinstance(entry, dict):
        return {}
    identity = {key: entry.get(key) for key in ("email", "organizationUuid", "tier")}
    return identity if _complete_identity(identity) else {}


def _stale_slot_homes(state: Dict[str, Any], homes: Tuple[Path, ...]) -> bool:
    telemetry = state.get("claudeTelemetry")
    return (isinstance(telemetry, dict) and "homes" in telemetry
            and telemetry["homes"] != [str(home) for home in homes])


def _persisted_identity(slot: int) -> Dict[str, Any]:
    """Return the daemon's last known slot identity without contacting Claude."""
    try:
        state = json.loads((config_root() / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(state, dict):
        return {}
    if _stale_slot_homes(state, load_claude_homes()):
        return {}
    known = state.get("claudeIdentities")
    entry = known.get(str(slot)) if isinstance(known, dict) else None
    if isinstance(entry, dict):
        identity = {
            "email": entry.get("email"), "organizationUuid": entry.get("org"),
            "tier": entry.get("tier"),
        }
        if _complete_identity(identity):
            return identity
    telemetry = state.get("claudeTelemetry")
    payload = telemetry.get("payload") if isinstance(telemetry, dict) else None
    accounts = payload.get("accounts") if isinstance(payload, dict) else None
    for account in accounts if isinstance(accounts, list) else []:
        if not isinstance(account, dict) or account.get("number") != slot:
            continue
        identity = {
            "email": account.get("email") or account.get("emailAddress"),
            "organizationUuid": account.get("organizationUuid"), "tier": account.get("tier"),
        }
        if _complete_identity(identity):
            return identity
    return {}


def _continuing_probe_episode(slot: int) -> Optional[str]:
    """Reuse the direct episode that a just-finished ``list`` reserved."""
    try:
        state = json.loads((config_root() / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if isinstance(state, dict) and _stale_slot_homes(state, load_claude_homes()):
        return None
    ledger = state.get("probeLedger") if isinstance(state, dict) else None
    claude = ledger.get("claude") if isinstance(ledger, dict) else None
    entry = claude.get(str(slot)) if isinstance(claude, dict) else None
    episode = entry.get("episode_id") if isinstance(entry, dict) else None
    until = entry.get("direct_until_wall") if isinstance(entry, dict) else None
    if isinstance(episode, str) and episode and isinstance(until, (int, float)) and until > time.time():
        return episode
    return None


def _identity_with_source(
    home: str | Path, slot: Optional[int], cache: Dict[str, Dict[str, Any]],
    probe: bool = True,
) -> Tuple[Dict[str, Any], bool]:
    """Resolve a switch identity; the bool is true only for a stale fallback."""
    _, payload = validate_claude_home(home)
    metadata = _metadata(payload)
    identity = {key: metadata.get(key) for key in ("email", "organizationUuid", "tier")}
    if slot is None:
        homes = load_claude_homes()
        try:
            slot = homes.index(Path(home).resolve()) + 1
        except ValueError as exc:
            raise PointerError("Claude home has no configured slot") from exc
    if _complete_identity(identity):
        return identity, False
    cached = _cached_identity(cache.get(str(home)))
    if cached:
        for key, value in cached.items():
            if value and not identity.get(key): identity[key] = value
        return identity, False
    token = metadata.get("accessToken")
    if not isinstance(token, str) or not token:
        raise PointerError("identity=unavailable reason=no-access-token")
    if not probe:
        # The locked tick launched this switch. A profile probe here would
        # call the control client and block on the lock its own parent holds,
        # so the persisted identity is the only admissible answer.
        stale = _persisted_identity(slot)
        return (stale, True) if stale else (identity, True)
    try:
        fetched = _profile_identity(token, slot, _continuing_probe_episode(slot))
    except (ProbeDenied, OSError, ValueError, UnicodeError, PointerError) as exc:
        stale = _persisted_identity(slot)
        if stale:
            return stale, True
        reason = exc.reason if isinstance(exc, ProbeDenied) else "unavailable"
        raise PointerError("identity=unavailable reason=%s" % reason) from exc
    for key, value in fetched.items():
        if value and not identity.get(key): identity[key] = value
    if not _complete_identity(identity):
        stale = _persisted_identity(slot)
        if stale:
            return stale, True
        raise PointerError("identity=unavailable reason=incomplete")
    cache[str(home)] = {**cache.get(str(home), {}),
                        **{key: value for key, value in identity.items() if value}}
    _write_cache(cache)
    return identity, False


def read_claude_identity(home: str | Path, slot: Optional[int] = None) -> Dict[str, Any]:
    """Read identity metadata, preferring cached and persisted switch identity."""
    identity, _ = _identity_with_source(home, slot, _load_cache())
    return identity


def probe_claude_usage(number: int, home: Path, active: bool, cache: Dict[str, Dict[str, Any]], now: float) -> Dict[str, Any]:
    """Return a normalized probe record using the daemon's shared ledger."""
    _, payload = validate_claude_home(home)
    metadata = _metadata(payload)
    token = metadata.pop("accessToken", None)
    expires_at = metadata.pop("expiresAt", None)
    cache_key = str(home)
    entry = cache.get(cache_key, {})
    record: Dict[str, Any] = {"number": number, "active": active, "usageStatus": "unknown", "usageAgeSeconds": None}
    record.update({key: value for key, value in metadata.items() if value})
    for identity_key in ("email", "organizationUuid", "tier"):
        if not record.get(identity_key) and entry.get(identity_key):
            record[identity_key] = entry[identity_key]
    if not isinstance(token, str) or not token:
        record["usageStatus"] = "missing-access-token"
        return record
    if _token_is_expired(expires_at, now):
        record["usageStatus"] = "expired-access-token"
        return record
    stale_max = _observation_freshness_seconds()
    observed_at = float(entry.get("observedAt", 0) or 0)
    age = max(0.0, now - observed_at) if observed_at else None
    try:
        if not record.get("email") or not record.get("organizationUuid"):
            for identity_key, value in _profile_identity(token, number).items():
                if value and not record.get(identity_key): record[identity_key] = value
        usage = _usage_from_response(_provider_request_json(
            os.environ.get("SUBSWITCH_CLAUDE_USAGE_URL", USAGE_URL),
            token, number, "usage", identity="%s|%s" % (
                str(record.get("organizationUuid") or ""),
                str(record.get("email") or ""),
            ),
        ))
        if usage is None:
            record["usageStatus"] = "incomplete-response"
            previous = dict(entry)
            previous["lastError"] = record["usageStatus"]
            previous.update({
                name: record[name]
                for name in ("email", "organizationUuid", "tier")
                if record.get(name)
            })
            cache[cache_key] = previous
        else:
            record["usageStatus"] = "ok"
            record["usageAgeSeconds"] = 0
            record["usage"] = usage
            cache[cache_key] = {"observedAt": now, "usage": usage,
                                 **{name: record[name] for name in ("email", "organizationUuid", "tier") if record.get(name)}}
    except ProbeDenied as exc:
        ledger_usage, ledger_observed_at = _usage_from_ledger_cache(exc.cached_usage)
        if ledger_usage is not None and ledger_observed_at is not None:
            record["usageStatus"] = "ok"
            record["usageAgeSeconds"] = max(0.0, now - ledger_observed_at)
            record["usage"] = ledger_usage
            cache[cache_key] = {
                **entry,
                "observedAt": ledger_observed_at,
                "usage": ledger_usage,
                **{
                    name: record[name]
                    for name in ("email", "organizationUuid", "tier")
                    if record.get(name)
                },
            }
        elif entry.get("usage") and age is not None and age <= stale_max:
            record["usageStatus"] = "ok"
            record["usageAgeSeconds"] = age
            record["usage"] = entry["usage"]
        else:
            record["usageStatus"] = "probe-denied-%s" % exc.reason
    except urllib.error.HTTPError as exc:
        record["usageStatus"] = "http-%s" % exc.code
        previous = dict(entry)
        previous["lastError"] = record["usageStatus"]
        cache[cache_key] = previous
    except (OSError, ValueError, UnicodeError):
        record["usageStatus"] = "unavailable"
        previous = dict(entry); previous["lastError"] = record["usageStatus"]; cache[cache_key] = previous
    return record


def render_cswap_json() -> Dict[str, Any]:
    homes = load_claude_homes()
    active = read_active_pointer(allow_bootstrap=False, allow_dangling=True)
    cache = _load_cache()
    now = time.time()
    accounts = []
    for index, home in enumerate(homes, 1):
        try:
            accounts.append(probe_claude_usage(index, home, home == active, cache, now))
        except PointerError as error:
            accounts.append(_credential_error_record(index, home == active, error))
    _write_cache(cache)
    return {"schemaVersion": 1, "activeAccountNumber": homes.index(active) + 1 if active else None, "accounts": accounts}


def render_cached_cswap_json() -> Dict[str, Any]:
    """Render the local roster and last observations without provider I/O."""

    homes = load_claude_homes()
    active = read_active_pointer(allow_bootstrap=False, allow_dangling=True)
    cache = _load_cache()
    try:
        state = json.loads((config_root() / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    state = state if isinstance(state, dict) else {}
    if _stale_slot_homes(state, homes):
        state = {}
    now = time.time()
    routing = _cached_launch_routing(homes, state, now)
    runtime_config = _runtime_config()
    default_model = "Fable"
    cache_changed = False
    accounts: List[Dict[str, Any]] = []
    for number, home in enumerate(homes, 1):
        try:
            _, payload = validate_claude_home(home, homes)
        except PointerError as error:
            record = _credential_error_record(number, home == active, error)
            record["launchEligibility"] = routing[str(home)]
            accounts.append(record)
            continue
        metadata = _metadata(payload)
        entry = cache.get(str(home), {})
        token = metadata.get("accessToken")
        token_digest = hashlib.sha256(token.encode("utf-8")).hexdigest() if isinstance(token, str) and token else ""
        bindings = state.get("claudeLaneBindings") or {}
        binding = bindings.get(str(home)) if isinstance(bindings, dict) else None
        profile = None
        profile_present = False
        for field in ("claudeVerifiedProfiles", "claudeLaneVerifiedProfiles"):
            profiles = state.get(field) or {}
            candidate = profiles.get(str(number)) if isinstance(profiles, dict) else None
            profile_present = profile_present or isinstance(candidate, dict)
            if isinstance(candidate, dict) and candidate.get("accessTokenDigest") == token_digest:
                profile = candidate
                break
        authority = binding if isinstance(binding, dict) else profile
        proof = profile if isinstance(profile, dict) else (
            authority if not profile_present else None
        )
        changed_at = None
        if isinstance(authority, dict) and isinstance(proof, dict) and _complete_identity(authority):
            try:
                identity_digest = account_digest(authority["organizationUuid"], authority["email"])
            except (KeyError, LaneError):
                identity_digest = ""
            if (
                token_digest
                and authority.get("digest") == identity_digest
                and authority.get("accessTokenDigest") == token_digest
                and proof.get("digest") == identity_digest
                and proof.get("accessTokenDigest") == token_digest
            ):
                dates = (
                    authority.get("credentialChangedAt"),
                    authority.get("accountIdentityChangedAt"),
                ) if isinstance(binding, dict) else (proof.get("at"),)
                valid_dates = [float(value) for value in dates
                               if isinstance(value, (int, float)) and math.isfinite(value)]
                if valid_dates and (not isinstance(binding, dict)
                                    or isinstance(binding.get("credentialChangedAt"), (int, float))):
                    changed_at = max(valid_dates)
        identity = "%s|%s" % (
            authority.get("organizationUuid"), authority.get("email")
        ) if changed_at is not None else ""
        ledger = ((state.get("probeLedger") or {}).get("claude") or {}).get(str(number)) or {}
        ledger_usage, ledger_observed_at = _direct_ledger_usage(state, number)
        if (
            changed_at is None
            or ledger_observed_at is None
            or ledger_observed_at <= changed_at
            or ledger.get("cache_identity") != hashlib.sha256(
                identity.strip().lower().encode("utf-8")
            ).hexdigest()
        ):
            ledger_usage, ledger_observed_at = None, None
        cached_observed_at = entry.get("observedAt") if isinstance(entry, dict) else None
        if (
            ledger_usage is not None
            and ledger_observed_at is not None
            and (
                not isinstance(cached_observed_at, (int, float))
                or ledger_observed_at > float(cached_observed_at)
            )
        ):
            entry = {
                **entry,
                "observedAt": ledger_observed_at,
                "usage": ledger_usage,
                "accessTokenDigest": token_digest,
                **{
                    key: value for key, value in metadata.items()
                    if key in ("email", "organizationUuid", "tier") and value
                },
            }
            entry.pop("lastError", None)
            cache[str(home)] = entry
            cache_changed = True
        record: Dict[str, Any] = {
            "number": number,
            "active": home == active,
            "usageStatus": str(entry.get("lastError") or "unknown"),
            "usageAgeSeconds": None,
            "launchEligibility": routing[str(home)],
        }
        if changed_at is not None:
            record["accessTokenDigest"] = token_digest
        for key in ("email", "organizationUuid", "tier"):
            value = metadata.get(key) or entry.get(key)
            if value:
                record[key] = value
        observed_at = entry.get("observedAt")
        usage = entry.get("usage")
        cache_identity_matches = (
            changed_at is not None
            and entry.get("organizationUuid") == authority.get("organizationUuid")
            and entry.get("email") == authority.get("email")
            and entry.get("accessTokenDigest", token_digest) == token_digest
        )
        if (cache_identity_matches and isinstance(observed_at, (int, float))
                and math.isfinite(observed_at) and changed_at < observed_at <= now
                and isinstance(usage, dict)):
            record["usageStatus"] = "ok"
            # Elapsed time since our successful local observation, never a
            # timestamp supplied by the provider. Keep the fractional boundary.
            record["usageAgeSeconds"] = max(0.0, now - float(observed_at))
            record["usage"] = usage
        accounts.append(record)
    if cache_changed:
        _write_cache(cache)
    return {
        "schemaVersion": 1,
        "activeAccountNumber": homes.index(active) + 1 if active else None,
        "launchRouting": {
            "readOnly": True,
            "requestedModel": None,
            "defaultModel": default_model,
            "effectiveModel": default_model,
        },
        "accounts": accounts,
    }


def resolve_target(raw: str, probe: bool = True) -> Path:
    homes = load_claude_homes()
    cache = _load_cache()

    def checked(home: Path, slot: int) -> Path:
        _, stale = _identity_with_source(home, slot, cache, probe)
        if stale:
            print("cswap: slot=%s identity=stale" % slot, file=sys.stderr)
        return home

    if raw.isdigit() and 1 <= int(raw) <= len(homes):
        home = homes[int(raw) - 1]
        return checked(home, int(raw))
    if raw.startswith("/"):
        home, _ = validate_claude_home(raw, homes)
        return checked(home, homes.index(home) + 1)
    matches = []
    for home in homes:
        _, payload = validate_claude_home(home, homes)
        email = _metadata(payload).get("email") or _cached_identity(cache.get(str(home))).get("email")
        if isinstance(email, str) and email.casefold() == raw.casefold(): matches.append(home)
    if len(matches) == 1:
        return checked(matches[0], homes.index(matches[0]) + 1)
    raise PointerError("target does not identify one configured Claude home")


def _finite_number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def _launch_explanation(explanation: Optional[Dict[str, Any]], **values: Any) -> None:
    """Populate the optional, credential-free cached-routing explanation."""
    if explanation is not None:
        explanation.update(values)


def _capacity_explanation(cap: Dict[str, Any], now: float) -> Dict[str, Any]:
    """Render capacity's already-accepted inputs without account proof material."""
    dimensions = []
    for name, value in (cap.get("dimensions") or {}).items():
        if not isinstance(value, (list, tuple)) or len(value) != 2:
            continue
        used, reset = value
        used = _finite_number(used)
        reset = _finite_number(reset)
        dimensions.append({
            "name": str(name),
            "headroomPct": None if used is None else 100.0 - used,
            "resetAt": reset,
            "resetInSeconds": None if reset is None else max(0.0, reset - now),
        })
    return {
        "weight": cap.get("weight"),
        "headroomPct": cap.get("headroom"),
        "resetHorizonSeconds": cap.get("harvestHorizonSeconds"),
        "resetBonus": cap.get("harvestBonus"),
        "dimensions": dimensions,
    }


def _identity_wall_latches(provider: Dict[str, Any], home: Path, digest: str,
                           now: float) -> List[Dict[str, Any]]:
    """Return active walls that still belong to this proven identity.

    A wall without a usable owner remains a fail-closed latch for its physical
    home.  A wall with a different verified owner does not follow a home after
    an exchange; the durable record instead continues to apply when that owner
    is bound at another configured home.
    """
    if "walled" not in provider:
        return []
    walls = provider.get("walled")
    if not isinstance(walls, dict):
        raise PointerError("invalid wall collection")
    relevant = []
    for wall_home, wall in walls.items():
        if not isinstance(wall, dict):
            if str(wall_home) == str(home):
                raise PointerError("invalid wall record")
            continue
        if not _active_latch(wall, now):
            continue
        owner = wall.get("accountDigest")
        if (isinstance(owner, str) and len(owner) == 64
                and all(char in "0123456789abcdef" for char in owner)):
            if owner == digest:
                relevant.append(wall)
        elif str(wall_home) == str(home):
            # There is no evidence that this physical wall belongs to another
            # identity, so it cannot admit the current occupant.
            relevant.append(wall)
    return relevant


def _old_identity_wall_companion(provider: Dict[str, Any], home: Path,
                                 digest: str, latch: Any, now: float) -> bool:
    """Whether a compact slot latch is exactly a departed owner's wall write."""
    walls = provider.get("walled")
    wall = walls.get(str(home)) if isinstance(walls, dict) else None
    if not isinstance(wall, dict) or not isinstance(latch, dict):
        return False
    owner = wall.get("accountDigest")
    if not (isinstance(owner, str) and len(owner) == 64
            and all(char in "0123456789abcdef" for char in owner)
            and owner != digest and _active_latch(wall, now)
            and latch.get("reason") == wall.get("reason") == "provider-wall"):
        return False
    wall_observed = _finite_number(wall.get("observedAt"))
    latch_observed = _finite_number(latch.get("observedAt"))
    if (wall_observed is None or latch_observed is None
            or not 0 < wall_observed <= now or wall_observed != latch_observed):
        return False
    wall_reset = wall.get("resetAt")
    latch_reset = latch.get("resetAt")
    if wall_reset is None or latch_reset is None:
        return wall_reset is None and latch_reset is None
    finite_wall_reset = _finite_number(wall_reset)
    finite_latch_reset = _finite_number(latch_reset)
    return (finite_wall_reset is not None and finite_latch_reset is not None
            and finite_wall_reset == finite_latch_reset)


def _identity_exhausted_latches(provider: Dict[str, Any], home: Path,
                                slot: str, digest: str, now: float) -> List[Dict[str, Any]]:
    """Return only compact latches proven to belong to this account."""
    if "exhausted" not in provider:
        return []
    exhausted = provider.get("exhausted")
    if not isinstance(exhausted, dict):
        raise PointerError("invalid exhaustion collection")
    relevant = []
    for key in (slot, digest):
        latch = exhausted.get(key)
        if latch is None:
            continue
        if not isinstance(latch, dict):
            raise PointerError("invalid exhaustion record")
        if key == slot:
            owner = str(latch.get("accountDigest") or "")
            anchor_home = str(latch.get("home") or "")
            if not owner and not anchor_home:
                # Legacy compact mirrors have no identity of their own. An
                # exact wall write can supply it; a naked number cannot.
                walls = provider.get("walled")
                matches = [
                    (str(wall_home), wall) for wall_home, wall in
                    (walls.items() if isinstance(walls, dict) else ())
                    if isinstance(wall, dict)
                    and str(wall.get("accountId") or "") == slot
                    and wall.get("reason") == latch.get("reason") == "provider-wall"
                    and wall.get("observedAt") == latch.get("observedAt")
                    and wall.get("resetAt") == latch.get("resetAt")
                ]
                if len(matches) != 1:
                    continue
                anchor_home, wall = matches[0]
                owner = str(wall.get("accountDigest") or "")
            if (owner and owner != digest) or (anchor_home and anchor_home != str(home) and not owner):
                continue
        if _active_latch(latch, now) and not (
            key == slot and _old_identity_wall_companion(
                provider, home, digest, latch, now,
            )
        ):
            relevant.append(latch)
    return relevant


def _confirmed_fable_only_wall(walls: Iterable[Dict[str, Any]], slot: str,
                               digest: str, now: float,
                               requested_model: Optional[str],
                               exhausted_latches: Iterable[Dict[str, Any]] = ()) -> bool:
    """Whether a current durable wall is positively scoped to Fable alone.

    The compact ``exhausted`` latch intentionally carries no model identity.
    It is therefore universal unless every active wall owned by this identity
    corroborates a still-current Fable kind and the current account slot (and
    digest, when retained by the writer). This is not a banner/model-text guess.
    """
    if model_key(requested_model) not in ("opus", "sonnet", "haiku"):
        return False
    walls = list(walls)
    if not walls:
        return False
    for wall in walls:
        if (claude_wall_kind(wall.get("wallKind")) != "fable"
                or str(wall.get("accountId") or "") != slot
                or wall.get("accountDigest") not in (None, "", digest)
                or not _active_latch(wall, now)):
            return False
    # The companion compact latch is safe to relax only when it is the exact
    # provider-wall write for this durable wall.  A global quota latch can
    # coexist with a Fable banner and must continue to block every model.
    for exhausted_latch in exhausted_latches:
        if not _active_latch(exhausted_latch, now):
            continue
        if exhausted_latch.get("reason") != "provider-wall":
            return False
        if not any(
            _finite_number(exhausted_latch.get("observedAt"))
            == _finite_number(wall.get("observedAt"))
            for wall in walls
        ):
            return False
    return True


def _active_latch(latch: Any, now: float) -> bool:
    """A missing deadline remains an active, fail-closed provider latch."""
    if not isinstance(latch, dict):
        return False
    reset = _finite_number(latch.get("resetAt"))
    return reset is None or reset > now


def _launch_weight(home: Path, homes: Tuple[Path, ...], state: Dict[str, Any],
                   now: float, *, allow_stale: bool = False,
                   runtime_config: Optional[Dict[str, Any]] = None,
                   require_capacity: bool = True,
                   requested_model: Optional[str] = None,
                   explanation: Optional[Dict[str, Any]] = None) -> Optional[Tuple[str, float]]:
    """Use only current-token, current-account daemon evidence; never probe."""
    if model_key(requested_model) not in ("fable", "opus", "sonnet", "haiku"):
        requested_model = None
    runtime_config = runtime_config if runtime_config is not None else _runtime_config()
    default_model = "Fable"
    model = requested_model or default_model
    _launch_explanation(
        explanation,
        requestedModel=requested_model,
        defaultModel=default_model,
        effectiveModel=model,
        eligible=False,
        exclusionReason=None,
        weight=None,
    )

    def excluded(reason: str) -> Optional[Tuple[str, float]]:
        _launch_explanation(explanation, eligible=False, exclusionReason=reason)
        return None

    if _stale_slot_homes(state, homes):
        return excluded("stale-homes-roster")

    try:
        _, credential = validate_claude_home(home, homes)
        oauth = credential.get("claudeAiOauth") or {}
        token = oauth.get("accessToken")
        if not isinstance(token, str) or not token or _token_is_expired(oauth.get("expiresAt"), now):
            return excluded("missing-or-expired-access-token")
        slot = str(homes.index(home) + 1)
        bindings = state.get("claudeLaneBindings") or {}
        binding_present = isinstance(bindings, dict) and str(home) in bindings
        binding = bindings.get(str(home)) if binding_present else None
        binding = binding if isinstance(binding, dict) else {}
        token_digest = hashlib.sha256(token.encode()).hexdigest()
        profiles = state.get("claudeLaneVerifiedProfiles") or {}
        profile = profiles.get(slot) if isinstance(profiles, dict) else None
        profile = profile if isinstance(profile, dict) else {}
        # Shadow mode deliberately does not create lane bindings.  An absent
        # binding may therefore use the provider profile only when that
        # profile proves the credential currently in this physical home.  A
        # present binding remains the account authority; a profile cannot
        # silently replace a stale or unrelated binding.
        identity_proof = binding if binding_present else profile
        digest = identity_proof.get("digest")
        proof = binding if binding.get("accessTokenDigest") else profile
        if (config_root() / "allocation-authority.json").exists():
            from forge_execution import load, blocked
            if blocked(load(config_root()), digest):
                if require_capacity:
                    return excluded("allocation-blocked")
                return str(digest), 0.0
        if (not digest or not _complete_identity(identity_proof)
                or proof.get("accessTokenDigest") != token_digest
                or proof.get("digest") != digest):
            return excluded("stale-identity")
        identity = "%s|%s" % (
            identity_proof.get("organizationUuid", ""),
            identity_proof.get("email", ""),
        )
        expected = hashlib.sha256(identity.strip().lower().encode()).hexdigest()
        entry = ((state.get("probeLedger") or {}).get("claude") or {}).get(slot) or {}
        if entry.get("cache_identity") != expected:
            return excluded("stale-identity")
        provider = (state.get("providers") or {}).get("claude") or {}
        dead = (provider.get("auth_dead_accounts") or {}).get("claude") or {}
        if dead.get(slot) or dead.get(digest) or (state.get("claudeLaneAuthDead") or {}).get(digest):
            if require_capacity:
                return excluded("authentication-failure")
            return str(digest), 0.0
        if (state.get("claudeLaneDrainedHomes") or {}).get(str(home)):
            if require_capacity:
                return excluded("drained-home")
            return str(digest), 0.0
        wall_latches = _identity_wall_latches(provider, home, str(digest), now)
        exhausted_latches = _identity_exhausted_latches(
            provider, home, slot, str(digest), now,
        )
        fable_only_wall = _confirmed_fable_only_wall(
            wall_latches, slot, str(digest), now, requested_model,
            exhausted_latches,
        )
        # A persisted wall is itself an admission latch.  The companion compact
        # exhausted latch has no kind, so a non-Fable launch can pass it only
        # when every live wall owned by this identity positively proves it was
        # Fable-only. Missing kind, expired/mismatched corroboration,
        # provider/global walls, and authentication failures stay fail-closed.
        if ((wall_latches or exhausted_latches)
                and not fable_only_wall):
            if require_capacity:
                return excluded("exhausted")
            return str(digest), 0.0
        usage, observed = _direct_ledger_usage(state, int(slot), allow_stale=allow_stale)
        if usage is None or observed is None or not math.isfinite(observed) or observed > now:
            return excluded("missing-usage-evidence")
        freshness = _observation_freshness_seconds(runtime_config)
        _launch_explanation(
            explanation,
            observationAgeSeconds=max(0.0, now - observed),
            observationFreshnessSeconds=freshness,
            observationFresh=now - observed <= freshness,
        )
        if not allow_stale and now - observed > freshness:
            return excluded("stale-observation")
        changed = _finite_number(binding.get("credentialChangedAt"))
        if changed is not None and observed < changed:
            return excluded("credential-change-unobserved")
        # An explicit denial without a known expired reset is still a wall.
        if entry.get("probe_allowed") is False and not (allow_stale and entry.get("direct_reason") == "429"):
            resets = [_finite_number(w.get("resets_at", w.get("resetsAt")))
                      for w in entry.get("windows", []) if isinstance(w, dict)
                      and (w.get("used_percent", w.get("usedPercent", 0)) or 0) >= 100]
            if not resets or any(reset is None or reset > now for reset in resets):
                if require_capacity:
                    return excluded("probe-denied")
                return str(digest), 0.0
        cap = capacity(usage_windows(usage), observed, now,
                       model=model, freshness=(max(0., now - observed) if allow_stale else freshness),
                       require_model_quota=(requested_model is None
                                            or model_key(model) == "fable"),
                       harvest_horizon_seconds=_claude_harvest_horizon_seconds(runtime_config))
        # The degraded fallback needs to distinguish absent/untrusted evidence
        # from current, token-bound evidence that proves this home cannot serve
        # the requested model.  It never treats the latter as capacity.
        if cap:
            _launch_explanation(
                explanation,
                eligible=True,
                exclusionReason=None,
                **_capacity_explanation(cap, now),
            )
            return str(digest), cap["weight"]
        if not require_capacity:
            for row in usage_windows(usage):
                name = str(row.get("name", "")).casefold()
                applicable = name in ("fivehour", "sevenday")
                if name.startswith("scoped:"):
                    applicable = model_key(name.split(":", 1)[1]) == model_key(model)
                if not applicable:
                    continue
                used = _finite_number(row.get("used_percent", row.get("pct")))
                reset = timestamp(row.get("resets_at", row.get("resetsAt")))
                if used is not None and used >= 100 and (reset is None or reset > now):
                    return str(digest), 0.0
        exhausted_dimension = False
        for row in usage_windows(usage):
            name = str(row.get("name") or "").casefold()
            if name.startswith("scoped:") and model_key(name.split(":", 1)[1]) != model_key(model):
                continue
            if name not in ("fivehour", "sevenday") and not name.startswith("scoped:"):
                continue
            used = _finite_number(row.get("used_percent", row.get("pct")))
            reset = timestamp(row.get("resets_at", row.get("resetsAt")))
            if used is not None and used >= 100 and (reset is None or reset > now):
                exhausted_dimension = True
                break
        return excluded("exhausted" if exhausted_dimension else "incomplete-capacity")
    except (PointerError, OSError, ValueError, TypeError, AttributeError, OverflowError):
        return excluded("invalid-credential-or-state")


def _cached_launch_routing(homes: Tuple[Path, ...], state: Dict[str, Any],
                           now: float) -> Dict[str, Dict[str, Any]]:
    """Explain the selector's current cached decision inputs without selecting.

    This deliberately does not acquire ``claude-selection.lock`` or read/write
    its credits.  It has no predicted winner: smooth weighted round robin is
    only advanced by an actual launch selection.
    """
    runtime_config = _runtime_config()
    claude = runtime_config.get("claude") or {}
    claude = claude if isinstance(claude, dict) else {"lanes": "invalid"}
    raw_lanes = claude.get("lanes")
    mode = str(claude.get("laneMode") or "shadow").lower()
    default_model = "Fable"

    def unavailable(reason: str) -> Dict[str, Any]:
        return {
            "requestedModel": None,
            "defaultModel": default_model,
            "effectiveModel": default_model,
            "eligible": False,
            "exclusionReason": reason,
            "weight": None,
        }

    if mode not in ("shadow", "enforce"):
        return {str(home): unavailable("invalid-lane-configuration") for home in homes}
    if raw_lanes in (None, []):
        return {str(home): unavailable("lane-dispatch-disabled") for home in homes}
    if not isinstance(raw_lanes, list):
        return {str(home): unavailable("invalid-lane-configuration") for home in homes}
    lanes: List[Path] = []
    for value in raw_lanes:
        home = Path(value).expanduser() if isinstance(value, str) else None
        if (home is None or not home.is_absolute() or home not in homes or home in lanes):
            return {str(item): unavailable("invalid-lane-configuration") for item in homes}
        lanes.append(home)
    if (config_root() / "claude-lane-journal.json").exists():
        return {str(home): unavailable("handoff-recovery-pending") for home in homes}

    routing: Dict[str, Dict[str, Any]] = {}
    identities = set()
    for home in lanes + [item for item in homes if item not in lanes]:
        if home not in lanes:
            routing[str(home)] = unavailable("not-configured-lane")
            continue
        explanation: Dict[str, Any] = {}
        result = _launch_weight(
            home, homes, state, now, runtime_config=runtime_config,
            explanation=explanation,
        )
        if result is not None:
            digest, _ = result
            if digest in identities:
                # This is the same physical-identity de-duplication that the
                # selector applies before it advances smooth-round-robin state.
                explanation.update(eligible=False, exclusionReason="duplicate-identity", weight=None)
            else:
                identities.add(digest)
        routing[str(home)] = explanation
    return routing


def _legacy_launch_fallback(reason: str, lanes: Iterable[Path] = (),
                            homes: Tuple[Path, ...] = (),
                            state: Optional[Dict[str, Any]] = None,
                            requested_model: Optional[str] = None,
                            excluded: Iterable[Path] = ()) -> Path:
    # Rotation focus is not a launch preference. Retained observations can
    # guide degraded dispatch without admitting them to fresh weighted dispatch.
    now = time.time()
    runtime_config = _runtime_config()
    resume_session_id = _LAUNCH_RESUME_SESSION_ID
    interactive_resume = resume_session_id is not None and not _LAUNCH_HEADLESS
    excluded = set(excluded)
    lanes = tuple(lane for lane in lanes if lane not in excluded)
    focus: Optional[Path] = None
    if interactive_resume:
        try:
            candidate_focus = read_active_pointer(allow_bootstrap=True)
            if (candidate_focus not in excluded
                    and _interactive_resume_home_ready(candidate_focus, resume_session_id)):
                focus = candidate_focus
        except (PointerError, OSError):
            pass
    candidates = []
    if state is not None:
        ranked = (focus,) + tuple(lane for lane in lanes if lane != focus) if focus else lanes
        for lane in ranked:
            if interactive_resume and not _interactive_resume_home_ready(lane, resume_session_id):
                continue
            result = _launch_weight(lane, homes, state, now, allow_stale=True,
                                    runtime_config=runtime_config, requested_model=requested_model)
            if result is not None:
                candidates.append((lane, result[1], lane == focus))
    best = max(candidates, key=lambda row: (row[1], row[2])) if candidates else None
    if best is not None:
        home = best[0]
        if not interactive_resume:
            try:
                focus = read_active_pointer()
                focus_weight = (None if focus in excluded else _launch_weight(
                    focus, homes, state, now, allow_stale=True,
                    runtime_config=runtime_config, requested_model=requested_model,
                ))
                if focus_weight is not None and focus_weight[1] >= best[1]:
                    home = focus
            except (PointerError, OSError):
                pass
    else:
        home = focus if focus is not None else read_active_pointer(allow_bootstrap=True)
        if home in excluded:
            raise PointerError("no eligible Claude lane outside excluded homes")
        # Keep the legacy pointer for missing, stale, or otherwise untrusted
        # state.  Do not, however, knowingly launch on it when current,
        # token-bound evidence proves it has no complete requested-model quota.
        # A retained healthy lane above always wins before this branch.
        verified = (None if state is None or home not in homes else _launch_weight(
            home, homes, state, now, allow_stale=True,
            runtime_config=runtime_config,
            require_capacity=False, requested_model=requested_model))
        if verified is not None and verified[1] == 0.0:
            raise PointerError("no eligible Claude lane")
    if interactive_resume and not _interactive_resume_home_ready(home, resume_session_id):
        raise PointerError("no interactive-ready eligible Claude lane for resume")
    print("subswitch claude: launch fallback reason=%s" % reason, file=sys.stderr)
    return home


def inherited_home_eligibility(home: Path, requested_model: Optional[str]) -> Tuple[Optional[bool], str]:
    """Classify a configured inherited home using only current selector evidence."""
    try:
        if (config_root() / "claude-lane-journal.json").exists():
            return None, "handoff-recovery-pending"
        config = _runtime_config()
        lanes = (config.get("claude") or {}).get("lanes")
        homes = load_claude_homes(allow_unavailable=True)
        if (not isinstance(lanes, list)
                or home not in {Path(lane).expanduser().resolve() for lane in lanes}
                or home not in homes):
            return None, "unconfigured-home"
        state = json.loads((config_root() / "state.json").read_text())
        if not isinstance(state, dict):
            return None, "invalid-state"
        explanation: Dict[str, Any] = {}
        result = _launch_weight(home, homes, state, time.time(),
                                runtime_config=config, requested_model=requested_model,
                                explanation=explanation)
        if result is not None:
            return True, "eligible"
        reason = str(explanation.get("exclusionReason") or "unknown")
        if reason in ("exhausted", "probe-denied", "drained-home",
                      "authentication-failure", "allocation-blocked"):
            return False, reason
        return None, reason
    except (OSError, ValueError, TypeError, PointerError):
        return None, "evidence-unavailable"


def select_launch_home(requested_model: Optional[str] = None,
                       exclude: Iterable[Path] = ()) -> Path:
    """Smooth weighted round robin over healthy lanes, serialized across shims.

    The daemon owns observations and credentials. This separate, short lock
    protects only dispatch credits and never acquires the daemon control lock.
    Empty lanes and pending handoffs preserve the legacy pointer contract.
    Both shadow and enforce distribute only new processes across verified,
    usable lanes; shadow never changes an existing process or credentials.
    Without fresh evidence, prefer healthier retained observations.
    """
    requested_model = requested_model if requested_model is not None else _LAUNCH_REQUESTED_MODEL
    excluded = {Path(home).expanduser().resolve() for home in exclude}
    config = _runtime_config().get("claude") or {}
    raw = config.get("lanes")
    mode = str(config.get("laneMode") or "shadow").lower()
    if mode not in ("shadow", "enforce"):
        raise PointerError("claude.laneMode must be shadow or enforce")
    if raw in (None, []):
        home = read_active_pointer(allow_bootstrap=True)
        if home in excluded:
            raise PointerError("no eligible Claude lane outside excluded homes")
        if (_LAUNCH_RESUME_SESSION_ID is not None and not _LAUNCH_HEADLESS
                and not _interactive_resume_home_ready(home, _LAUNCH_RESUME_SESSION_ID)):
            raise PointerError("no interactive-ready eligible Claude lane for resume")
        return home
    if not isinstance(raw, list):
        raise PointerError("claude.lanes must be a list")
    homes = load_claude_homes(allow_unavailable=True)
    lanes = []
    for value in raw:
        # A missing/broken lane degrades independently; it cannot take peers down.
        if not isinstance(value, str) or not Path(value).expanduser().is_absolute():
            raise PointerError("invalid Claude lane home")
        home = Path(value).expanduser()
        if home not in homes or home in lanes:
            raise PointerError("Claude lanes must be distinct configured homes")
        lanes.append(home)
    root = config_root()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(root / "claude-selection.lock", flags, 0o600)
    with os.fdopen(descriptor, "r+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)

        def fallback(reason: str, fallback_lanes: Iterable[Path] = (),
                     fallback_homes: Tuple[Path, ...] = (),
                     fallback_state: Optional[Dict[str, Any]] = None) -> Path:
            home = _legacy_launch_fallback(
                reason, fallback_lanes, fallback_homes, fallback_state,
                requested_model, excluded,
            )
            if home in excluded:
                raise PointerError("no eligible Claude lane outside excluded homes")
            if (_LAUNCH_RESUME_SESSION_ID is not None and not _LAUNCH_HEADLESS
                    and not _interactive_resume_home_ready(home, _LAUNCH_RESUME_SESSION_ID)):
                raise PointerError("no interactive-ready eligible Claude lane for resume")
            return home

        if (root / "claude-lane-journal.json").exists():
            return fallback("handoff-recovery-pending")
        try:
            state = json.loads((root / "state.json").read_text())
            if not isinstance(state, dict):
                raise ValueError("state must be an object")
        except (OSError, ValueError):
            return fallback("usage-state-unavailable")
        now = time.time()
        candidates = []
        seen = set()
        for home in lanes:
            if home in excluded:
                continue
            result = _launch_weight(home, homes, state, now, requested_model=requested_model)
            if (result is not None and _LAUNCH_RESUME_SESSION_ID is not None and not _LAUNCH_HEADLESS
                    and not _interactive_resume_home_ready(home, _LAUNCH_RESUME_SESSION_ID)):
                continue
            if result is not None and result[0] not in seen:
                seen.add(result[0])
                candidates.append((home, *result))
        if not candidates:
            return fallback("no-eligible-lane", lanes, homes, state)
        path = root / "claude-selection.json"
        try:
            previous = json.loads(path.read_text())
        except (OSError, ValueError):
            previous = {}
        if not isinstance(previous, dict):
            previous = {}
        total = sum(weight for _, _, weight in candidates)
        credits = {}
        for home, digest, weight in candidates:
            key = str(home) + "|" + digest
            credit = _finite_number(previous.get(key)) or 0.0
            credits[key] = max(-total, min(total, credit)) + weight
        selected = max(candidates, key=lambda row: credits[str(row[0]) + "|" + row[1]])
        credits[str(selected[0]) + "|" + selected[1]] -= total
        # Atomic replacement prevents a crashed writer leaving truncated credits.
        fd, temporary = tempfile.mkstemp(prefix=".claude-selection.", dir=root)
        try:
            with os.fdopen(fd, "w") as handle:
                json.dump(credits, handle, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        return selected[0]


def command_select(arguments: List[str] = ()) -> int:
    parser = argparse.ArgumentParser(prog="claude_pointer.py select")
    parser.add_argument("--model")
    parser.add_argument("--exclude", action="append", default=[])
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(arguments)
    requested_model = _requested_launch_model(["--model", args.model]) if args.model else None
    try:
        if args.model and requested_model is None:
            raise PointerError("unsupported requested Claude model")
        home = select_launch_home(requested_model=requested_model, exclude=args.exclude)
        if args.json:
            state = json.loads((config_root() / "state.json").read_text())
            result = _launch_weight(home, load_claude_homes(allow_unavailable=True),
                                    state, time.time(), allow_stale=True,
                                    requested_model=requested_model)
            if result is None:
                raise PointerError("selected Claude lane has no verified account identity")
            print(json.dumps({"home": str(home), "accountDigest": result[0],
                              "model": requested_model}, separators=(",", ":"), sort_keys=True))
        else:
            print(home)
    except (PointerError, OSError, ValueError, TypeError) as exc:
        print("subswitch claude: %s" % exc, file=sys.stderr); return 1
    return 0


def command_cswap(arguments: List[str]) -> int:
    parser = argparse.ArgumentParser(prog="cswap")
    subcommands = parser.add_subparsers(dest="command", required=True)
    for name in ("list", "status", "roster"):
        item = subcommands.add_parser(name); item.add_argument("--json", action="store_true", required=True)
    switch = subcommands.add_parser("switch"); switch.add_argument("target"); switch.add_argument("--json", action="store_true", required=True)
    # The daemon passes this from inside its own control lock: write the
    # pointer and render the CACHED roster, with no probe and no control call.
    switch.add_argument("--no-probe", action="store_true")
    args = parser.parse_args(arguments)
    try:
        if args.command == "roster": result = render_cached_cswap_json()
        elif args.command in ("list", "status"): result = render_cswap_json()
        else:
            atomic_write_active_pointer(
                resolve_target(args.target, probe=not args.no_probe)
            )
            result = (
                render_cached_cswap_json() if args.no_probe
                else render_cswap_json()
            )
        print(json.dumps(result, separators=(",", ":"), sort_keys=True))
    except PointerError as exc:
        print("cswap: %s" % exc, file=sys.stderr); return 1
    return 0


def main() -> int:
    if len(sys.argv) >= 3 and sys.argv[1] == "launch":
        import forge_execution
        import subswitchd
        try:
            with _launch_model_context(_requested_launch_model(sys.argv[3:]), sys.argv[3:]):
                forge_execution.launch(subswitchd, sys.modules[__name__], sys.argv[2], sys.argv[3:])
            return 0
        except (PointerError, OSError, ValueError, TypeError, KeyError) as exc:
            print("subswitch claude: %s" % exc, file=sys.stderr)
            return 1
    return command_select(sys.argv[2:]) if len(sys.argv) >= 2 and sys.argv[1] == "select" else command_cswap(sys.argv[1:])


if __name__ == "__main__": raise SystemExit(main())
