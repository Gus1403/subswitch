"""Subject-aware 429 health classification and durable event attribution."""
import json
import hashlib
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch
import subprocess

from daemon import health
from tests.test_health_capacity_0927 import HealthCapacityTests
from tests.test_subswitchd_unit import FakeSchedulerClock, SubswitchdTestCase
from tests.test_mac_health import mac_health


class ThrottleHealthTests(unittest.TestCase):
    fixture = HealthCapacityTests.fixture

    def test_held_peer_cannot_prove_fresh_bound_destination(self):
        with tempfile.TemporaryDirectory() as tmp:
            state, config, homes = self.fixture(Path(tmp))
            state["probeLedger"] = {"claude": {"2": {
                "throttle_until_wall": 4600}}}
            self.assertEqual(set(), health.fresh_bound_destinations(
                state, config, "claude", 1000))

    def test_malformed_event_ledger_still_writes_health_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "state.json").write_text(json.dumps({
                "updatedAt": 1000, "operationalEvents": None}))
            (root / "config.json").write_text(json.dumps({"claude": {"homes": []}}))
            report = health.run(root, 1000)
            self.assertIn("state-unreadable", [x["kind"] for x in report["issues"]])
            self.assertTrue((root / "health-report.json").is_file())

    def test_mac_transport_keeps_subject_throttle_fault(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "state.json").write_text(json.dumps({
                "updatedAt": 1000, "operationalEvents": [{
                    "id": "mac-held", "type": "http_429", "provider": "codex",
                    "at": 999, "subject": {"slot": "/tmp/codex", "home": "/tmp/codex",
                                           "unheldRequest": False}}]}))
            (root / "config.json").write_text(json.dumps({
                "codex": {"homes": ["/tmp/codex"]}}))
            with patch.object(mac_health, "collect_liveness",
                              return_value=health.Liveness(set(), {}, set(), set())):
                report = mac_health.observe(root, 1000)
            self.assertEqual(["provider-throttled"],
                             [issue["kind"] for issue in report["issues"]])

    def test_mac_quiet_old_throttle_skips_census(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "state.json").write_text(json.dumps({
                "updatedAt": 5000, "operationalEvents": [{
                    "id": "old", "type": "http_429", "provider": "codex",
                    "at": 1000, "subject": {"slot": "/tmp/codex",
                                           "home": "/tmp/codex",
                                           "unheldRequest": True}}]}))
            (root / "config.json").write_text(json.dumps({
                "codex": {"homes": ["/tmp/codex"]}}))
            with patch.object(mac_health, "collect_liveness") as census:
                report = mac_health.observe(root, 5000)
            census.assert_not_called()
            self.assertTrue(report["healthy"], report["issues"])

    def test_malformed_subject_home_is_fault_not_report_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "state.json").write_text(json.dumps({
                "updatedAt": 1000, "operationalEvents": [{
                    "id": "bad-home", "type": "http_429", "provider": "claude",
                    "at": 999, "subject": {"slot": "1", "home": [],
                                           "unheldRequest": True}}]}))
            (root / "config.json").write_text(json.dumps({"claude": {"homes": []}}))
            report = health.run(root, 1000,
                                liveness=health.Liveness(set(), {}, set()))
            self.assertIn("provider-throttled", [x["kind"] for x in report["issues"]])

    def test_subject_fault_clears_only_after_fresh_quiet_tick(self):
        state = {"updatedAt": 1001, "operationalEvents": [{
            "id": "held", "type": "http_429", "provider": "claude",
            "at": 1000, "subject": {"slot": "1", "home": "/tmp/idle",
                                     "unheldRequest": False}}]}
        config = {"claude": {"homes": []}}
        self.assertIn("provider-throttled", [x["kind"] for x in
                      health.assess(state, None, 4601, 4601,
                                    capacity=[], config=config)])
        state["updatedAt"] = 4601
        self.assertNotIn("provider-throttled", [x["kind"] for x in
                         health.assess(state, None, 4601, 4601,
                                       capacity=[], config=config)])
    def test_subject_429_scenarios(self):
        for provider in ("claude", "codex"):
            for scenario in ("sequence", "violation", "holder", "process_holder",
                             "moved_holder", "former_holder",
                             "unknown_census", "no_destination",
                             "half", "legacy"):
                with self.subTest(provider=provider, scenario=scenario), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    state, config, homes = self.fixture(root)
                    now = 1000
                    if provider == "codex":
                        homes = [str(root / f"codex-{i}") for i in range(4)]
                        for home in homes:
                            Path(home).mkdir()
                        config = {"codex": {"homes": homes}}
                        state = {"updatedAt": now, "codexIdentities": {
                            home: {"accountId": f"acct-{i}", "email": f"a{i}@example.test"}
                            for i, home in enumerate(homes)},
                            "snapshots": {"codex": {"accounts": [{
                                "account_id": home, "observed_at": now,
                                "probe_succeeded_at": now, "valid_observation": True,
                                "credential_usable": True, "reset_evidence_complete": True,
                                "limit_observed": i == 0,
                                "windows": [{"name": "weekly", "kind": "weekly",
                                             "used_percent": 100 if i == 0 else 10,
                                             "resets_at": 2000}]}
                                for i, home in enumerate(homes)]}}}
                    else:
                        # Four bound Claude accounts make one throttled subject < half.
                        for i in (3, 4):
                            home = str(root / f"claude-{i}")
                            Path(home).mkdir()
                            homes.append(home)
                            config["claude"]["homes"].append(home)
                            digest = str(i) * 64
                            state["claudeLaneBindings"][home] = {"digest": digest}
                            state["claudeLaneAccounts"][digest] = {"slot": str(i), "home": home}
                            state["claudeLaneVerifiedProfiles"][str(i)] = {"digest": digest}
                            account = dict(state["snapshots"]["claude"]["accounts"][1])
                            account["account_id"] = str(i)
                            state["snapshots"]["claude"]["accounts"].append(account)
                        for i, home in enumerate(homes):
                            digest = state["claudeLaneBindings"][home]["digest"]
                            state["claudeLaneAccounts"][digest].update(
                                organizationUuid=f"org-{i}",
                                email=f"a{i}@example.test")
                    def event(index, at, **extra):
                        identity = (f"org-{index}|a{index}@example.test"
                                    if provider == "claude" else
                                    f"acct-{index}|a{index}@example.test")
                        return {"id": f"e{index}", "type": "http_429", "provider": provider,
                                "at": at, "detail": "direct", "subject": {
                                    "slot": str(index + 1) if provider == "claude" else homes[index],
                                    "accountDigest": hashlib.sha256(identity.encode()).hexdigest(),
                                    "tokenDigest": "t" * 64, "home": homes[index],
                                    "unheldRequest": True, **extra}}
                    # 21:05 429; 22:05, 22:21, 22:37 successful probes; 22:53 new 429.
                    # Rebase those offsets so the report clock stays at 1000.
                    previous, latest = now - 6480, now - 240
                    state["operationalEvents"] = [event(0, previous), event(0, latest)]
                    state["probeLedger"] = {provider: {
                        "1" if provider == "claude" else homes[0]: {
                            "call_outcomes": {"direct": {"reason": "http-429", "clock": {"wall": latest}}},
                            "direct_reason": "success", "observed_at": latest - 960,
                            "throttle_until_wall": latest + 3600}}}
                    if scenario == "violation":
                        state["operationalEvents"][-1]["subject"]["unheldRequest"] = False
                    elif scenario == "holder":
                        state["claudePanes" if provider == "claude" else "panes"] = {
                            "%live": {"boundHome" if provider == "claude" else "home": homes[0]}}
                    elif scenario in ("moved_holder", "former_holder"):
                        if provider == "claude":
                            for key in ("claudeLaneBindings",):
                                state[key][homes[0]], state[key][homes[1]] = (
                                    state[key][homes[1]], state[key][homes[0]])
                            for slot in ("1", "2"):
                                state["claudeLaneVerifiedProfiles"][slot] = {
                                    "digest": state["claudeLaneBindings"][homes[int(slot) - 1]]["digest"]}
                            for home in homes[:2]:
                                digest = state["claudeLaneBindings"][home]["digest"]
                                state["claudeLaneAccounts"][digest]["home"] = home
                                state["claudeLaneAccounts"][digest]["slot"] = str(homes.index(home) + 1)
                        else:
                            identities = state["codexIdentities"]
                            identities[homes[0]], identities[homes[1]] = (
                                identities[homes[1]], identities[homes[0]])
                    elif scenario == "no_destination":
                        for account in state["snapshots"][provider]["accounts"][1:]:
                            account["observed_at"] = -10000
                    elif scenario == "half":
                        state["operationalEvents"].append(event(1, latest + 1))
                    elif scenario == "legacy":
                        del state["operationalEvents"][-1]["subject"]
                    (root / "state.json").write_text(json.dumps(state))
                    (root / "config.json").write_text(json.dumps(config))
                    live = health.Liveness({"%live"} if scenario == "holder" else set(),
                                           {}, {homes[1] if scenario == "moved_holder" else homes[0]}
                                           if scenario in ("moved_holder", "former_holder")
                                           and provider == "claude" else
                                           {homes[0]} if scenario == "process_holder"
                                           and provider == "claude" else set())
                    live.codex_homes = ({homes[0]} if scenario == "process_holder"
                                        and provider == "codex" else
                                        {homes[1] if scenario == "moved_holder" else homes[0]}
                                        if scenario in ("moved_holder", "former_holder")
                                        and provider == "codex" else set())
                    if scenario == "unknown_census":
                        if provider == "claude":
                            live.config_homes = None
                        else:
                            live.codex_homes = None
                    report = health.run(root, now, liveness=live)
                    throttles = [x for x in report["issues"] if x["kind"] == "provider-throttled"]
                    info = [x for x in report["capacity"] if x["kind"] == "provider-throttled"]
                    if scenario == "sequence":
                        self.assertTrue(report["healthy"], report["issues"])
                        self.assertEqual([], throttles)
                        self.assertEqual(1, len(info))
                        self.assertEqual(latest + 3600, info[0]["holdUntil"])
                    else:
                        self.assertTrue(throttles, report)


class ThrottleEventTests(SubswitchdTestCase):
    def test_forward_wall_jump_does_not_hide_monotonic_hold_violation(self):
        state = self.d.default_state()
        config = {"probing": {"http429BackoffSeconds": 3600,
                              "directMinIntervalSeconds": 900},
                  "claude": {"homes": ["/tmp/unused"]}}
        clock = FakeSchedulerClock(100000.0, 100000.0)
        def call(force=False):
            def throttle():
                raise urllib.error.HTTPError("https://provider.test/usage", 429,
                                             "rate limited", {}, None)
            return self.d.provider_call(
                state, self.d._provider_key("claude", "1"), "direct", clock.wall,
                config, self.log, throttle, force=force,
                identity="org|a@example.test", credential_digest="a" * 64,
                clock=clock)
        with self.assertRaises(urllib.error.HTTPError):
            call()
        clock.wall += 4000
        clock.mono += 301
        with self.assertRaises(urllib.error.HTTPError):
            call(force=True)
        self.assertFalse(state["operationalEvents"][-1]["subject"]["unheldRequest"])

    def test_event_deadline_includes_long_retry_after(self):
        state = self.d.default_state()
        config = {"probing": {"http429BackoffSeconds": 3600,
                              "directMinIntervalSeconds": 900},
                  "claude": {"homes": ["/tmp/unused"]}}
        clock = FakeSchedulerClock(100000.0, 100000.0)
        def throttle():
            raise urllib.error.HTTPError("https://provider.test/usage", 429,
                                         "rate limited", {"Retry-After": "7200"}, None)
        with self.assertRaises(urllib.error.HTTPError):
            self.d.provider_call(
                state, self.d._provider_key("claude", "1"), "direct", clock.wall,
                config, self.log, throttle, identity="org|a@example.test",
                credential_digest="a" * 64, clock=clock)
        self.assertEqual(107200, state["operationalEvents"][-1]["subject"]["holdUntil"])

    def test_switch_429_reports_its_switch_hold(self):
        state = self.d.default_state()
        config = {"probing": {"http429BackoffSeconds": 3600,
                              "directMinIntervalSeconds": 900},
                  "claude": {"homes": ["/tmp/unused"]}}
        clock = FakeSchedulerClock(100000.0, 100000.0)
        def throttle():
            raise urllib.error.HTTPError("https://provider.test/switch", 429,
                                         "rate limited", {}, None)
        with self.assertRaises(urllib.error.HTTPError):
            self.d.provider_call(
                state, self.d._provider_key("claude", "1"), "switch", clock.wall,
                config, self.log, throttle, identity="org|a@example.test",
                clock=clock)
        self.assertEqual(100900, state["operationalEvents"][-1]["subject"]["holdUntil"])

    def test_switch_429_does_not_inherit_usage_slot_hold(self):
        state = self.d.default_state()
        config = {"probing": {"http429BackoffSeconds": 3600,
                              "directMinIntervalSeconds": 900},
                  "claude": {"homes": ["/tmp/unused"]}}
        clock = FakeSchedulerClock(100000.0, 100000.0)
        def throttle():
            raise urllib.error.HTTPError("https://provider.test/call", 429,
                                         "rate limited", {}, None)
        key = self.d._provider_key("claude", "1")
        with self.assertRaises(urllib.error.HTTPError):
            self.d.provider_call(state, key, "direct", clock.wall, config,
                                 self.log, throttle, identity="org|a@example.test",
                                 clock=clock)
        clock.advance(60)
        with self.assertRaises(urllib.error.HTTPError):
            self.d.provider_call(state, key, "switch", clock.wall, config,
                                 self.log, throttle, identity="org|a@example.test",
                                 clock=clock)
        self.assertTrue(state["operationalEvents"][-1]["subject"]["unheldRequest"])

    def test_switch_retry_after_sets_its_actual_deadline(self):
        state = self.d.default_state()
        config = {"probing": {"http429BackoffSeconds": 3600,
                              "directMinIntervalSeconds": 900},
                  "claude": {"homes": ["/tmp/unused"]}}
        clock = FakeSchedulerClock(100000.0, 100000.0)
        def throttle():
            raise urllib.error.HTTPError("https://provider.test/switch", 429,
                                         "rate limited", {"Retry-After": "60"}, None)
        with self.assertRaises(urllib.error.HTTPError):
            self.d.provider_call(
                state, self.d._provider_key("claude", "1"), "switch", clock.wall,
                config, self.log, throttle, clock=clock)
        self.assertEqual(100060, state["operationalEvents"][-1]["subject"]["holdUntil"])

    def test_refresh_does_not_inherit_peer_usage_hold(self):
        state = self.d.default_state()
        config = {"probing": {"http429BackoffSeconds": 3600,
                              "directMinIntervalSeconds": 900},
                  "claude": {"homes": ["/tmp/one", "/tmp/two"]}}
        clock = FakeSchedulerClock(100000.0, 100000.0)
        def throttle():
            raise urllib.error.HTTPError("https://provider.test/call", 429,
                                         "rate limited", {}, None)
        with self.assertRaises(urllib.error.HTTPError):
            self.d.provider_call(
                state, self.d._provider_key("claude", "1"), "direct", clock.wall,
                config, self.log, throttle, identity="org|same@example.test",
                credential_digest="a" * 64, clock=clock)
        clock.advance(60)
        with self.assertRaises(urllib.error.HTTPError):
            self.d.provider_call(
                state, self.d._provider_key("claude", "2"), "refresh", clock.wall,
                config, self.log, throttle, identity="org|same@example.test",
                credential_digest="a" * 64, clock=clock)
        self.assertTrue(state["operationalEvents"][-1]["subject"]["unheldRequest"])

    def test_codex_process_census_reuses_complete_inventory(self):
        home = str(self.config_root / "codex-a")
        inventory = {"123": {"claude": False, "argv": ["/usr/bin/codex"],
                              "executable": "/usr/bin/codex",
                              "environment": ["CODEX_HOME=" + home]}}
        with patch.object(health.subprocess, "run",
                          return_value=subprocess.CompletedProcess([], 0, "", "")), \
             patch.object(self.d, "_system_claude_inventory_source",
                          return_value=inventory):
            live = health.collect_liveness({}, [])
        self.assertEqual({home}, live.codex_homes)
        inventory["123"]["environment"] = ["CODEX_HOME=codex-relative"]
        inventory["123"]["cwd"] = str(self.config_root)
        with patch.object(health.subprocess, "run",
                          return_value=subprocess.CompletedProcess([], 0, "", "")), \
             patch.object(self.d, "_system_claude_inventory_source",
                          return_value=inventory):
            live = health.collect_liveness({}, [])
        self.assertEqual({str(self.config_root / "codex-relative")}, live.codex_homes)

    def test_unproved_identity_probe_does_not_attribute_old_account(self):
        state = self.d.default_state()
        config = {"probing": {"http429BackoffSeconds": 3600,
                              "directMinIntervalSeconds": 900},
                  "claude": {"homes": ["/tmp/unused"]}}
        clock = FakeSchedulerClock(100000.0, 100000.0)
        def throttle():
            raise urllib.error.HTTPError("https://provider.test/identity", 429,
                                         "rate limited", {}, None)
        with self.assertRaises(urllib.error.HTTPError):
            self.d.provider_call(
                state, self.d._provider_key("claude", "1"), "identity", clock.wall,
                config, self.log, throttle, identity="old|account@example.test",
                credential_digest="n" * 64, clock=clock)
        subject = state["operationalEvents"][-1]["subject"]
        self.assertIsNone(subject["accountDigest"])
        self.assertEqual("n" * 64, subject["tokenDigest"])

    def test_codex_429_event_uses_its_own_home_and_digests(self):
        state = self.d.default_state()
        home = str(self.config_root / "codex-a")
        Path(home).mkdir(parents=True)
        config = {"probing": {"http429BackoffSeconds": 3600,
                              "directMinIntervalSeconds": 900},
                  "codex": {"homes": [home]}}
        clock = FakeSchedulerClock(100000.0, 100000.0)
        def throttle():
            raise urllib.error.HTTPError("https://provider.test/usage", 429,
                                         "rate limited", {}, None)
        with self.assertRaises(urllib.error.HTTPError):
            self.d.provider_call(
                state, self.d._provider_key("codex", home), "direct", clock.wall,
                config, self.log, throttle, identity="acct|a@example.test",
                credential_digest="d" * 64, clock=clock)
        subject = state["operationalEvents"][-1]["subject"]
        self.assertEqual(home, subject["home"])
        self.assertEqual(home, subject["slot"])
        self.assertEqual("d" * 64, subject["tokenDigest"])
        self.assertEqual(hashlib.sha256(b"acct|a@example.test").hexdigest(),
                         subject["accountDigest"])

    def test_forced_peer_request_marks_persisted_account_hold_violation(self):
        state = self.d.default_state()
        config = {"probing": {"http429BackoffSeconds": 3600,
                              "directMinIntervalSeconds": 900},
                  "claude": {"homes": ["/tmp/one", "/tmp/two"]}}
        clock = FakeSchedulerClock(100000.0, 100000.0)
        def call(memory, slot, force=False):
            def throttle():
                raise urllib.error.HTTPError("https://provider.test/usage", 429,
                                             "rate limited", {}, None)
            return self.d.provider_call(
                memory, self.d._provider_key("claude", slot), "direct", clock.wall,
                config, self.log, throttle, force=force,
                identity="org|same@example.test", credential_digest="a" * 64,
                clock=clock)
        with self.assertRaises(urllib.error.HTTPError):
            call(state, "1")
        stale_memory = self.d.default_state()
        clock.advance(301)
        with self.assertRaises(urllib.error.HTTPError):
            call(stale_memory, "2", force=True)
        self.assertFalse(stale_memory["operationalEvents"][-1]["subject"]["unheldRequest"])

    def test_live_retry_sequence_records_two_unheld_429s(self):
        state = self.d.default_state()
        home = str(self.config_root / "claude-a")
        Path(home).mkdir(parents=True)
        state["claudeLaneBindings"] = {home: {"digest": "b" * 64}}
        config = {"probing": {"http429BackoffSeconds": 3600,
                              "directMinIntervalSeconds": 900},
                  "claude": {"homes": [home]}}
        clock = FakeSchedulerClock(100000.0, 100000.0)
        def call(throttled=False):
            def operation():
                if throttled:
                    raise urllib.error.HTTPError("https://provider.test/usage", 429,
                                                 "rate limited", {}, None)
                return b"ok"
            return self.d.provider_call(
                state, self.d._provider_key("claude", "1"), "direct", clock.wall,
                config, self.log, operation, identity="org|admin@example.test",
                credential_digest="a" * 64, clock=clock)
        with self.assertRaises(urllib.error.HTTPError):
            call(True)
        for offset in (3602, 960, 960):
            clock.advance(offset)
            self.assertTrue(call().attempted)
        clock.advance(960)
        with self.assertRaises(urllib.error.HTTPError):
            call(True)
        events = [event for event in state["operationalEvents"]
                  if event["type"] == "http_429"]
        self.assertEqual(2, len(events))
        self.assertTrue(all(event["subject"]["unheldRequest"] for event in events))
        self.assertTrue(all(event["subject"]["home"] == home for event in events))

    def test_429_event_has_request_subject_and_violation_receipt(self):
        state = self.d.default_state()
        clock = FakeSchedulerClock(100000.0, 100000.0)
        config = {"probing": {"http429BackoffSeconds": 3600,
                              "directMinIntervalSeconds": 900},
                  "claude": {"homes": ["/tmp/unused"]}}
        def call(force=False):
            return self.d.provider_call(
                state, self.d._provider_key("claude", "1"), "direct", clock.wall,
                config, self.log,
                lambda: (_ for _ in ()).throw(urllib.error.HTTPError(
                    "https://provider.test/usage", 429, "rate limited", {}, None)),
                force=force, identity="org|admin@example.test",
                credential_digest="a" * 64, clock=clock)
        with self.assertRaises(urllib.error.HTTPError):
            call()
        event = state["operationalEvents"][-1]
        self.assertEqual("1", event["subject"]["slot"])
        self.assertEqual("a" * 64, event["subject"]["tokenDigest"])
        self.assertTrue(event["subject"]["unheldRequest"])
        clock.advance(301)
        with self.assertRaises(urllib.error.HTTPError):
            call(force=True)
        self.assertFalse(state["operationalEvents"][-1]["subject"]["unheldRequest"])
