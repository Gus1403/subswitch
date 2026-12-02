#!/usr/bin/env python3
"""Live, credential-read-only forced-95 rotation drill for Claude or Codex."""
from __future__ import annotations

import argparse
import dataclasses
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, Iterable, Tuple

REPO_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR / "daemon"))
sys.path.insert(0, str(REPO_DIR / "bin"))

import policy  # noqa: E402
import subswitchd  # noqa: E402


def _safe_windows(account: policy.AccountSnapshot) -> list[Dict[str, Any]]:
    return [
        {"name": item.name, "kind": item.kind.value, "usedPercent": item.used_percent}
        for item in account.windows
    ]


def _force_boundary(snapshot: policy.ProviderSnapshot) -> policy.ProviderSnapshot:
    """Replace exactly one active universal window with 95.0 at policy input."""
    accounts = []
    replaced = False
    for account in snapshot.accounts:
        if account.account_id != snapshot.active_account_id:
            accounts.append(account)
            continue
        windows = []
        preferred = next(
            (item for item in account.windows if item.kind is policy.WindowKind.FIVE_HOUR),
            None,
        )
        if preferred is None:
            preferred = next(
                (item for item in account.windows if item.kind is policy.WindowKind.WEEKLY
                 and not item.name.startswith("scoped:")),
                None,
            )
        if preferred is None:
            raise RuntimeError("active account has no universal policy window")
        for item in account.windows:
            if item is preferred:
                windows.append(dataclasses.replace(item, used_percent=95.0))
                replaced = True
            else:
                windows.append(item)
        accounts.append(dataclasses.replace(account, windows=tuple(windows)))
    if not replaced:
        raise RuntimeError("active account is absent from live quota snapshot")
    return dataclasses.replace(snapshot, accounts=tuple(accounts))


def _account(snapshot: policy.ProviderSnapshot, identifier: str) -> policy.AccountSnapshot:
    for account in snapshot.accounts:
        if account.account_id == identifier:
            return account
    raise RuntimeError("policy selected an account absent from the live snapshot")


def _switch_decision(
    snapshot: policy.ProviderSnapshot, config: Dict[str, Any], now: float
) -> policy.SwitchDecision:
    result = policy.evaluate(
        _force_boundary(snapshot), policy.PolicyState(), subswitchd.policy_config(config), now
    )
    decisions = [item for item in result.decisions if isinstance(item, policy.SwitchDecision)]
    if len(decisions) != 1:
        raise RuntimeError("forced 95.0 policy input did not yield exactly one SwitchDecision")
    return decisions[0]


def _write_inspector(path: Path) -> None:
    path.write_text(
        """#!/usr/bin/env python3
import base64, json, os, stat, sys
from pathlib import Path
provider = os.environ['SUBSWITCH_DRILL_PROVIDER']
if provider == 'claude':
    sys.path.insert(0, os.environ['SUBSWITCH_REPO_BIN'])
    import claude_pointer
    home = Path(os.environ['CLAUDE_CONFIG_DIR'])
    payload = claude_pointer._open_credentials(home)
    metadata = claude_pointer._metadata(payload)
    token = metadata.pop('accessToken', None)
    metadata.pop('expiresAt', None)
    if token and (not metadata.get('email') or not metadata.get('organizationUuid')):
        profile = claude_pointer._profile_identity(token)
        for key, value in profile.items():
            if value and not metadata.get(key): metadata[key] = value
    identity = {key: value for key, value in metadata.items() if value}
else:
    home = Path(os.environ['CODEX_HOME'])
    fd = os.open(home / 'auth.json', os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
        os.close(fd); raise SystemExit('unsafe Codex credential file')
    with os.fdopen(fd, 'r', encoding='utf-8') as source: payload = json.load(source)
    tokens = payload.get('tokens') or {}
    account_id = tokens.get('account_id')
    email = None
    parts = str(tokens.get('id_token') or '').split('.')
    if len(parts) == 3:
        try:
            body = parts[1] + '=' * (-len(parts[1]) % 4)
            claims = json.loads(base64.urlsafe_b64decode(body))
            email = claims.get('email')
            account_id = account_id or (claims.get('https://api.openai.com/auth') or {}).get('chatgpt_account_id')
        except Exception: pass
    identity = {'accountId': account_id, 'email': email}
print(json.dumps({'home': str(home.resolve()), 'identity': {k:v for k,v in identity.items() if v}}, sort_keys=True))
""",
        encoding="utf-8",
    )
    path.chmod(0o700)


def _inspect_through_shim(provider: str) -> Dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="subswitch-forced-95-") as directory:
        inspector = Path(directory) / "inspect-selected-home"
        _write_inspector(inspector)
        environment = os.environ.copy()
        environment["SUBSWITCH_DRILL_PROVIDER"] = provider
        environment["SUBSWITCH_REPO_BIN"] = str(REPO_DIR / "bin")
        environment["SUBSWITCH_PROBE"] = "1"
        if provider == "claude":
            environment.pop("CLAUDE_CONFIG_DIR", None)
            environment.pop("ANTHROPIC_API_KEY", None)
            environment.pop("ANTHROPIC_AUTH_TOKEN", None)
            environment["SUBSWITCH_REAL_CLAUDE"] = str(inspector)
        else:
            environment.pop("CODEX_HOME", None)
            environment["SUBSWITCH_REAL_CODEX"] = str(inspector)
        completed = subprocess.run(
            [str(REPO_DIR / "bin" / provider), "--subswitch-inspect"],
            check=True,
            text=True,
            capture_output=True,
            env=environment,
        )
        return json.loads(completed.stdout)


def _claude_identity(slot: str) -> Tuple[str, Dict[str, Any]]:
    import claude_pointer

    homes = claude_pointer.load_claude_homes()
    number = int(slot)
    identity = {
        key: value for key, value in claude_pointer.read_claude_identity(homes[number - 1]).items()
        if value
    }
    return str(homes[number - 1]), identity


def _codex_identity(home: str) -> Tuple[str, Dict[str, Any]]:
    return str(Path(home).resolve()), subswitchd.codex_home_identity(home) or {}


def _identity(provider: str, identifier: str) -> Tuple[str, Dict[str, Any]]:
    return _claude_identity(identifier) if provider == "claude" else _codex_identity(identifier)


def _matching_identity(expected: Dict[str, Any], observed: Dict[str, Any]) -> bool:
    keys = set(expected).intersection(observed)
    return bool(keys) and all(str(expected[key]) == str(observed[key]) for key in keys)


def run(provider: str) -> Dict[str, Any]:
    os.environ["PATH"] = str(REPO_DIR / "bin") + os.pathsep + os.environ.get("PATH", "")
    config = subswitchd.ensure_config()
    provider_config = dict(config[provider])
    provider_config["_notifyEnabled"] = False
    now = time.time()
    log = subswitchd.Log(Path(tempfile.gettempdir()) / "subswitch-forced-95.log")
    state = subswitchd.default_state()
    if provider == "claude":
        snapshot = subswitchd.collect_claude(provider_config, now, log, state)
    else:
        snapshot = subswitchd.collect_codex(provider_config, state, now, log)
    if not snapshot.active_account_id:
        raise RuntimeError("live collector did not report an active account")
    decision = _switch_decision(snapshot, provider_config, now)
    original = snapshot.active_account_id
    target = decision.to_account_id
    original_home, original_identity = _identity(provider, original)
    target_home, target_identity = _identity(provider, target)
    if not target_identity:
        raise RuntimeError("target identity is unavailable")

    switched = False
    restored = False
    try:
        switched = subswitchd.execute_switch(decision, True, log)
        if not switched:
            raise RuntimeError("normal switch executor refused the forced drill")
        selected = _inspect_through_shim(provider)
        if selected.get("home") != target_home:
            raise RuntimeError("new shim process did not select the target home")
        if not _matching_identity(target_identity, selected.get("identity") or {}):
            raise RuntimeError("new shim process did not prove the target identity")
    finally:
        if switched:
            restore = policy.SwitchDecision(provider, "forced-95 drill restore", target, original, True)
            restored = subswitchd.execute_switch(restore, True, log)
    if not restored:
        raise RuntimeError("original pointer was not restored through the normal executor")
    restored_home, restored_identity = _identity(provider, original)
    if restored_home != original_home or not _matching_identity(original_identity, restored_identity):
        raise RuntimeError("restored pointer identity does not match the original")

    return {
        "provider": provider,
        "forcedPolicyValue": 95.0,
        "decisionType": "SwitchDecision",
        "decisionReason": decision.reason,
        "original": {"account": original, "home": original_home, "identity": original_identity,
                     "realUsage": _safe_windows(_account(snapshot, original))},
        "target": {"account": target, "home": target_home, "identity": target_identity,
                   "realUsage": _safe_windows(_account(snapshot, target))},
        "shimProof": selected,
        "restored": True,
    }


def main(arguments: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("provider", choices=("claude", "codex"))
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(arguments)
    try:
        result = run(args.provider)
    except Exception as error:  # noqa: BLE001 - a drill must fail with one safe diagnostic
        print("forced-95 drill failed: %s" % error, file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2 if args.json else None, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
