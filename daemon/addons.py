"""Versioned, optional operator extension for host-specific integrations.

The configured directory is trusted code, so it must be an absolute path.
No extension is loaded from the working directory or a search path.
"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
from types import ModuleType

API_VERSION = 1
HOOKS = frozenset({"notify", "session_policy", "browser_profiles", "remote_host", "paths"})
_cache: dict[str, dict] = {}


def load(config: dict) -> dict:
    settings = config.get("addons") or {}
    if not isinstance(settings, dict):
        raise ValueError("addons must be an object")
    path = settings.get("path") or os.environ.get("SUBSWITCH_ADDON_PATH")
    if path is None:
        return {}
    if not isinstance(path, str) or not path or not Path(path).is_absolute():
        raise ValueError("addons.path must be an absolute directory")
    entry = Path(path) / "addon.py"
    if not entry.is_file():
        raise FileNotFoundError("configured add-on is missing: %s" % entry)
    if path in _cache:
        return _cache[path]
    spec = importlib.util.spec_from_file_location("subswitch_operator_addon", entry)
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load configured add-on: %s" % entry)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if getattr(module, "API_VERSION", None) != API_VERSION:
        raise ValueError("add-on API_VERSION must be %d" % API_VERSION)
    if not callable(getattr(module, "register", None)):
        raise ValueError("add-on must define register()")
    hooks = module.register()
    if not isinstance(hooks, dict) or set(hooks) - HOOKS:
        raise ValueError("add-on register() returned invalid hooks")
    for name, value in hooks.items():
        if not isinstance(value, dict):
            raise ValueError("add-on hook %s must be an object" % name)
    _cache[path] = hooks
    return hooks


def current() -> dict:
    root = Path(os.environ.get("SUBSWITCH_CONFIG_HOME", "~/.config/subswitch")).expanduser()
    config_file = root / "config.json"
    if not config_file.exists():
        return load({})
    config = json.loads(config_file.read_text(encoding="utf-8"))
    if not isinstance(config, dict):
        raise ValueError("subswitch config must be an object")
    return load(config)


def hook(name: str) -> dict:
    return current().get(name, {})


def session_is_customer(name: str) -> bool:
    prefixes = hook("session_policy").get("customer_prefixes", ())
    return bool(prefixes and name.startswith(tuple(prefixes)))


def handoff_suffix(name: str) -> str:
    return str(hook("session_policy").get("customer_handoff", "")) if session_is_customer(name) else ""


if __name__ == "__main__":
    import sys
    if len(sys.argv) != 3 or sys.argv[1] not in HOOKS:
        raise SystemExit("usage: addons.py HOOK KEY")
    value = hook(sys.argv[1]).get(sys.argv[2], "")
    if not isinstance(value, str):
        raise SystemExit("add-on value must be text")
    print(value)
