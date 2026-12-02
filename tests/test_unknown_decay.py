"""Regression coverage for unknown-telemetry decay and 429 probe handling."""

import dataclasses

import sys
import importlib
import os
import tempfile
import unittest
from datetime import datetime, timezone
from email.message import Message
from pathlib import Path
from unittest.mock import patch
import urllib.error


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "daemon"))

from policy import (  # noqa: E402
    AccountSnapshot,
    PolicyConfig,
    PolicyState,
    ProviderSnapshot,
    SwitchDecision,
    Window,
    WindowKind,
    evaluate,
)


NOW = 10_000.0


def usage(account_id, five, weekly=10.0, *, observed_at=NOW, probe_error=None):
    return AccountSnapshot(
        account_id,
        (
            Window("fiveHour", five, WindowKind.FIVE_HOUR, NOW + 3600),
            Window("sevenDay", weekly, WindowKind.WEEKLY, NOW + 86_400),
        ),
        observed_at,
        probe_error=probe_error,
    )


class UnknownDecayPolicyTest(unittest.TestCase):
    def test_active_http_429_cached_96_decays_to_normal_target_selection(self):
        """A rate-limited active with a valid 96% cache eventually escapes.

        The failed read carries the last valid windows, just as a collector
        can carry cached data alongside an unavailable/stale status.
        """
        config = PolicyConfig(unknown_ticks=3)
        state = PolicyState(
            unknown_active_ticks={"claude": 2, "claude|active": 2},
            unknown_active_accounts={"claude": "active"},
        )
        result = evaluate(
            ProviderSnapshot(
                "claude", "active",
                (dataclasses.replace(usage("active", 96.0, probe_error="HTTP 429"),
                                     error="stale usage"), usage("peer", 10.0)),
            ),
            state,
            config,
            NOW,
        )
        switches = [item for item in result.decisions if isinstance(item, SwitchDecision)]
        self.assertEqual(["peer"], [item.to_account_id for item in switches])
        self.assertIn("unknown telemetry decay", switches[0].reason)

    def test_default_90_switches_each_window_family_including_scoped_fable(self):
        for label, active in (
            ("five-hour", usage("active", 91.0)),
            ("weekly", usage("active", 10.0, weekly=91.0)),
            (
                "scoped:Fable",
                AccountSnapshot(
                    "active",
                    (
                        Window("fiveHour", 10.0, WindowKind.FIVE_HOUR, NOW + 3600),
                        Window("sevenDay", 10.0, WindowKind.WEEKLY, NOW + 86_400),
                        Window("scoped:Fable", 91.0, WindowKind.WEEKLY, NOW + 86_400),
                    ),
                    NOW,
                ),
            ),
        ):
            with self.subTest(label=label):
                result = evaluate(
                    ProviderSnapshot("claude", "active", (active, usage("peer", 10.0))),
                    PolicyState(), PolicyConfig(), NOW,
                )
                self.assertEqual(
                    ["peer"],
                    [item.to_account_id for item in result.decisions if isinstance(item, SwitchDecision)],
                )

    def test_missing_usage_decays_at_the_configured_staleness_deadline(self):
        config = PolicyConfig(
            session_pressure_switch=False, unknown_ticks=2, stale_max_seconds=10.0,
        )
        active = AccountSnapshot("active", (), None, probe_error="HTTP 429")
        peer = usage("peer", 10.0)
        first = evaluate(
            ProviderSnapshot("claude", "active", (active, peer)),
            PolicyState(), config, 0.0,
        )
        self.assertEqual([], [d for d in first.decisions if isinstance(d, SwitchDecision)])
        second = evaluate(
            ProviderSnapshot("claude", "active", (active, peer)),
            first.next_state, config, 20.0,
        )
        self.assertEqual(
            ["peer"], [d.to_account_id for d in second.decisions if isinstance(d, SwitchDecision)],
        )

    def test_decay_with_no_target_is_explicit_and_counter_is_capped(self):
        config = PolicyConfig(
            session_pressure_switch=False, unknown_ticks=2, stale_max_seconds=10.0,
        )
        active = AccountSnapshot("active", (), None, probe_error="HTTP 429")
        state = PolicyState()
        for now in (0.0, 11.0, 12.0, 20.0, 40.0):
            result = evaluate(
                ProviderSnapshot("claude", "active", (active,)), state, config, now,
            )
            state = result.next_state
        self.assertEqual(2, state.unknown_active_ticks["claude"])
        self.assertEqual("unknown telemetry decay: no eligible target", result.decisions[-1].reason)

    def test_default_unknown_streak_is_bounded_and_eventually_switches(self):
        config = PolicyConfig()
        state = PolicyState()
        deadline = config.stale_max_seconds * config.unknown_ticks
        for elapsed in range(0, int(deadline) + 61, 60):
            now = NOW + elapsed
            result = evaluate(
                ProviderSnapshot("claude", "active", (
                    AccountSnapshot("active", (), None, probe_error="HTTP 429"),
                    usage("peer", 10.0, observed_at=now),
                )), state, config, now,
            )
            switches = [d for d in result.decisions if isinstance(d, SwitchDecision)]
            if switches:
                self.assertLessEqual(elapsed, deadline + 60)
                self.assertEqual("peer", switches[0].to_account_id)
                return
            self.assertLessEqual(
                result.next_state.unknown_active_ticks["claude"], config.unknown_ticks,
            )
            state = result.next_state
        self.fail("Missing usage never produced a switch at the decay deadline")

    def test_new_episode_does_not_reuse_absence_before_a_landed_switch(self):
        state = PolicyState(
            unknown_active_ticks={"claude": 0, "claude|active": 0},
            unknown_active_accounts={"claude": "active"},
            unknown_active_since={"claude|active": NOW - 10000},
        )
        for elapsed in (0, 60, 120):
            now = NOW + elapsed
            result = evaluate(ProviderSnapshot("claude", "active", (
                AccountSnapshot("active", (), None, probe_error="HTTP 429"),
                usage("peer", 10, observed_at=now),
            )), state, PolicyConfig(), now)
            self.assertFalse(any(isinstance(d, SwitchDecision) for d in result.decisions))
            self.assertEqual(NOW, result.next_state.unknown_active_since["claude|active"])
            state = result.next_state


class BackoffRegressionTest(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.config_root = Path(self.tempdir.name) / "config"
        self.env = patch.dict(
            os.environ,
            {"CONFIG_ROOT": str(self.config_root), "SUBSWITCH_CONFIG_HOME": str(self.config_root)},
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        previous = sys.modules.pop("subswitchd", None)
        self.addCleanup(lambda: sys.modules.__setitem__("subswitchd", previous) if previous else sys.modules.pop("subswitchd", None))
        self.daemon = importlib.import_module("subswitchd")

    def test_runtime_defaults_apply_90_to_scoped_fable_in_lane_mode(self):
        config = self.daemon.policy_config(
            {"lanes": [{"id": "A"}, {"id": "B"}]}, {"pollSeconds": 60}, "claude",
        )
        self.assertEqual(90, config.five_hour_threshold)
        self.assertEqual(90, config.weekly_threshold)
        self.assertEqual(self.daemon.observation_freshness_seconds(
            {"pollSeconds": 60}, "claude",
        ), config.stale_max_seconds)
        active = usage("active", 10)
        active = dataclasses.replace(active, windows=active.windows + (
            Window("scoped:Fable", 91, WindowKind.WEEKLY, NOW + 86400),
        ))
        result = evaluate(ProviderSnapshot("claude", "active", (
            active, usage("peer", 10),
        )), PolicyState(), config, NOW)
        self.assertEqual(["peer"], [
            d.to_account_id for d in result.decisions if isinstance(d, SwitchDecision)
        ])

    def test_stale_direct_429_outcome_does_not_become_probe_error(self):
        entry = {
            "source": "direct",
            "direct_reason": "success",
            "observed_at": NOW - 100.0,
            "windows": [{"name": "fiveHour", "used_percent": 20.0,
                         "kind": "five_hour", "resets_at": NOW + 3600}],
            "call_outcomes": {"direct": {"reason": "http-429", "clock": {"wall": NOW - 1000}}},
        }
        self.assertIsNone(
            self.daemon._probe_error_from_reason(
                self.daemon._direct_outcome_reason(
                    entry, NOW, {"probing": {"directMinIntervalSeconds": 900}},
                )
            )
        )

    def test_real_429_blocks_probes_but_retries_usage_after_freshness(self):
        class Clock:
            def __init__(self, wall):
                self.wall = wall
                self.mono = wall
                self.boot_id = "test-boot"
                self.process_clock_id = "test-process"

            def now_wall(self):
                return self.wall

            def now_mono(self):
                return self.mono

        config = {"pollSeconds": 60, "probing": {
            "directMinIntervalSeconds": 900, "http429BackoffSeconds": 3600,
        }}
        state = self.daemon.default_state()
        key = self.daemon._provider_key("claude", "1")
        clock = Clock(NOW)
        calls = []

        def limited():
            calls.append("429")
            raise urllib.error.HTTPError("https://usage.test", 429, "limited", {}, None)

        with self.assertRaises(urllib.error.HTTPError):
            self.daemon.provider_call(state, key, "direct", NOW, config, None, limited, clock=clock)
        clock.wall += 60; clock.mono += 60
        denied_probe = self.daemon.provider_call(
            state, key, "identity", clock.wall, config, None,
            lambda: calls.append("identity"), clock=clock,
        )
        denied_usage = self.daemon.provider_call(
            state, key, "direct", clock.wall, config, None,
            lambda: calls.append("too-early"), clock=clock,
        )
        self.assertFalse(denied_probe.attempted)
        self.assertFalse(denied_usage.attempted)
        self.assertEqual(["429"], calls)
        clock.wall = NOW + config["probing"]["http429BackoffSeconds"]
        clock.mono = clock.wall
        retried = self.daemon.provider_call(
            state, key, "direct", clock.wall, config, None,
            lambda: calls.append("usage") or "ok", clock=clock,
        )
        self.assertTrue(retried.attempted)
        self.assertEqual(["429", "usage"], calls)

    def test_retry_after_seconds_and_http_date_hold_the_same_usage_endpoint(self):
        class Clock:
            def __init__(self, wall):
                self.wall = self.mono = wall
                self.boot_id = "test-boot"
                self.process_clock_id = "test-process"
            def now_wall(self): return self.wall
            def now_mono(self): return self.mono

        config = {"pollSeconds": 60, "probing": {
            "directMinIntervalSeconds": 900, "http429BackoffSeconds": 60,
        }}
        self.assertEqual(60.0, self.daemon._probing_config(config)["http429BackoffSeconds"])
        state = self.daemon.default_state()
        key = self.daemon._provider_key("claude", "1")
        clock = Clock(NOW)
        headers = Message(); headers["Retry-After"] = "1800"
        with self.assertRaises(urllib.error.HTTPError):
            self.daemon.provider_call(
                state, key, "direct", NOW, config, None,
                lambda: (_ for _ in ()).throw(
                    urllib.error.HTTPError("https://usage.test", 429, "limited", headers, None)
                ), clock=clock,
            )
        clock.wall = clock.mono = NOW + self.daemon.observation_freshness_seconds(config, "claude")
        held = self.daemon.provider_call(
            state, key, "direct", clock.wall, config, None, lambda: "unexpected",
            force=True, clock=clock,
        )
        self.assertFalse(held.attempted)
        self.assertEqual("retry-after", held.reason)
        clock.wall = clock.mono = NOW + 1800.0
        allowed = self.daemon.provider_call(
            state, key, "direct", clock.wall, config, None, lambda: "ok", clock=clock,
        )
        self.assertTrue(allowed.attempted)

        date_headers = Message()
        date_headers["Retry-After"] = self.daemon.email.utils.format_datetime(
            datetime.fromtimestamp(NOW + 60.0, timezone.utc), usegmt=True,
        )
        self.assertEqual(
            60.0,
            self.daemon._retry_after_seconds(
                urllib.error.HTTPError("https://usage.test", 429, "limited", date_headers, None), NOW,
            ),
        )
