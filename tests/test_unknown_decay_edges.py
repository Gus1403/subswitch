"""Integration review regressions for bounded blind rotation."""
import sys
import json
from unittest.mock import patch
import unittest
import urllib.error
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tests.network_guard_bootstrap import install_test_network_guard
install_test_network_guard()
from tests.test_subswitchd_unit import SubswitchdTestCase, FakeSchedulerClock
from policy import AccountSnapshot, PolicyConfig, PolicyState, ProviderSnapshot, SwitchDecision, Window, WindowKind, evaluate

class ReviewPolicy(unittest.TestCase):
    def account(self, name, percent, now, **kwargs):
        return AccountSnapshot(name, (Window('fiveHour', percent, WindowKind.FIVE_HOUR, now+3600), Window('sevenDay', percent, WindowKind.WEEKLY, now+86400)), now, **kwargs)
    def state(self):
        return PolicyState(unknown_active_ticks={'claude':2,'claude|active':2}, unknown_active_accounts={'claude':'active'})
    def assert_switch(self, active, peer, state, now):
        result=evaluate(ProviderSnapshot('claude','active',(active,peer)),state,PolicyConfig(),now)
        self.assertTrue(any(isinstance(d,SwitchDecision) for d in result.decisions),repr(result.decisions))
    def test_cache_breach_with_failed_read(self):
        now=10000.
        self.assert_switch(self.account('active',96,now,error='stale usage',probe_error='HTTP 429'),self.account('peer',10,now),self.state(),now)
    def test_unknown_can_escape_to_serviceable_red(self):
        now=10000.
        self.assert_switch(AccountSnapshot('active',(),now-4000,error='unavailable',probe_error='HTTP 429'),self.account('peer',92,now),self.state(),now)
    def test_failed_snapshot_timestamp_cannot_restart_absence(self):
        state=PolicyState()
        for now in range(10000,14000,60):
            active=AccountSnapshot('active',(),float(now),error='unavailable',probe_error='HTTP 429')
            result=evaluate(ProviderSnapshot('claude','active',(active,self.account('peer',10,now))),state,PolicyConfig(),now)
            if any(isinstance(d,SwitchDecision) for d in result.decisions):
                return
            state=result.next_state
        self.fail(repr(result.decisions))

class ReviewScheduler(SubswitchdTestCase):
    def rate_limit(self):
        raise urllib.error.HTTPError('https://example.test/usage',429,'limited',{'Retry-After':'1200'},None)
    def test_force_cannot_bypass_retry_after(self):
        clock=FakeSchedulerClock(10000,10000,'review')
        state=self.d.default_state()
        key=self.d._provider_key('claude','1')
        with self.assertRaises(urllib.error.HTTPError):
            self.d.provider_call(state,key,'direct',10000,{},self.log,self.rate_limit,clock=clock)
        clock.advance(301)
        attempts=[]
        result=self.d.provider_call(state,key,'direct',10301,{},self.log,lambda:attempts.append(True),force=True,clock=clock)
        self.assertFalse(result.attempted,repr(attempts))
    def test_no_cache_429_is_not_retried_next_tick(self):
        clock=FakeSchedulerClock(10000,10000,'review')
        state=self.d.default_state()
        key=self.d._provider_key('claude','1')
        def limited():
            raise urllib.error.HTTPError('https://example.test/usage',429,'limited',{},None)
        with self.assertRaises(urllib.error.HTTPError):
            self.d.provider_call(state,key,'direct',10000,{},self.log,limited,clock=clock)
        clock.advance(60)
        attempts=[]
        result=self.d.provider_call(state,key,'direct',10060,{},self.log,lambda:attempts.append(True),clock=clock)
        self.assertFalse(result.attempted,repr(attempts))

    def test_collector_expires_old_429_while_serving_fresh_cached_usage(self):
        now = 10000.0
        home = Path(self.tempdir.name) / "claude-1"
        home.mkdir()
        credentials = home / ".credentials.json"
        credentials.write_text(json.dumps({"claudeAiOauth": {"accessToken": "fixture-access"}}))
        credentials.chmod(0o600)
        state = self.d.default_state()
        self.seed_claude_identity(state, home)
        key = self.d._provider_key("claude", "1")
        clock = FakeSchedulerClock(now - 1000, now - 1000, "collector")
        windows = (self.d.Window("fiveHour", 20.0, self.d.WindowKind.FIVE_HOUR, now + 3600),
                   self.d.Window("sevenDay", 20.0, self.d.WindowKind.WEEKLY, now + 86400))
        self.d.record_direct_probe(state, key, clock.wall, {}, "success", windows,
                                   identity="org-one|one@example.test", clock=clock)
        entry = state["probeLedger"]["claude"]["1"]
        entry["call_outcomes"]["direct"] = {"reason": "http-429", "clock": {"wall": now - 1000}}
        state["claudeTelemetry"] = {"at": now, "payload": self.claude_payload(usageStatus="unavailable", usageAgeSeconds=1000)}
        clock.advance(1000)
        result = self.d.collect_claude(
            {"homes": [str(home)], "planGuard": False}, now, self.log, state,
            telemetry=False, runtime_config={"pollSeconds": 60}, probe_slots=(), clock=clock,
        )
        self.assertEqual(windows, result.accounts[0].windows)
        self.assertIsNone(result.accounts[0].probe_error)

    def test_usage_alias_cannot_bypass_retry_after(self):
        clock = FakeSchedulerClock(10000, 10000, "alias")
        state = self.d.default_state()
        key = self.d._provider_key("claude", "1")
        with self.assertRaises(urllib.error.HTTPError):
            self.d.provider_call(state, key, "direct", clock.wall, {}, self.log, self.rate_limit, clock=clock)
        clock.advance(1020)
        result = self.d.provider_call(state, key, "usage", clock.wall, {}, self.log, lambda: "unexpected", clock=clock)
        self.assertFalse(result.attempted)

    def test_repeated_429_with_old_cache_waits_another_freshness_window(self):
        clock = FakeSchedulerClock(10000, 10000, "repeated")
        state = self.d.default_state()
        key = self.d._provider_key("claude", "1")
        config = {"probing": {"http429BackoffSeconds": 60}}
        windows = (self.d.Window("fiveHour", 96, self.d.WindowKind.FIVE_HOUR, 50000),)
        self.d.record_direct_probe(state, key, clock.wall, config, "success", windows, clock=clock)
        freshness = self.d.observation_freshness_seconds(config, "claude")
        clock.advance(freshness)
        def limited():
            raise urllib.error.HTTPError("https://example.test", 429, "limited", {}, None)
        for _ in range(2):
            with self.assertRaises(urllib.error.HTTPError):
                self.d.provider_call(state, key, "direct", clock.wall, config, self.log, limited, clock=clock)
            clock.advance(60)
            result = self.d.provider_call(state, key, "direct", clock.wall, config, self.log, lambda: "unexpected", clock=clock)
            self.assertFalse(result.attempted)
            clock.advance(freshness - 60)

if __name__=='__main__':
    unittest.main()
