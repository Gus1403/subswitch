"""Synthetic operator adapters for public integration tests.

These mocks exercise the same hook boundaries with invented names. The private
operator add-on is tested independently and does not change public fixtures.
"""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "daemon"))
import addons

_actual_hook = addons.hook


def _profile_routes(email, provider):
    preferred = (("example.com", "Profile 1") if email.casefold().endswith("@example.com")
                 else ("Project Prod Verify 2026-08-14", "Profile 2"))
    other = (("Project Prod Verify 2026-08-14", "Profile 2") if preferred[1] == "Profile 1"
             else ("example.com", "Profile 1"))
    return (preferred,) if provider == "codex" else (preferred, other)


def _fixture_hook(name):
    if name == "session_policy":
        return {
            "customer_prefixes": ("customer-", "lead-", "customers-"),
            "customer_handoff": " Verify the recipient before any send; never resend.",
            "cut_turn_suffix": " Verify the recipient before any send; never resend.",
        }
    if name == "browser_profiles":
        return {"ssh_host": "example-host", "profile_routes": _profile_routes,
                "notice_command": "/home/owner/.agents/bin/owner-notify",
                "chrome_exclusion_name": "owner", "excluded_codex_home": ".codex-3"}
    if name == "notify":
        return {"fleet_command": "/home/owner/.agents/bin/owner-notify",
                "forecast_command": "/home/owner/.agents/bin/owner-notify",
                "timezone": "UTC",
                "state_fields": ("ownerAttemptedAt", "ownerAttemptOutcome", "ownerNotifiedAt")}
    return _actual_hook(name)

addons.hook = _fixture_hook
