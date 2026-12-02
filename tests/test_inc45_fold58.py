#!/usr/bin/env python3
"""Expiry and refresh-window regressions from internal-workflow, 2026-09-06."""

import json
import urllib.error
from pathlib import Path
from unittest.mock import patch

from tests.test_subswitchd_unit import FakeSchedulerClock, SubswitchdTestCase


class ClaudeExpiredTokenFallbackTests(SubswitchdTestCase):
    NOW = 1_788_450_000.0

    def setUp(self):
        super().setUp()
        self.home = (Path(self.tempdir.name) / ".claude-1").resolve()
        self.home.mkdir()
        self.credentials = self.home / ".credentials.json"
        self._credentials("same-access-token", self.NOW + 3600.0)
        self.config = {
            "homes": [str(self.home)], "directFallback": True,
            "identityGuard": False, "planGuard": False,
            "staleRefreshSeconds": 0,
            "probing": {
                "directMinIntervalSeconds": 60,
                "http429BackoffSeconds": 60,
            },
        }
        self.roster = {
            "activeAccountNumber": 1,
            "accounts": [{
                "number": 1, "email": "one@example.test",
                "usageStatus": "unavailable", "usageAgeSeconds": 901,
            }],
        }

    def _credentials(self, access, expiry):
        self.credentials.write_text(json.dumps({"claudeAiOauth": {
            "accessToken": access, "refreshToken": "refresh-token",
            "expiresAt": int(expiry * 1000),
        }}) + "\n", encoding="utf-8")
        self.credentials.chmod(0o600)

    def test_a_known_identity_token_is_not_retried_within_the_block_ttl(self):
        state = self.daemon.default_state()
        # A block belongs to a verified account, not the roster's email label.
        self.seed_claude_identity(state, self.home)
        calls = []

        def expired(request, timeout=None):
            del timeout
            calls.append(request)
            raise urllib.error.HTTPError("https://example.test", 401, "expired", {}, None)

        with patch.object(self.daemon.urllib.request, "urlopen", side_effect=expired):
            for tick in range(10):
                now = self.NOW + (tick * 60.0)
                state["claudeTelemetry"] = {"at": now, "payload": self.roster}
                self.daemon.collect_claude(
                    self.config, now, self.log, state, telemetry=False,
                    runtime_config=self.config, probe_slots=("1",),
                    clock=FakeSchedulerClock(now, now, "expired-token"),
                )

        self.assertEqual(1, len(calls))

    def test_a_direct_429_holds_all_slot_calls_for_five_minutes(self):
        state = self.daemon.default_state()
        clock = FakeSchedulerClock(self.NOW, self.NOW, "refresh-window")
        key = self.daemon._provider_key("claude", "1")
        with self.assertRaises(urllib.error.HTTPError):
            self.daemon.provider_call(
                state, key, "direct", self.NOW, self.config, self.log,
                lambda: (_ for _ in ()).throw(urllib.error.HTTPError(
                    "https://example.test", 429, "limited", {}, None
                )),
                clock=clock,
            )

        attempts = []
        for kind in ("identity", "usage", "plan"):
            result = self.daemon.provider_call(
                state, key, kind, self.NOW + 1.0, self.config, self.log,
                lambda kind=kind: attempts.append(kind), force=True, clock=clock,
            )
            self.assertFalse(result.attempted)
            self.assertEqual("refresh-window", result.reason)
        self.assertEqual([], attempts)
        self.assertEqual(
            3, state["operationalCounters"]["claude_refresh_window_holds"],
        )


class ClaudePostExpiryKeepaliveTests(SubswitchdTestCase):
    NOW = 1_788_450_000.0

    def setUp(self):
        super().setUp()
        self.home = (Path(self.tempdir.name) / ".claude-1").resolve()
        self.home.mkdir()
        self.credentials = self.home / ".credentials.json"
        self.config = {"enabled": True, "homes": [str(self.home)]}
        self._credentials(self.NOW + 600.0)

    def _credentials(self, expiry):
        self.credentials.write_text(json.dumps({"claudeAiOauth": {
            "accessToken": "access-token", "refreshToken": "refresh-token",
            "expiresAt": int(expiry * 1000),
        }}) + "\n", encoding="utf-8")
        self.credentials.chmod(0o600)

    def _persist(self, state):
        self.daemon.atomic_write(
            self.daemon.STATE_PATH, json.dumps(state, indent=2) + "\n"
        )

    def test_refresh_is_reserved_before_expiry_and_the_new_expiry_is_verified(self):
        state = self.daemon.default_state()
        expiry = self.NOW + 600.0
        self._credentials(expiry)

        self.assertEqual(
            {"1"}, self.daemon.request_claude_expiry_refreshes(
                self.config, state, self.NOW, self.log,
            ),
        )
        self._persist(state)

        def fake_cli(_arguments, **_kwargs):
            self._credentials(expiry + 3600.0)
            return 0, "", ""

        with patch.object(self.daemon, "run_command", side_effect=fake_cli):
            self.daemon.execute_pending_claude_keepalive_refreshes(
                state, self.log, self.NOW,
            )

        record = state["claudeKeepaliveRefreshes"][str(self.home)]
        self.assertEqual("succeeded", record["status"])
        self.assertTrue(record["refreshVerified"])

    def test_an_unverified_zero_exit_retries_at_60_120_and_240_seconds(self):
        expiry = self.NOW - 30.0
        self._credentials(expiry)
        state = self.daemon.default_state()
        self.assertEqual(
            {"1"}, self.daemon.request_claude_expiry_refreshes(
                self.config, state, self.NOW, self.log,
            ),
        )
        self._persist(state)
        calls = []

        def fake_cli(arguments, **_kwargs):
            calls.append(arguments)
            return 0, "", ""

        with patch.object(self.daemon, "run_command", side_effect=fake_cli):
            for now in (self.NOW, self.NOW + 60.0, self.NOW + 180.0, self.NOW + 420.0):
                self.daemon.execute_pending_claude_keepalive_refreshes(
                    state, self.log, now,
                )

        record = state["claudeKeepaliveRefreshes"][str(self.home)]
        self.assertEqual(4, len(calls))
        self.assertEqual("failed", record["status"])
        self.assertEqual(3, record["unverifiedRetries"])
        self.assertEqual(
            4, state["operationalCounters"]["claude_expiry_refresh_unverified"],
        )
