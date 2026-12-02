"""A usage answer from the direct fallback is not auth recovery (inc-e1257ab11d410e2f flap, 2026-10-07)."""
import json
import os
from pathlib import Path
from unittest.mock import patch

from tests.test_subswitchd_unit import FakeSchedulerClock, SubswitchdTestCase


class AuthDeadFallbackLatchTests(SubswitchdTestCase):
    def slot(self, latched):
        home = Path(self.tempdir.name) / "claude-1"
        home.mkdir()
        credential = home / ".credentials.json"
        credential.write_text(json.dumps({"claudeAiOauth": {"accessToken": "own-access"}}))
        os.chmod(credential, 0o600)
        state = self.d.default_state()
        self.seed_claude_identity(state, home)
        if latched:
            state["providers"]["claude"]["auth_dead_accounts"] = {"claude": {"1": True}}
            state["providers"]["claude"]["auth_dead_at"] = {"claude": {"1": 99000.0}}
        return home, state

    def collect(self, home, state, identity_attempted, status="identity-unverified"):
        payload = self.claude_payload(usageStatus=status)
        config = {"homes": [str(home)], "directFallback": True, "planGuard": False}
        windows = (self.d.Window("five_hour", 10.0, self.d.WindowKind.FIVE_HOUR, 200000.0),)
        identity = ("one@example.test", self.d.ProviderCallResult(
            identity_attempted, "ok" if identity_attempted else "profile-proof"))
        clock = FakeSchedulerClock(100000.0, 100000.0)
        with patch.object(self.d, "_claude_token_email", return_value=identity), patch.object(
            self.d, "_claude_direct_windows",
            return_value=(windows, self.d.ProviderCallResult(True, "ok")),
        ):
            result = self.direct_claude_collect(payload, config, state, clock.wall, clock=clock)
        accounts = getattr(result, "accounts", None) or result[0].accounts
        return accounts[0], state["probeLedger"]["claude"]["1"]

    def test_latched_slot_fallback_keeps_windows_and_records_no_success(self):
        home, state = self.slot(latched=True)
        account, ledger = self.collect(home, state, identity_attempted=False)
        self.assertIsNone(account.probe_succeeded_at)
        self.assertEqual("auth-unproven", ledger["reason"])
        self.assertTrue(account.windows)
        self.assertIn("latch kept", self.log.path.read_text())

    def test_latched_slot_clears_only_on_a_live_identity_proof(self):
        home, state = self.slot(latched=True)
        account, ledger = self.collect(home, state, identity_attempted=True)
        self.assertEqual(100000.0, account.probe_succeeded_at)
        self.assertEqual("success", ledger["reason"])

    def test_healthy_slot_fallback_for_a_non_auth_reason_records_success_as_today(self):
        home, state = self.slot(latched=False)
        account, ledger = self.collect(home, state, identity_attempted=False, status="unavailable")
        self.assertEqual(100000.0, account.probe_succeeded_at)
        self.assertEqual("success", ledger["reason"])
