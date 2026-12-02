"""A Claude homes edit cannot reuse the previous roster's numeric slots."""

import copy
import importlib.util
import json
import os
from pathlib import Path
import sys
import time
from unittest.mock import patch

from tests.test_subswitchd_unit import FakeSchedulerClock, SubswitchdTestCase


class HomesEditStaleSlotsTests(SubswitchdTestCase):
    def test_removed_active_home_rebuilds_roster_before_policy(self):
        homes = []
        for slot in range(1, 9):
            home = self.config_root / ("claude-%d" % slot)
            home.mkdir(parents=True, mode=0o700)
            os.chmod(home, 0o700)
            credential = home / ".credentials.json"
            credential.write_text(json.dumps({
                "email": "account%d@example.test" % slot,
                "organizationUuid": "org-%d" % slot,
                "claudeAiOauth": {"accessToken": "fixture-%d" % slot},
            }))
            os.chmod(credential, 0o600)
            homes.append(str(home.resolve()))

        before = {
            "enforce": False, "notify": False, "pollSeconds": 60,
            "host": {"role": "server"},
            "alerts": {"rawClaudeProcesses": False},
            "dailyProof": {"enabled": False},
            "claude": {"enabled": True, "homes": homes, "lanes": [homes[4], homes[3]],
                       "directFallback": False, "identityGuard": True},
            "codex": {"enabled": False},
        }
        state = self.d.default_state()
        state["claudeTelemetry"] = {"at": 1000.0, "homes": homes, "payload": {
            "schemaVersion": 1, "activeAccountNumber": 3,
            "accounts": [{"number": slot, "active": slot == 3,
                          "email": "account%d@example.test" % slot,
                          "organizationUuid": "org-%d" % slot,
                          "usageStatus": "invalid-credential" if slot == 4 else "ok"}
                         for slot in range(1, 9)],
        }}
        state["claudeIdentities"] = {
            str(slot): {"org": "org-%d" % slot,
                        "email": "account%d@example.test" % slot}
            for slot in range(1, 9)
        }
        state["pendingSwitch"]["claude"] = {
            "target": "4", "at": 999.0, "reason": "auth", "misses": 2,
        }
        provider = state["providers"]["claude"]
        provider["auth_dead_accounts"] = {"claude": {"4": True}}
        provider["auth_dead_at"] = {"claude": {"4": 999.0}}
        provider["unknown_active_ticks"] = {"claude": 2, "claude|3": 2}
        provider["unknown_active_accounts"] = {"claude": "3"}
        provider["harvested_resets"] = {"claude": {"4": 2000.0}}
        provider["unlanded_switch_attempts"] = {"claude": ["3", "4", 999.0]}
        state["claudeUnreachable"] = {"4": {"at": 999.0, "first_at": 999.0}}
        state["claudeInvisible"] = {"4": {"since": 999.0}}
        state["probeLedger"]["claude"]["4"] = {"staleMarker": True}
        state["claudeLaneBindings"] = {
            homes[4]: {"digest": "digest-five"},
        }
        state["providers"]["claude"]["walled"][homes[4]] = {
            "accountId": "5", "accountDigest": "digest-five",
            "observedAt": 900.0, "resetAt": 2000.0, "reason": "provider-wall",
        }
        state["providers"]["claude"]["exhausted"]["5"] = {
            "home": homes[4], "accountDigest": "digest-five",
            "observedAt": 900.0, "resetAt": 2000.0, "reason": "provider-wall",
        }
        walls_before = copy.deepcopy(state["providers"]["claude"]["walled"])
        bindings_before = copy.deepcopy(state["claudeLaneBindings"])
        self.config_root.mkdir(parents=True, exist_ok=True)
        self.d.atomic_write(self.d.CONFIG_PATH, json.dumps(before))
        self.d.atomic_write(self.d.CONFIG_ROOT / "claude-current", homes[2] + "\n")
        self.d.atomic_write(self.d.STATE_PATH, json.dumps(state))

        after = copy.deepcopy(before)
        after["claude"]["homes"] = homes[:2] + homes[3:]
        self.d.atomic_write(self.d.CONFIG_PATH, json.dumps(after))
        clock = FakeSchedulerClock(1060.0, 1060.0)
        with patch.object(self.d, "_DAEMON_PROCESS_TICKED", True), \
                patch.object(self.d, "reconcile_claude_lane_registry"), \
                patch.object(self.d, "scan_claude_panes", return_value=[]), \
                patch.object(self.d, "scan_invisible_claude_accounts"), \
                patch.object(self.d, "scan_unusable_claude_fleet"):
            result = self.d.tick(after, state, True, self.log, clock=clock,
                                 inventory_source=self.inventory_source)

        pointer = (self.d.CONFIG_ROOT / "claude-current").read_text().strip()
        self.assertIn(pointer, after["claude"]["homes"])
        self.assertEqual(homes[3], pointer)
        self.assertNotIn("claude", state["pendingSwitch"])
        self.assertNotIn("4", state["providers"]["claude"].get("auth_dead_accounts", {}).get("claude", {}))
        self.assertNotIn("4", state["providers"]["claude"].get("auth_dead_at", {}).get("claude", {}))
        self.assertNotEqual(2, state["providers"]["claude"].get("unknown_active_ticks", {}).get("claude|3"))
        self.assertNotIn("4", state["providers"]["claude"].get("harvested_resets", {}).get("claude", {}))
        self.assertNotIn("claude", state["providers"]["claude"].get("unlanded_switch_attempts", {}))
        self.assertNotIn("4", state["claudeUnreachable"])
        self.assertNotIn("4", state["claudeInvisible"])
        self.assertNotIn("staleMarker", state["probeLedger"]["claude"].get("4", {}))
        self.assertFalse(any("identity-collision" == item.get("kind") and
                             item.get("status") == "open"
                             for item in state["incidents"].values()))
        self.assertFalse(any(item.get("kind") == "switch" for item in result["decisions"]))
        self.assertEqual(walls_before, state["providers"]["claude"]["walled"])
        self.assertEqual(bindings_before, state["claudeLaneBindings"])
        self.assertEqual({"4"}, set(state["providers"]["claude"]["exhausted"]))

    def test_cached_roster_ignores_slot_ledger_from_previous_homes(self):
        homes = []
        for number in (1, 2):
            home = self.config_root / ("roster-%d" % number)
            home.mkdir(parents=True, mode=0o700)
            credential = home / ".credentials.json"
            credential.write_text(json.dumps({
                "email": "fixture%d@example.test" % number,
                "organizationUuid": "fixture-%d" % number,
                "claudeAiOauth": {"accessToken": "fixture-%d" % number},
            }))
            credential.chmod(0o600)
            homes.append(str(home.resolve()))
        (self.config_root / "config.json").write_text(json.dumps({
            "claude": {"homes": list(reversed(homes)), "lanes": []},
        }))
        pointer_path = self.config_root / "claude-current"
        pointer_path.write_text(homes[1] + "\n")
        pointer_path.chmod(0o600)
        now = time.time()
        (self.config_root / "state.json").write_text(json.dumps({
            "claudeTelemetry": {"homes": homes},
            "probeLedger": {"claude": {"1": {
                "source": "direct", "direct_reason": "success", "observed_at": now,
                "windows": [{"name": "fiveHour", "used_percent": 8,
                             "resets_at": now + 3600}],
            }}},
        }))
        spec = importlib.util.spec_from_file_location(
            "homes_edit_pointer", Path(__file__).resolve().parents[1] / "bin" / "claude_pointer.py"
        )
        pointer_module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = pointer_module
        spec.loader.exec_module(pointer_module)
        roster = pointer_module.render_cached_cswap_json()
        self.assertNotEqual("ok", roster["accounts"][0]["usageStatus"])
        self.assertNotIn("usage", roster["accounts"][0])
