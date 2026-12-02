"""One-hour provider 429 holds across every usage admission path."""

import hashlib
import json
import os
import urllib.error
from pathlib import Path
from unittest.mock import patch

from daemon.health import assess
from tests.test_subswitchd_unit import FakeSchedulerClock, SubswitchdTestCase


class Probe429BackoffTests(SubswitchdTestCase):
    CONFIG = {"host": {"role": "server"}, "probing": {
        "directMinIntervalSeconds": 900, "http429BackoffSeconds": 3600,
    }, "claude": {"homes": ["/tmp/unused"]}}

    @staticmethod
    def throttle():
        raise urllib.error.HTTPError("https://provider.test/usage", 429,
                                     "rate limited", {}, None)

    def call(self, state, clock, provider="claude", slot="1", kind="direct",
             force=False, identity="org|account@example.test", digest=None,
             operation=None):
        options = {"credential_digest": digest} if digest is not None else {}
        return self.d.provider_call(
            state, self.d._provider_key(provider, slot), kind, clock.wall,
            self.CONFIG, self.log, operation or (lambda: b"ok"),
            force=force, identity=identity, clock=clock,
            **options,
        )

    def test_log_sequence_has_one_request_within_announced_backoff(self):
        state = self.d.default_state()
        clock = FakeSchedulerClock(100000.0, 100000.0)
        with self.assertRaises(urllib.error.HTTPError):
            self.call(state, clock, operation=self.throttle)
        attempts = []
        # 18:15, 18:21, 18:27 and 18:48 are the first four live log times.
        for seconds in (360, 720, 1980, 3300):
            clock.wall = 100000.0 + seconds
            clock.mono = 100000.0 + seconds
            result = self.call(state, clock, operation=lambda: attempts.append(seconds))
            self.assertFalse(result.attempted)
            self.assertEqual("backoff", result.reason)
        self.assertEqual([], attempts)
        clock.advance(301)
        self.assertTrue(self.call(state, clock).attempted)

    def test_saved_missing_backoff_ledger_replays_six_minute_retry(self):
        state = self.d.default_state()
        failed = FakeSchedulerClock(100000.0, 5000.0, "old-boot", "old-process")
        outcome = self.d._clock_reading(failed)
        # This is the shape retained by the live 18:49 and 20:09 snapshots:
        # direct 429 plus the five-minute refresh hold, but no generic backoff.
        entry = {
            "reason": "http-429", "last_outcome_kind": "direct",
            "last_outcome_clock": outcome,
            "call_outcomes": {"direct": {"reason": "http-429", "clock": outcome}},
            "refresh_window_until_wall": 100300.0,
            "direct_until_wall": 100900.0,
        }
        state["probeLedger"]["claude"]["1"] = entry
        self.config_root.mkdir(parents=True, exist_ok=True)
        self.d.STATE_PATH.write_text(json.dumps(state))
        clock = FakeSchedulerClock(100360.0, 50.0, "new-boot", "new-process")
        attempts = []
        result = self.call(state, clock, operation=lambda: attempts.append("provider"))
        self.assertEqual((False, "backoff"), (result.attempted, result.reason))
        self.assertEqual([], attempts)
        saved = json.loads(self.d.STATE_PATH.read_text())
        self.assertEqual(103600.0,
                         saved["probeLedger"]["claude"]["1"]["throttle_until_wall"])
        restarted = self.d.merge_state(saved)
        clock.advance(720)
        self.assertEqual("backoff", self.call(restarted, clock).reason)
        clock.wall = 103600.0
        clock.mono = 3290.0
        self.assertTrue(self.call(restarted, clock).attempted)

    def test_restart_and_priority_paths_keep_the_hold(self):
        state = self.d.default_state()
        clock = FakeSchedulerClock(100000.0, 100000.0)
        with self.assertRaises(urllib.error.HTTPError):
            self.call(state, clock, operation=self.throttle)
        restarted = self.d.merge_state(json.loads(self.d.STATE_PATH.read_text()))
        clock = FakeSchedulerClock(101200.0, 50.0, "new-boot", "new-process")
        restarted["claudeLaneBindings"] = {"/tmp/unused": {
            "credentialChangedAt": 100100.0,
        }}
        for kind in ("direct", "usage", "identity", "plan", "credits"):
            result = self.call(restarted, clock, kind=kind)
            self.assertEqual((False, "backoff"), (result.attempted, result.reason), kind)
        self.assertEqual("backoff", self.d.direct_probe_budget(
            restarted, self.d._provider_key("claude", "1"), clock.wall,
            self.CONFIG, self.log, phase_ready=True, clock=clock,
        ).reason)
        self.assertTrue(self.call(restarted, clock, force=True).attempted)

    def test_same_account_and_token_digest_hold_other_slots(self):
        state = self.d.default_state()
        clock = FakeSchedulerClock(100000.0, 100000.0)
        digest = hashlib.sha256(b"same-token").hexdigest()
        with self.assertRaises(urllib.error.HTTPError):
            self.call(state, clock, digest=digest, operation=self.throttle)
        clock.advance(360)
        for slot, identity, token in (
            ("2", "org|account@example.test", None),
            ("3", "other|unknown@example.test", digest),
        ):
            result = self.call(state, clock, slot=slot, identity=identity,
                               digest=token)
            self.assertEqual((False, "backoff"), (result.attempted, result.reason))
        self.assertTrue(self.call(state, clock, slot="4", identity="other|peer@example.test",
                                  digest="other-token").attempted)

    def test_codex_latched_and_post_refresh_reads_obey_hold(self):
        state = self.d.default_state()
        clock = FakeSchedulerClock(100000.0, 100000.0)
        with self.assertRaises(urllib.error.HTTPError):
            self.call(state, clock, provider="codex", slot="/tmp/codex-a",
                      identity="acct|a@example.test", operation=self.throttle)
        clock.advance(1200)
        state["codexKeepaliveRefreshes"]["/tmp/codex-a"] = {
            "status": "succeeded", "completedAt": 100100.0,
        }
        result = self.call(state, clock, provider="codex", slot="/tmp/codex-a",
                           identity="acct|a@example.test")
        self.assertEqual((False, "backoff"), (result.attempted, result.reason))

    def test_real_direct_fallback_and_codex_read_skip_provider(self):
        for provider in ("claude", "codex"):
            with self.subTest(provider=provider):
                state = self.d.default_state()
                clock = FakeSchedulerClock(100000.0, 100000.0)
                def read():
                    if provider == "claude":
                        return self.d._claude_direct_windows(
                            "token", state, "1", clock.wall, self.CONFIG,
                            self.log, "org|account@example.test", with_result=True,
                            clock=clock,
                        )
                    return self.d._codex_direct_observation(
                        "/tmp/codex-a", state, clock.wall, self.CONFIG,
                        self.log, with_result=True, clock=clock,
                        auth_payload={"tokens": {"access_token": "token",
                                                 "account_id": "acct"}},
                        cache_identity="acct|account@example.test",
                    )
                with patch.object(self.d.urllib.request, "urlopen",
                                  side_effect=lambda *_args, **_kwargs: self.throttle()) as transport:
                    with self.assertRaises(urllib.error.HTTPError):
                        read()
                    clock.advance(360)
                    skipped = read()
                    self.assertEqual(1, transport.call_count)
                    self.assertEqual("backoff", skipped[-1].reason)

    def test_collect_claude_direct_fallback_keeps_walled_home_held(self):
        home = Path(self.tempdir.name) / "claude-1"
        home.mkdir()
        credential = home / ".credentials.json"
        credential.write_text(json.dumps({
            "claudeAiOauth": {"accessToken": "own-access"},
        }))
        os.chmod(credential, 0o600)
        state = self.d.default_state()
        self.seed_claude_identity(state, home)
        state["providers"]["claude"]["walled"][str(home)] = {
            "observedAt": 99900.0, "resetAt": 200000.0,
        }
        payload = self.claude_payload(usageStatus="identity-unverified")
        config = {"homes": [str(home)], "directFallback": True,
                  "planGuard": False}
        clock = FakeSchedulerClock(100000.0, 100000.0)
        with patch.object(self.d, "_claude_token_email",
                          side_effect=self.verified_claude_owner), patch.object(
            self.d.urllib.request, "urlopen",
            side_effect=lambda *_args, **_kwargs: self.throttle(),
        ) as transport:
            self.direct_claude_collect(payload, config, state, clock.wall,
                                       clock=clock)
            self.assertEqual(1, transport.call_count)
            clock.advance(360)
            mode, slots = self.d.claude_collection_mode(
                {"claude": config, "probing": self.CONFIG["probing"]},
                state, clock.wall, clock=clock,
            )
            self.assertNotIn("1", slots, mode)
            self.direct_claude_collect(payload, config, state, clock.wall,
                                       clock=clock)
            self.assertEqual(1, transport.call_count)

    def test_forced_identity_success_does_not_erase_usage_throttle(self):
        state = self.d.default_state()
        clock = FakeSchedulerClock(100000.0, 100000.0)
        with self.assertRaises(urllib.error.HTTPError):
            self.call(state, clock, operation=self.throttle)
        clock.advance(360)
        self.assertTrue(self.call(state, clock, kind="identity", force=True).attempted)
        self.assertEqual("backoff", self.call(state, clock).reason)
        restarted = self.d.merge_state(json.loads(self.d.STATE_PATH.read_text()))
        self.assertEqual("backoff", self.call(restarted, clock).reason)

    def test_forced_usage_success_does_not_release_ordinary_probes_early(self):
        state = self.d.default_state()
        clock = FakeSchedulerClock(100000.0, 100000.0)
        with self.assertRaises(urllib.error.HTTPError):
            self.call(state, clock, operation=self.throttle)
        clock.advance(400)
        self.assertTrue(self.call(state, clock, force=True).attempted)
        clock.advance(800)
        self.assertEqual("backoff", self.call(state, clock).reason)
        clock.advance(2400)
        self.assertTrue(self.call(state, clock).attempted)

    def test_unproved_identity_429_does_not_hold_previous_account(self):
        state = self.d.default_state()
        clock = FakeSchedulerClock(100000.0, 100000.0)
        state["probeLedger"]["claude"]["1"] = {
            "cache_identity": self.d._identity_digest("old|account@example.test"),
            "credential_digest": "old-token",
        }
        with self.assertRaises(urllib.error.HTTPError):
            self.call(state, clock, kind="identity", identity=None,
                      digest="new-token", operation=self.throttle)
        clock.advance(360)
        self.assertTrue(self.call(state, clock, slot="2",
                                  identity="old|account@example.test",
                                  digest="old-token").attempted)
        self.assertEqual("backoff", self.call(state, clock, slot="3",
                                             identity="new|account@example.test",
                                             digest="new-token").reason)

    def test_tokenless_plan_429_does_not_inherit_old_token_digest(self):
        state = self.d.default_state()
        clock = FakeSchedulerClock(100000.0, 100000.0)
        state["probeLedger"]["claude"]["1"] = {
            "credential_digest": "old-token",
        }
        with self.assertRaises(urllib.error.HTTPError):
            self.call(state, clock, kind="plan", identity=None,
                      operation=self.throttle)
        clock.advance(360)
        self.assertTrue(self.call(state, clock, slot="2",
                                  identity="other|account@example.test",
                                  digest="old-token").attempted)

    def test_late_stale_success_cannot_erase_newer_429_hold(self):
        state = self.d.default_state()
        clock = FakeSchedulerClock(100000.0, 100000.0)
        with self.assertRaises(urllib.error.HTTPError):
            self.call(state, clock, digest="same-token",
                      operation=self.throttle)
        throttled = dict(state["probeLedger"]["claude"]["1"])
        late_success = {
            "reason": "success", "last_outcome_kind": "direct",
            "last_outcome_clock": {"wall": 100200.0},
            "call_outcomes": {"direct": {"reason": "success",
                                          "clock": {"wall": 100200.0}}},
        }
        merged = self.d._merge_probe_entry(throttled, late_success)
        self.assertEqual(103600.0, merged["throttle_until_wall"])
        self.assertEqual("same-token", merged["throttle_credential_digest"])
        self.assertEqual(100000.0, merged["throttle_429_at"])
        clock.advance(1200)
        state["probeLedger"]["claude"]["1"] = merged
        self.d.STATE_PATH.write_text(json.dumps(state))
        self.assertEqual("backoff", self.call(state, clock).reason)

    def test_inflight_429_keeps_its_own_token_after_other_admission(self):
        state = self.d.default_state()
        clock = FakeSchedulerClock(100000.0, 100000.0)
        def first_operation():
            clock.advance(100)
            self.assertTrue(self.call(
                state, clock, kind="identity", identity=None,
                digest="later-token",
            ).attempted)
            clock.advance(100)
            self.throttle()
        with self.assertRaises(urllib.error.HTTPError):
            self.call(state, clock, digest="throttled-token",
                      operation=first_operation)
        clock.advance(100)
        restarted = self.d.merge_state(json.loads(self.d.STATE_PATH.read_text()))
        self.assertEqual("backoff", self.call(
            restarted, clock, slot="2", identity="other|account@example.test",
            digest="throttled-token",
        ).reason)
        self.assertTrue(self.call(
            restarted, clock, slot="3", identity="other|account@example.test",
            digest="later-token",
        ).attempted)

    def test_second_forced_429_keeps_both_account_and_token_holds(self):
        state = self.d.default_state()
        clock = FakeSchedulerClock(100000.0, 100000.0)
        with self.assertRaises(urllib.error.HTTPError):
            self.call(state, clock, identity="org|first@example.test",
                      digest="first-token", operation=self.throttle)
        clock.advance(360)
        with self.assertRaises(urllib.error.HTTPError):
            self.call(state, clock, identity="org|second@example.test",
                      digest="second-token", force=True,
                      operation=self.throttle)
        clock.advance(100)
        restarted = self.d.merge_state(json.loads(self.d.STATE_PATH.read_text()))
        for slot, identity, token in (
            ("2", "org|first@example.test", "unrelated-token"),
            ("3", "other|unknown@example.test", "first-token"),
            ("4", "org|second@example.test", "unrelated-token"),
            ("5", "other|unknown@example.test", "second-token"),
        ):
            self.assertEqual("backoff", self.call(
                restarted, clock, slot=slot, identity=identity, digest=token,
            ).reason)

    def test_health_clears_only_after_quiet_window_and_honored_hold(self):
        state = self.d.default_state()
        clock = FakeSchedulerClock(100000.0, 100000.0)
        with self.assertRaises(urllib.error.HTTPError):
            self.call(state, clock, operation=self.throttle)
        clock.advance(360)
        self.assertFalse(self.call(state, clock).attempted)
        state["updatedAt"] = clock.wall
        self.assertIn("provider-throttled", [issue["kind"] for issue in
                      assess(state, None, clock.wall, clock.wall)])
        clock.advance(3241)
        state["updatedAt"] = clock.wall
        self.assertNotIn("provider-throttled", [issue["kind"] for issue in
                         assess(state, None, clock.wall, clock.wall)])
        with self.assertRaises(urllib.error.HTTPError):
            self.call(state, clock, operation=self.throttle)
        state["updatedAt"] = clock.wall
        self.assertIn("provider-throttled", [issue["kind"] for issue in
                      assess(state, None, clock.wall, clock.wall)])

    def test_health_stays_throttled_when_429s_continue(self):
        state = self.d.default_state()
        clock = FakeSchedulerClock(100000.0, 100000.0)
        with self.assertRaises(urllib.error.HTTPError):
            self.call(state, clock, operation=self.throttle)
        clock.advance(360)
        self.assertFalse(self.call(state, clock).attempted)
        clock.advance(1440)
        with self.assertRaises(urllib.error.HTTPError):
            self.call(state, clock, force=True, operation=self.throttle)
        clock.advance(100)
        self.assertFalse(self.call(state, clock).attempted)
        clock.advance(1701)
        state["updatedAt"] = clock.wall
        self.assertIn("provider-throttled", [issue["kind"] for issue in
                      assess(state, None, clock.wall, clock.wall)])

    def test_idle_and_legacy_429_clear_on_fresh_quiet_tick(self):
        for kind in ("direct", "switch", "refresh"):
            with self.subTest(kind=kind):
                state = {"updatedAt": 103601.0, "operationalEvents": [{
                    "id": "old", "type": "http_429", "provider": "claude",
                    "detail": kind, "at": 100000.0,
                }]}
                self.assertNotIn("provider-throttled", [issue["kind"] for issue in
                                 assess(state, None, 103601.0, 103601.0)])
                state["updatedAt"] = 100360.0
                state["probeLedger"] = {"claude": {"1": {
                    "throttle_honored_at": 100360.0,
                    "throttle_honored_429_at": 100000.0,
                }}}
                self.assertIn("provider-throttled", [issue["kind"] for issue in
                              assess(state, None, 103601.0, 103601.0)])
