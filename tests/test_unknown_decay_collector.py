"""Collector integration: real HTTP failures pass through the production gate."""
import json
import urllib.error
from pathlib import Path
from unittest.mock import patch

from tests.test_subswitchd_unit import FakeSchedulerClock, Response, SubswitchdTestCase


class Collector429RecoveryTests(SubswitchdTestCase):
    def setUp(self):
        super().setUp()
        self.home = Path(self.tempdir.name) / "claude-1"
        self.home.mkdir(parents=True, exist_ok=True)
        self.token = "collector-check-access-token"
        credentials = self.home / ".credentials.json"
        credentials.write_text(json.dumps({
            "claudeAiOauth": {"accessToken": self.token},
        }), encoding="utf-8")
        credentials.chmod(0o600)
        self.config = {"homes": [str(self.home)], "planGuard": False}
        self.runtime = {"pollSeconds": 60, "probing": {"http429BackoffSeconds": 60}}
        self.now = 10_000.0
        self.clock = FakeSchedulerClock(self.now, self.now, "collector-check")
        self.state = self.d.default_state()
        self.state["claudeTelemetry"] = {
            "at": self.now,
            "payload": self.roster(),
        }

    def roster(self):
        return {
            "activeAccountNumber": 1,
            "accounts": [{
                "number": 1,
                "active": True,
                "email": "one@example.test",
                "organizationUuid": "org-one",
                "usageStatus": "unavailable",
                "usageAgeSeconds": 1000,
            }],
        }

    @staticmethod
    def profile():
        return {"account": {"email": "one@example.test", "organizationUuid": "org-one"}}

    @staticmethod
    def usage():
        return {
            "five_hour": {"utilization": 11, "resets_at": "2099-01-01T00:00:00Z"},
            "seven_day": {"utilization": 22, "resets_at": "2099-01-08T00:00:00Z"},
        }

    def collect(self):
        return self.d.collect_claude(
            self.config, self.clock.wall, self.log, self.state,
            telemetry=False, runtime_config=self.runtime, clock=self.clock,
        )

    def test_real_429_then_freshness_admits_one_collector_usage_read(self):
        calls = []

        def transport(request, timeout):
            calls.append(request.full_url)
            self.assertEqual(10, timeout)
            if request.full_url.endswith("/profile"):
                return Response(self.profile())
            if calls.count(self.d.CLAUDE_USAGE_URL) == 1:
                raise urllib.error.HTTPError(
                    request.full_url, 429, "limited", {}, None,
                )
            return Response(self.usage())

        with patch.object(self.d.urllib.request, "urlopen", side_effect=transport):
            first = self.collect()
            freshness = self.d.observation_freshness_seconds(self.runtime, "claude")
            self.clock.advance(60)
            self.collect()
            self.assertEqual(2, len(calls), calls)
            self.clock.advance(freshness - 60)
            recovered = self.collect()

        self.assertEqual("HTTP 429", first.accounts[0].probe_error)
        self.assertEqual((), first.accounts[0].windows)
        self.assertEqual(2, calls.count(self.d.CLAUDE_USAGE_URL), calls)
        self.assertEqual(1, calls.count("https://api.anthropic.com/api/oauth/profile"), calls)
        self.assertEqual(("fiveHour", "sevenDay"), tuple(w.name for w in recovered.accounts[0].windows))
        self.assertIsNone(recovered.accounts[0].probe_error)

    def test_identity_429_recovers_identity_and_usage_after_freshness(self):
        calls = []

        def transport(request, timeout):
            calls.append(request.full_url)
            if len(calls) == 1:
                raise urllib.error.HTTPError(request.full_url, 429, "limited", {}, None)
            if request.full_url.endswith("/profile"):
                return Response(self.profile())
            return Response(self.usage())

        with patch.object(self.d.urllib.request, "urlopen", side_effect=transport):
            self.collect()
            self.clock.advance(self.d.observation_freshness_seconds(self.runtime, "claude"))
            recovered = self.collect()

        self.assertEqual(("fiveHour", "sevenDay"), tuple(w.name for w in recovered.accounts[0].windows))
        self.assertIsNone(recovered.accounts[0].probe_error)
        self.assertEqual(3, len(calls), calls)

    def test_retry_after_survives_freshness_and_blocks_collector_read_until_deadline(self):
        calls = []
        retry_after = 7200.0

        def transport(request, timeout):
            calls.append(request.full_url)
            self.assertEqual(10, timeout)
            if request.full_url.endswith("/profile"):
                return Response(self.profile())
            if calls.count(self.d.CLAUDE_USAGE_URL) == 1:
                raise urllib.error.HTTPError(
                    request.full_url, 429, "limited", {"Retry-After": str(int(retry_after))}, None,
                )
            return Response(self.usage())

        with patch.object(self.d.urllib.request, "urlopen", side_effect=transport):
            self.collect()
            first_entry = self.state["probeLedger"]["claude"]["1"]
            self.assertEqual(self.now + retry_after, first_entry["retry_after_by_kind"]["direct"])
            freshness = self.d.observation_freshness_seconds(self.runtime, "claude")
            self.clock.advance(freshness)
            blocked = self.collect()
            entry = self.state["probeLedger"]["claude"]["1"]
            self.assertEqual(self.now + retry_after, entry["retry_after_by_kind"]["direct"])
            self.assertEqual(1, calls.count(self.d.CLAUDE_USAGE_URL), calls)
            self.assertEqual("direct probe skipped: retry-after", blocked.accounts[0].probe_error)
            self.clock.advance(retry_after - freshness)
            recovered = self.collect()

        self.assertEqual(2, calls.count(self.d.CLAUDE_USAGE_URL), calls)
        self.assertEqual(("fiveHour", "sevenDay"), tuple(w.name for w in recovered.accounts[0].windows))
        self.assertIsNone(recovered.accounts[0].probe_error)

    def test_wall_keeps_current_identity_bound_usage_without_provider_io(self):
        def seed(request, timeout):
            return Response(self.profile() if request.full_url.endswith('/profile') else self.usage())
        with patch.object(self.d.urllib.request, 'urlopen', side_effect=seed):
            first=self.collect()
        self.assertTrue(first.accounts[0].windows)
        self.clock.advance(60)
        wall={'observedAt':self.now,'resetAt':self.now+3600,'wallKind':'fable'}
        for telemetry in (True,False):
            with self.subTest(telemetry=telemetry), \
                 patch.object(self.d,'_claude_home_wall_latch',return_value=wall), \
                 patch.object(self.d,'_run_claude_roster',return_value=(0,json.dumps(self.roster()),'')), \
                 patch.object(self.d.urllib.request,'urlopen',side_effect=AssertionError('wall must not probe')):
                observed=self.d.collect_claude(self.config,self.clock.wall,self.log,self.state,
                    telemetry=telemetry,runtime_config=self.runtime,clock=self.clock).accounts[0]
            self.assertEqual(first.accounts[0].windows,observed.windows)
            self.assertIsNone(observed.error)
            # A quota latch is separate from a successful identity-bound probe.
            self.assertIsNone(observed.probe_error)
            self.assertTrue(observed.valid_observation)
            self.assertTrue(observed.credential_usable)
            self.assertEqual(first.accounts[0].observed_at,observed.observed_at)
        # A mismatched principal must not borrow the retained quota cache.
        self.state['probeLedger']['claude']['1']['cache_identity']='different-account'
        with patch.object(self.d,'_claude_home_wall_latch',return_value=wall), \
             patch.object(self.d.urllib.request,'urlopen',side_effect=AssertionError('no probe')):
            self.assertEqual((),self.collect().accounts[0].windows)
