#!/usr/bin/env python3
"""Linux-only unit coverage for subswitchd collection seams."""

import ast
import base64
import contextlib
from datetime import datetime, timezone
import hashlib
import http.server
import importlib
import inspect
import io
import json
import os
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from zoneinfo import ZoneInfo
from unittest.mock import ANY, patch

from tests.provider_network_guard import ProviderNetworkBypassError
import tests.network_guard_bootstrap  # noqa: F401,E402

REPO_ROOT = Path(__file__).resolve().parents[1]
DAEMON_DIR = REPO_ROOT / "daemon"
FIXTURE_DIR = REPO_ROOT / "tests" / "fixtures"
if str(DAEMON_DIR) not in sys.path:
    sys.path.insert(0, str(DAEMON_DIR))


class Response:
    def __init__(self, payload):
        self.payload = payload

    def read(self):
        return json.dumps(self.payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class SubswitchdTestCase(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.config_root = Path(self.tempdir.name) / "config"
        self.env = patch.dict(os.environ, {
            "SUBSWITCH_CONFIG_HOME": str(self.config_root),
            "SUBSWITCH_COORD_LOG": str(self.config_root / "coord.log"),
            "SUBSWITCH_TEST_SUITE": "1",
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        previous_daemon = sys.modules.get("subswitchd")

        def restore_daemon_module():
            if previous_daemon is None:
                sys.modules.pop("subswitchd", None)
            else:
                sys.modules["subswitchd"] = previous_daemon

        self.addCleanup(restore_daemon_module)
        sys.modules.pop("subswitchd", None)
        self.d = importlib.import_module("subswitchd")
        self.daemon = self.d
        self.d._CLAUDE_PROFILE_CACHE.clear()
        self.log = self.d.Log(self.config_root / "test.log")
        self.inventory_source = lambda: {}

    def claude_payload(self, **account):
        base = {
            "number": 1,
            "active": True,
            "email": "one@example.test",
            "organizationUuid": "org-one",
            "usageStatus": "ok",
            "usageAgeSeconds": 0,
            "usage": {
                "fiveHour": {"pct": 12.5, "resetsAt": "2026-08-27T18:00:00Z"},
                "sevenDay": {"pct": 34.0, "resetsAt": "2026-09-01T00:00:00Z"},
                "scoped": [{"name": "model-specific-window", "pct": 8.0,
                            "resetsAt": "2026-09-01T00:00:00Z"}],
            },
        }
        base.update(account)
        return {"schemaVersion": 1, "activeAccountNumber": 1, "accounts": [base]}

    def claude_collect(self, payload, config=None, state=None, now=1000.0):
        state = state or self.d.default_state()
        with patch.object(self.d, "run_command", return_value=(0, json.dumps(payload), "")) as command:
            result = self.d.collect_claude(config or {"directFallback": False}, now, self.log, state)
        self.d.guard_claude_identities(
            state, now, self.log,
            bool((config or {}).get("_notifyEnabled", True)),
        )
        return result, command

    def direct_claude_collect(
        self, payload, config, state, now, clock=None, probe_slots=None
    ):
        state["claudeTelemetry"] = {"at": now, "payload": payload}
        selected = probe_slots
        if selected is None:
            selected = [
                str(account.get("number"))
                for account in payload.get("accounts", [])
                if isinstance(account, dict) and account.get("number") is not None
            ]
            active = payload.get("activeAccountNumber")
            if active is not None and str(active) not in selected:
                selected.append(str(active))
        scheduler_clock = clock or FakeSchedulerClock(now, now, "linux-test-boot")
        scheduler_clock.wall = float(now)
        return self.d.collect_claude(
            config,
            now,
            self.log,
            state,
            telemetry=False,
            runtime_config={
                "host": {"role": "server"},
                "probing": {
                    "directMinIntervalSeconds": 900,
                    "http429BackoffSeconds": 3600,
                },
            },
            probe_slots=selected,
            clock=scheduler_clock,
        )

    def verified_claude_owner(self, token, now, state, slot, config=None, *args, **kwargs):
        """A realistic identity double includes the token-bound provider proof."""
        del args, kwargs
        name = {"1": "one", "2": "two", "3": "three"}.get(str(slot), str(slot))
        email = name + "@example.test"
        self.d._record_claude_lane_verified_profile(
            state, config or {}, str(slot), token,
            {"account": {"email": email, "organizationUuid": "org-" + name}}, now,
        )
        return email

    def seed_claude_identity(self, state, home, email="one@example.test", org="org-one"):
        token = json.loads((home / ".credentials.json").read_text())["claudeAiOauth"]["accessToken"]
        state.setdefault("claudeVerifiedProfiles", {})["1"] = {
            "email": email, "organizationUuid": org,
            "accessTokenDigest": hashlib.sha256(token.encode()).hexdigest(),
        }

    def codex_home(self, name="codex", account="acct-1"):
        home = Path(self.tempdir.name) / name
        home.mkdir()
        os.chmod(home, 0o700)
        token_payload = base64.urlsafe_b64encode(json.dumps({"email": "one@example.test"}).encode()).decode().rstrip("=")
        (home / "auth.json").write_text(json.dumps({"tokens": {
            "access_token": "access-only", "account_id": account,
            "id_token": "x.%s.x" % token_payload,
        }}))
        os.chmod(home / "auth.json", 0o600)
        return home

    def codex_config(self, homes):
        return {"homes": [str(home) for home in homes]}

    @staticmethod
    def _claude_usage_response(weekly=20.0):
        return Response({
            "five_hour": {
                "utilization": 10.0,
                "resets_at": "2099-01-01T00:00:00Z",
            },
            "seven_day": {
                "utilization": weekly,
                "resets_at": "2099-01-08T00:00:00Z",
            },
        })

    @staticmethod
    def _codex_usage_response(weekly=10.0):
        return Response({"rate_limit": {
            "allowed": True,
            "primary_window": {
                "used_percent": weekly,
                "limit_window_seconds": 604800,
            },
        }})

    def _tick_home(self, name):
        home = Path(self.tempdir.name) / name
        home.mkdir()
        os.chmod(home, 0o700)
        claims = {
            "email": "%s@example.test" % name,
            "https://api.openai.com/auth": {
                "chatgpt_account_id": "acct-%s" % name,
            },
        }
        payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
        (home / "auth.json").write_text(json.dumps({"tokens": {
            "account_id": "acct-%s" % name,
            "access_token": "access-%s" % name,
            "refresh_token": "refresh-%s" % name,
            "id_token": "h.%s.s" % payload,
        }}), encoding="utf-8")
        os.chmod(home / "auth.json", 0o600)
        return home.resolve()

    def _real_codex_tick(self, homes, state, clock, transport):
        self.d._DAEMON_PROCESS_TICKED = False
        self.config_root.mkdir(parents=True, exist_ok=True)
        (self.config_root / "codex-current").write_text(
            str(homes[0]) + "\n", encoding="utf-8"
        )
        self.d.STATE_PATH.write_text(json.dumps(state), encoding="utf-8")
        config = {
            "enforce": False, "notify": False, "pollSeconds": 60,
            "host": {"role": "server"},
            "alerts": {"rawClaudeProcesses": False},
            "dailyProof": {"enabled": False},
            "probing": {"directMinIntervalSeconds": 900},
            "claude": {"enabled": False},
            "codex": {
                "enabled": True,
                "homes": [str(home) for home in homes],
                "planGuard": False,
                "staleMaxSeconds": 30,
            },
        }
        with patch.object(
            self.d, "scan_codex_panes", return_value=[]
        ), patch.object(self.d.urllib.request, "urlopen", side_effect=transport):
            return self.d.tick(
                config, state, True, self.log, clock=clock,
                inventory_source=self.inventory_source,
            )

    def _real_claude_tick(self, payload, state, clock, transport):
        self.d._DAEMON_PROCESS_TICKED = False
        state["claudeTelemetry"] = {"at": clock.now_wall(), "payload": payload}
        self.d.STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        self.d.STATE_PATH.write_text(json.dumps(state), encoding="utf-8")
        config = {
            "enforce": False, "notify": False, "pollSeconds": 60,
            "host": {"role": "server"},
            "probing": {"directMinIntervalSeconds": 900},
            "alerts": {"rawClaudeProcesses": False},
            "dailyProof": {"enabled": False},
            "claude": {
                "enabled": True, "directFallback": True,
                "identityGuard": False, "planGuard": False,
                "staleMaxSeconds": 30,
            },
            "codex": {"enabled": False},
        }
        def owner(token, now, state, slot, config, *args, **kwargs):
            email = {"1": "one@example.test", "2": "two@example.test"}.get(str(slot))
            self.d._record_claude_lane_verified_profile(
                state, config, slot, token, {"account": {"email": email}}, now,
            )
            return email
        with patch.object(
            self.d, "_run_claude_roster", return_value=(0, json.dumps(payload), "")
        ), patch.object(
            self.d, "_claude_home_access_token",
            side_effect=lambda _config, slot, _now: "token-%s" % slot,
        ), patch.object(
            self.d, "_claude_token_email",
            side_effect=owner,
        ), patch.object(
            self.d.urllib.request, "urlopen", side_effect=transport
        ), patch.object(self.d, "scan_claude_panes", return_value=[]), patch.object(
            self.d, "scan_invisible_claude_accounts"
        ), patch.object(self.d, "scan_unusable_claude_fleet"):
            return self.d.tick(
                config, state, True, self.log, clock=clock,
                inventory_source=self.inventory_source,
            )

    @contextlib.contextmanager
    def capture_alert_deliveries(self):
        """Exercise real notify logic while replacing only host transports."""

        messages = []
        commands = []

        def command(arguments, *args, **kwargs):
            del args, kwargs
            commands.append(list(arguments))
            return 0, "", ""

        def whatsapp(message, *args, **kwargs):
            del args, kwargs
            messages.append(message)
            return True

        with patch.object(self.daemon, "run_command", side_effect=command), \
                patch.object(
                    self.daemon, "_whatsapp_alert", side_effect=whatsapp
                ):
            yield messages, commands


class SubswitchdTestCaseModuleIsolationTests(unittest.TestCase):
    def test_case_cleanup_restores_preexisting_daemon_module(self):
        original = importlib.import_module("subswitchd")

        class IsolatedCase(SubswitchdTestCase):
            def runTest(self):
                pass

        result = unittest.TestResult()
        try:
            IsolatedCase().run(result)
            self.assertTrue(result.wasSuccessful())
            self.assertIs(original, sys.modules.get("subswitchd"))
        finally:
            sys.modules["subswitchd"] = original


class StuckHeartbeatTests(SubswitchdTestCase):
    """Terminal STATUS failures become one bounded host heartbeat."""

    CLAUDE_STATUS = "● Login expired · Please run /login"
    CODEX_STATUS = "ERROR: You've hit your usage limit"

    def _pane(self, capture=None, agent_pid="101", agent_started_at=900.0,
              **overrides):
        pane = {
            "provider": "claude",
            "pane": "%stuck",
            "session": "forge-agent",
            "agentPid": agent_pid,
            "agentStartedAt": agent_started_at,
            "screenCapture": capture or (self.CLAUDE_STATUS + "\n❯\n"),
        }
        pane.update(overrides)
        return pane

    def _evaluate(self, state, now, panes, enabled=True, control_lock=None,
                  config=None):
        return self.daemon.evaluate_stuck_panes(
            config or {}, state, panes, now, self.log, enabled,
            hostname="host-test",
            control_lock=control_lock,
        )

    @staticmethod
    def _obligation(session_id, agent_pid="101", agent_started_at=900.0,
                    reason="shadow-lane-exchange", status="open"):
        return {
            "status": status,
            "sessionId": session_id,
            "agentPid": agent_pid,
            "agentStartedAt": agent_started_at,
            "reason": reason,
        }

    @staticmethod
    def _enforce_config(*, global_enforce=True, lane_mode="enforce"):
        return {
            "enforce": global_enforce,
            "watcher": {"resumeMode": "enforce"},
            "claude": {"laneMode": lane_mode},
        }

    def test_current_shadow_lane_obligation_reports_the_exchange_blocker_before_busy(self):
        session_id = "123e4567-e89b-12d3-a456-426614174000"
        state = self.daemon.default_state()
        state["claudePanes"]["%stuck"] = {
            "pendingBusy": True,
            "wallRecoveryObligation": self._obligation(session_id),
        }
        pane = self._pane(sessionId=session_id)

        self._evaluate(state, 1000.0, [pane], enabled=False,
                       config=self._enforce_config(lane_mode="shadow"))
        stuck = self._evaluate(state, 1600.0, [pane], enabled=False,
                               config=self._enforce_config(lane_mode="shadow"))

        self.assertEqual("enforce: deferred shadow-lane-exchange", stuck[0]["tried"])

    def test_current_eligibility_obligation_reports_its_concrete_blocker_before_busy(self):
        session_id = "123e4567-e89b-12d3-a456-426614174000"
        state = self.daemon.default_state()
        state["claudePanes"]["%stuck"] = {
            "pendingBusy": True,
            "wallRecoveryObligation": self._obligation(
                session_id, reason="no-idle-independent-all-model-donor",
            ),
        }
        pane = self._pane(sessionId=session_id)

        self._evaluate(state, 1000.0, [pane], enabled=False,
                       config=self._enforce_config())
        stuck = self._evaluate(state, 1600.0, [pane], enabled=False,
                               config=self._enforce_config())

        self.assertEqual(
            "enforce: deferred no-idle-independent-all-model-donor",
            stuck[0]["tried"],
        )

    def test_initial_wall_obligation_does_not_mask_the_action_blocker(self):
        session_id = "123e4567-e89b-12d3-a456-426614174000"
        pane = self._pane(sessionId=session_id)
        for details, expected in (
            ({"pendingBusy": True}, "enforce: deferred busy"),
            ({"resumeDeferredReason": "target-interactive-preferences-missing"},
             "enforce: deferred target-interactive-preferences-missing"),
            ({}, "enforce: no attempt"),
        ):
            with self.subTest(details=details):
                state = dict(details, wallRecoveryObligation=self._obligation(
                    session_id, reason="confirmed-current-wall"))
                self.assertEqual(expected, self.daemon._stuck_tried(
                    self._enforce_config(), state, pane))

    def test_stale_or_resolved_obligation_cannot_override_current_busy_status(self):
        session_id = "123e4567-e89b-12d3-a456-426614174000"
        config = self._enforce_config()
        for label, obligation, pane in (
            ("session", self._obligation("aaaaaaaa-aaaa-4aaa-aaaa-aaaaaaaaaaaa"),
             self._pane(sessionId=session_id)),
            ("pid", self._obligation(session_id, agent_pid="other"),
             self._pane(sessionId=session_id)),
            ("generation", self._obligation(session_id, agent_started_at=901.0),
             self._pane(sessionId=session_id)),
            ("resolved", self._obligation(session_id, status="resolved"),
             self._pane(sessionId=session_id)),
        ):
            with self.subTest(label=label):
                state = self.daemon.default_state()
                state["claudePanes"]["%stuck"] = {
                    "pendingBusy": True,
                    "wallRecoveryObligation": obligation,
                }
                self._evaluate(state, 1000.0, [pane], enabled=False, config=config)
                stuck = self._evaluate(state, 1600.0, [pane], enabled=False, config=config)
                self.assertEqual("enforce: deferred busy", stuck[0]["tried"])

    def test_sent_nudge_reports_pending_progress_not_deferred_action(self):
        session_id = "123e4567-e89b-12d3-a456-426614174000"
        state = dict(pendingBusy=True, wallRecoveryObligation=self._obligation(
            session_id, reason='awaiting-post-dispatch-transcript-progress'))
        self.assertEqual('enforce: sent; awaiting transcript progress',
                         self.daemon._stuck_tried(self._enforce_config(), state,
                                                  self._pane(sessionId=session_id)))

    def test_missing_root_global_gate_defaults_to_shadow(self):
        config = self._enforce_config()
        config.pop('enforce')
        self.assertEqual('shadow: would resume', self.daemon._stuck_tried(config, {}))

    def test_global_disabled_reports_the_effective_shadow_mode(self):
        session_id = "123e4567-e89b-12d3-a456-426614174000"
        state = self.daemon.default_state()
        state["claudePanes"]["%stuck"] = {
            "pendingBusy": True,
            "wallRecoveryObligation": self._obligation(session_id),
        }
        pane = self._pane(sessionId=session_id)
        config = self._enforce_config(global_enforce=False, lane_mode="shadow")

        self._evaluate(state, 1000.0, [pane], enabled=False, config=config)
        stuck = self._evaluate(state, 1600.0, [pane], enabled=False, config=config)

        self.assertEqual("shadow: would resume", stuck[0]["tried"])

    def test_exact_status_for_eleven_minutes_sends_heartbeat_and_counts(self):
        state = self.daemon.default_state()
        with self.capture_alert_deliveries() as (messages, _):
            self.assertEqual([], self._evaluate(state, 1_000.0, [self._pane()]))
            stuck = self._evaluate(state, 1_661.0, [self._pane()])

        self.assertEqual(1, len(stuck))
        self.assertEqual(1, len(messages))
        self.assertEqual(
            "host=host-test stuck=1: forge-agent(Login expired · Please run /login, "
            "11m, tried=shadow: would resume)",
            messages[0],
        )
        self.assertLessEqual(len(messages[0]), 400)
        self.assertEqual(1, state["operationalCounters"]["stuck_panes_now"])
        self.assertEqual(1, state["operationalCounters"]["stuck_heartbeats_sent"])
        self.assertEqual(0, state["operationalCounters"]["stuck_resolved"])
        self.assertEqual(1_661.0, state["lastStuckHeartbeatAt"])

    def test_exact_seeded_ten_minute_threshold_is_stuck(self):
        """The contractual boundary is inclusive: exactly 600 seconds ages in."""

        state = self.daemon.default_state()
        self.assertEqual([], self._evaluate(
            state, 1_000.0, [self._pane()], enabled=False,
        ))

        stuck = self._evaluate(state, 1_600.0, [self._pane()], enabled=False)

        self.assertEqual(1, len(stuck))
        self.assertTrue(stuck[0]["stuck"])
        self.assertEqual(10, stuck[0]["ageMinutes"])

    def test_heartbeat_waits_a_full_hour_even_when_stuck_set_changes(self):
        state = self.daemon.default_state()
        first = self._pane()
        second = {
            "provider": "codex", "pane": "%other", "session": "codex-agent",
            "screenCapture": self.CODEX_STATUS + "\n›\n",
        }
        with self.capture_alert_deliveries() as (messages, _):
            self._evaluate(state, 1_000.0, [first])
            self._evaluate(state, 1_661.0, [first])
            state = self.daemon.merge_state(
                self.daemon.load_json(self.daemon.STATE_PATH, {})
            )
            self._evaluate(state, 2_000.0, [first, second])
            self._evaluate(state, 3_461.0, [first, second])
            self.assertEqual(1, len(messages))
            self._evaluate(state, 5_261.0, [first, second])

        self.assertEqual(2, len(messages))
        self.assertIn("stuck=2:", messages[1])
        self.assertEqual(2, state["operationalCounters"]["stuck_heartbeats_sent"])

    def test_heartbeat_latch_is_persisted_before_delivery(self):
        state = self.daemon.default_state()
        self._evaluate(state, 1_000.0, [self._pane()], enabled=False)
        control_lock = self.daemon.acquire_control_lock()
        try:
            with patch.object(
                self.daemon, "notify", side_effect=SystemExit("crash before delivery")
            ), self.assertRaisesRegex(SystemExit, "crash before delivery"):
                self._evaluate(
                    state, 1_661.0, [self._pane()], control_lock=control_lock
                )
        finally:
            self.daemon.release_control_lock(control_lock)
        restarted = self.daemon.merge_state(
            self.daemon.load_json(self.daemon.STATE_PATH, {})
        )
        self.assertEqual(1_661.0, restarted["lastStuckHeartbeatAt"])
        with self.capture_alert_deliveries() as (messages, _):
            current = self._evaluate(restarted, 1_700.0, [self._pane()])
        self.assertEqual(1, len(current))
        self.assertEqual([], messages)

    def test_once_dry_run_logs_aged_heartbeat_without_delivery(self):
        state = self.daemon.default_state()
        self._evaluate(state, 1_000.0, [self._pane()], enabled=False)
        self.daemon.atomic_write(
            self.daemon.STATE_PATH,
            json.dumps(state, indent=2, sort_keys=True) + "\n",
        )
        config = {
            "notify": True,
            "claude": {"enabled": False},
            "codex": {"enabled": False},
        }

        def fake_tick(_config, loaded, _dry_run, log, *_args, **kwargs):
            self.daemon.evaluate_stuck_panes(
                config, loaded, [self._pane()], 1_661.0, log,
                kwargs.get("notifications_enabled", True), hostname="host-test",
            )
            return {"at": "test", "enforce": False, "decisions": []}

        self.daemon.STOP_REQUESTED = False
        with self.capture_alert_deliveries() as (messages, _), patch.object(
            self.daemon, "ensure_config", return_value=config
        ), patch.object(self.daemon, "tick", side_effect=fake_tick), patch.object(
            self.daemon.signal, "signal"
        ), contextlib.redirect_stdout(io.StringIO()):
            code = self.daemon.main(["--once", "--dry-run"])
        self.assertEqual(0, code)
        self.assertEqual([], messages)
        self.assertIn(
            "STUCK HEARTBEAT LOG-ONLY panes=1",
            (self.config_root / "logs" / "subswitchd.log").read_text(),
        )

    def test_signature_inside_agent_prose_is_not_a_status(self):
        state = self.daemon.default_state()
        pane = self._pane(
            "I diagnosed ● Login expired · Please run /login in the pane output.\n❯\n"
        )
        with self.capture_alert_deliveries() as (messages, _):
            self._evaluate(state, 1_000.0, [pane])
            self.assertEqual([], self._evaluate(state, 2_000.0, [pane]))

        self.assertEqual([], messages)
        self.assertEqual({}, state["stuckPanes"])
        self.assertEqual(0, state["operationalCounters"]["stuck_panes_now"])

    def test_signature_during_tool_activity_without_final_prompt_is_not_status(self):
        state = self.daemon.default_state()
        pane = self._pane(self.CLAUDE_STATUS + "\n")
        self._evaluate(state, 1_000.0, [pane], enabled=False)
        current = self._evaluate(state, 1_661.0, [pane], enabled=False)
        self.assertEqual([], current)
        self.assertEqual({}, state["stuckPanes"])

    def test_screen_change_resolves_stuck_fingerprint_without_heartbeat(self):
        state = self.daemon.default_state()
        self._evaluate(state, 1_000.0, [self._pane()], enabled=False)
        self.assertEqual(1, len(
            self._evaluate(state, 1_661.0, [self._pane()], enabled=False)
        ))
        with self.capture_alert_deliveries() as (messages, _):
            current = self._evaluate(
                state, 1_700.0, [self._pane("Operator resumed this pane\n❯\n")]
            )

        self.assertEqual([], current)
        self.assertEqual([], messages)
        self.assertEqual({}, state["stuckPanes"])
        self.assertEqual(0, state["operationalCounters"]["stuck_panes_now"])
        self.assertEqual(1, state["operationalCounters"]["stuck_resolved"])

    def test_new_process_same_pane_and_status_resolves_old_and_restarts_age(self):
        state = self.daemon.default_state()
        old = self._pane(agent_pid="101", agent_started_at=900.0)
        self._evaluate(state, 1_000.0, [old], enabled=False)
        self.assertEqual(1, len(self._evaluate(state, 1_661.0, [old], enabled=False)))
        old_fingerprint = state["stuckPanes"]["claude:%stuck"]["fingerprint"]
        respawned = self._pane(agent_pid="202", agent_started_at=1_690.0)
        current = self._evaluate(state, 1_700.0, [respawned], enabled=False)
        record = state["stuckPanes"]["claude:%stuck"]
        self.assertEqual([], current)
        self.assertNotEqual(old_fingerprint, record["fingerprint"])
        self.assertEqual(1_700.0, record["stuckSince"])
        self.assertEqual(1, state["operationalCounters"]["stuck_resolved"])

    def test_resume_attempt_since_fingerprint_appeared_is_not_counted(self):
        state = self.daemon.default_state()
        self._evaluate(state, 1_000.0, [self._pane()], enabled=False)
        record = state["stuckPanes"]["claude:%stuck"]
        pane_state = state["claudePanes"].setdefault("%stuck", {})
        pane_state["resumeAttemptFingerprint"] = record["fingerprint"]
        pane_state["resumeAttempts"] = {
            "session-id": {"timestamps": [1_300.0], "lastAttemptAt": 1_300.0}
        }
        with self.capture_alert_deliveries() as (messages, _):
            current = self._evaluate(state, 1_700.0, [self._pane()])

        self.assertEqual([], current)
        self.assertEqual([], messages)
        self.assertEqual(0, state["operationalCounters"]["stuck_panes_now"])
        self.assertEqual(0, state["operationalCounters"]["stuck_resolved"])

    def test_nothing_stuck_is_silent_and_daily_proof_reports_zero(self):
        state = self.daemon.default_state()
        with self.capture_alert_deliveries() as (messages, _):
            self.assertEqual([], self._evaluate(state, 1_000.0, []))
        self.assertEqual([], messages)
        proof = self.daemon.daily_proof_line(
            {}, state, {},
            {"raw_claude_processes": 0, "unregistered_claude_panes": 0},
            "claude", 1_000.0, "2026-09-03", hostname="host-test",
        )
        self.assertIn("stuck=0", proof)

    def test_stuck_control_json_reads_current_list_under_control_lock(self):
        state = self.daemon.default_state()
        state["stuckPanes"] = {
            "claude:%one": {
                "provider": "claude", "pane": "%one", "session": "forge-one",
                "cause": "Usage limit reached", "stuckSince": 100.0,
                "fingerprint": "abc", "stuck": True, "tried": "shadow: would resume",
            },
            "codex:%tracking": {
                "provider": "codex", "pane": "%tracking", "session": "codex-two",
                "cause": "You've hit your usage limit", "stuckSince": 900.0,
                "fingerprint": "def", "stuck": False, "tried": "resume pending",
            },
        }
        handle = unittest.mock.Mock()
        with patch.object(self.daemon, "acquire_control_lock", return_value=handle) as acquire, \
                patch.object(self.daemon, "release_control_lock") as release, \
                patch.object(self.daemon, "load_json", return_value=state), \
                contextlib.redirect_stdout(io.StringIO()) as stdout:
            code = self.daemon.control_main(["stuck", "--json"])

        self.assertEqual(0, code)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(1, payload["count"])
        self.assertEqual("forge-one", payload["stuck"][0]["session"])
        self.assertEqual(
            {"session", "pane", "cause", "since", "ageMinutes", "tried"},
            set(payload["stuck"][0]),
        )
        acquire.assert_called_once_with(timeout_seconds=ANY)
        release.assert_called_once_with(handle)

    def test_stuck_control_returns_bounded_busy(self):
        with patch.object(
            self.daemon, "acquire_control_lock", return_value=None
        ) as acquire, contextlib.redirect_stdout(io.StringIO()) as stdout:
            code = self.daemon.control_main(["stuck", "--json"])

        self.assertEqual(75, code)
        self.assertEqual('{"status":"busy"}\n', stdout.getvalue())
        acquire.assert_called_once_with(timeout_seconds=ANY)

    def test_stuck_control_real_lock_wait_is_bounded(self):
        handle = self.daemon.acquire_control_lock()
        started = time.monotonic()
        try:
            with contextlib.redirect_stdout(io.StringIO()) as stdout:
                code = self.daemon.control_stuck(json_output=True)
        finally:
            self.daemon.release_control_lock(handle)

        self.assertEqual(75, code)
        self.assertEqual('{"status":"busy"}\n', stdout.getvalue())
        self.assertLess(time.monotonic() - started, 1.5)

    def test_heartbeat_truncates_with_an_exact_omitted_count(self):
        stuck = [
            {
                "session": "agent-%02d-with-a-deliberately-long-session-name" % index,
                "pane": "%%%d" % index,
                "cause": "Goal cleared after an unrecoverable error (authentication failed)",
                "ageMinutes": 99,
                "tried": "shadow: would resume",
            }
            for index in range(12)
        ]
        line = self.daemon._heartbeat_text("host-test", stuck)
        self.assertLessEqual(len(line), 400)
        self.assertRegex(line, r" \+\d+ more$")
        omitted = int(line.rsplit(" +", 1)[1].split()[0])
        self.assertEqual(12, line.count("tried=") + omitted)

    def test_repeated_fake_tmux_scan_keeps_inventory_for_heartbeat(self):
        state = self.daemon.default_state()
        inventory = {
            "90": {
                "parent": "1", "argv": ["codex"], "executable": "codex",
                "environment": ["CODEX_HOME=/tmp/codex-home"],
            }
        }
        messages = []

        def command(arguments, **_kwargs):
            if arguments[:2] == ["tmux", "list-panes"]:
                return 0, "%1\tcodex\t90\t100\tinc45-agent\n", ""
            if arguments[:2] == ["tmux", "capture-pane"]:
                return 0, self.CODEX_STATUS + "\n›\n", ""
            return 0, "", ""

        with patch.object(self.daemon, "run_command", side_effect=command), \
                patch.object(
                    self.daemon, "_whatsapp_alert",
                    side_effect=lambda message, *_args: messages.append(message) or True,
                ):
            for now in (1_000.0, 1_661.0):
                panes = []
                self.daemon.scan_codex_panes(
                    state, now, self.log, inventory_source=lambda: inventory,
                    pane_inventory=panes,
                )
                self.daemon.evaluate_stuck_panes(
                    {}, state, [{**pane, "provider": "codex"} for pane in panes],
                    now, self.log, True, hostname="host-test",
                )

        self.assertEqual(1, len(messages))
        self.assertIn("inc45-agent(You've hit your usage limit, 11m", messages[0])


class ClaudeWallRuntimeTests(SubswitchdTestCase):
    """A Claude TUI banner is provider evidence, never a transport 429."""

    UUID = "123e4567-e89b-12d3-a456-426614174000"

    def _pane_listing(self):
        return "%9\t77\tclaude\t100\tforge\tshell-1\t/work\t@1\n"

    def test_active_home_banner_is_a_wall_with_a_zoned_reset(self):
        state = self.daemon.default_state()
        capture = (
            "You've hit your session limit · resets 11:30am (Europe/Berlin)\n"
            "/usage-credits to finish what you're working on.\n❯\n"
        )

        def command(arguments, **kwargs):
            if len(arguments) > 1 and arguments[1] == "list-panes":
                return 0, self._pane_listing(), ""
            if arguments[:2] == ["tmux", "capture-pane"]:
                return 0, capture, ""
            self.assertIn("forge-registry-update", arguments[0])
            return 0, "", ""

        info = {"home": "/claude/active", "sessionId": self.UUID,
                "sessionIdSource": "argv", "pids": ["77"]}
        with patch.object(self.daemon, "run_command", side_effect=command), \
             patch.object(self.daemon, "_pane_claude_info", return_value=info), \
             patch.object(self.daemon, "_claude_process_argv", return_value=None):
            hits = self.daemon.scan_claude_panes(state, 1780300000.0, self.log)
        self.assertEqual(1, len(hits))
        self.assertEqual("/claude/active", hits[0]["home"])
        self.assertIsInstance(hits[0]["resetsAt"], float)
        self.assertGreater(hits[0]["resetsAt"], 1780300000.0)

    def test_malformed_banner_is_not_provider_wall_evidence(self):
        state = self.daemon.default_state()

        def command(arguments, **kwargs):
            if arguments[1] == "list-panes":
                return 0, self._pane_listing(), ""
            return 0, "HTTP 429 while checking usage\n", ""

        with patch.object(self.daemon, "run_command", side_effect=command), \
             patch.object(self.daemon, "_pane_claude_info", return_value={
                 "home": "/claude/active", "pids": ["77"]
             }):
            self.assertEqual([], self.daemon.scan_claude_panes(state, 1000.0, self.log))

    def test_shell_foreground_never_turns_echoed_banner_into_wall_evidence(self):
        state = self.daemon.default_state()
        listing = "%9\t77\tbash\t100\tforge\tshell-1\t/work\t@1\n"
        with patch.object(
            self.daemon, "run_command",
            return_value=(0, listing, ""),
        ), patch.object(self.daemon, "_pane_claude_info") as process_info:
            self.assertEqual([], self.daemon.scan_claude_panes(
                state, 1000.0, self.log
            ))
        # A Forge shell is first checked for its exact wrapper receipt, then
        # rejected without capture when that receipt is absent.  This retains
        # the no-echoed-banner safety assertion while covering the current
        # process-first admission order.
        process_info.assert_called_once_with("77", {})

    def test_banner_matcher_is_provider_anchored_and_limited_to_last_twelve_lines(self):
        helper = "/usage-credits to finish what you're working on."
        positives = (
            "You've hit your session limit · resets 4:30pm (Europe/Berlin)\n" + helper,
            "└ YOU’VE HIT YOUR USAGE LIMIT · RESETS 4:30PM (EUROPE/BERLIN)\n"
            "└ /usage-credits to finish what you’re working on.",
        )
        for text in positives:
            with self.subTest(text=text):
                self.assertIsNotNone(self.daemon.claude_limit_fingerprint(text, 20, 1000.0))
        negatives = (
            "You've hit your fake limit",
            "grep \"You've hit your usage limit\" transcript",
            "You've hit your session limit",
            "You've reached your weekly limit",
            "> You've hit your session limit",
            "You've hit your usage limit · resets 4:30pm (Europe/Berlin)",
        )
        for text in negatives:
            with self.subTest(text=text):
                self.assertIsNone(self.daemon.claude_limit_fingerprint(text, 20, 1000.0))
        old = (
            "You've hit your usage limit · resets 4:30pm (Europe/Berlin)\n"
            + helper + "\n" + "\n".join("line-%d" % n for n in range(12))
        )
        self.assertIsNone(self.daemon.claude_limit_fingerprint(old, 100, 1000.0))

    def test_auth_signature_requires_exact_bullet_idle_and_is_one_shot(self):
        state = self.daemon.default_state()
        captures = iter((
            "Resume note: agent discussed Login expired · Please run /login in prose\n❯\n",
            "● Login expired · Please run /login\n❯\n",
            "● Login expired · Please run /login\n❯\n",
        ))

        def command(arguments, **_kwargs):
            if arguments[1] == "list-panes":
                return 0, self._pane_listing(), ""
            return 0, next(captures), ""

        info = {
            "home": "/claude/active", "pids": ["77"], "claudePid": "77",
            "directChildPids": [],
        }
        with patch.object(self.daemon, "run_command", side_effect=command), \
             patch.object(self.daemon, "_pane_claude_info", return_value=info), \
             patch.object(self.daemon, "claude_live_uuid", return_value=("", None)):
            prose = self.daemon.scan_claude_panes(state, 1000.0, self.log)
            exact = self.daemon.scan_claude_panes(state, 1001.0, self.log)
            repeated = self.daemon.scan_claude_panes(state, 1002.0, self.log)

        self.assertEqual([], prose)
        self.assertEqual(1, len(exact))
        self.assertTrue(exact[0]["authDead"])
        self.assertEqual([], repeated)

    def test_reset_parser_table_and_bounded_unparsed_default(self):
        from zoneinfo import ZoneInfo

        now = datetime(2026, 9, 2, 12, 0, tzinfo=timezone.utc).timestamp()
        cases = (
            ("You've hit your session limit; resets 4:30pm (Europe/Berlin)",
             datetime(2026, 9, 2, 16, 30, tzinfo=ZoneInfo("Europe/Berlin")).timestamp()),
            ("You've hit your usage limit; resets at 4:30pm (America/Mexico_City)",
             datetime(2026, 9, 2, 16, 30, tzinfo=ZoneInfo("America/Mexico_City")).timestamp()),
            ("You've hit your 5-hour limit; resets in 2h 15m", now + 2 * 3600 + 15 * 60),
            ("You've hit your session limit; resets in 45 minutes", now + 45 * 60),
            ("You've reached your weekly limit; resets Sep 7 at 4:30am (UTC)",
             datetime(2026, 9, 7, 4, 30, tzinfo=timezone.utc).timestamp()),
            ("You've reached your 7-day limit; resets tomorrow at 4:30am (UTC)",
             datetime(2026, 9, 3, 4, 30, tzinfo=timezone.utc).timestamp()),
            ("You've reached your weekly limit; resets next Monday at 4:30am (UTC)",
             datetime(2026, 9, 7, 4, 30, tzinfo=timezone.utc).timestamp()),
        )
        for capture, expected in cases:
            with self.subTest(capture=capture):
                self.assertEqual(expected, self.daemon._parse_claude_reset_text(capture, now))
        product = (
            "You've hit your session limit · resets 4:30pm (Europe/Berlin)\n"
            "/usage-credits to finish what you're working on.\n"
        )
        self.assertEqual(
            cases[0][1],
            self.daemon.claude_limit_reset_at(product, now, self.log),
        )

    def test_answered_historical_banner_is_not_wall_evidence(self):
        capture = "You've hit your weekly limit\n⏺ Continued successfully\n"
        self.assertIsNone(self.daemon.claude_limit_fingerprint(capture, 100, 1000.0))

    def test_raw_file_banner_followed_by_assistant_output_is_not_wall_evidence(self):
        capture = (
            REPO_ROOT / "tests" / "fixtures" / "claude-raw-banner-output.txt"
        ).read_text(encoding="utf-8")
        state = self.daemon.default_state()

        def command(arguments, **_kwargs):
            if arguments[1] == "list-panes":
                return 0, self._pane_listing(), ""
            if arguments[1] == "capture-pane":
                return 0, capture, ""
            return 0, "", ""

        with patch.object(self.daemon, "run_command", side_effect=command), \
             patch.object(self.daemon, "_pane_claude_info", return_value={
                 "home": "/claude/active", "pids": ["77"],
             }):
            self.assertEqual([], self.daemon.scan_claude_panes(
                state, 1000.0, self.log
            ))

    def test_exact_banner_with_parsed_reset_reaches_tier_b_immediately(self):
        capture = (
            REPO_ROOT / "tests" / "fixtures" / "claude-two-sample-banner.txt"
        ).read_text(encoding="utf-8")
        state = self.daemon.default_state()

        def command(arguments, **_kwargs):
            if arguments[1] == "list-panes":
                return 0, self._pane_listing(), ""
            if arguments[1] == "capture-pane":
                return 0, capture, ""
            return 0, "", ""

        with patch.object(self.daemon, "run_command", side_effect=command), \
             patch.object(self.daemon, "_pane_claude_info", return_value={
                 "home": "/claude/active", "pids": ["77"],
             }), patch.object(
                 self.daemon, "claude_live_uuid", return_value=("", None)
             ):
            first = self.daemon.scan_claude_panes(state, 1000.0, self.log)
            second = self.daemon.scan_claude_panes(state, 1001.0, self.log)
        self.assertEqual(1, len(first))
        self.assertTrue(first[0]["lastResortConfirmed"])
        self.assertTrue(second[0]["lastResortConfirmed"])

    def test_adjacent_parseable_reset_reaches_tier_b_on_first_sample(self):
        capture = (
            "You've hit your usage limit · resets 4:30pm (Europe/Berlin)\n"
            "/usage-credits to finish what you're working on.\n"
        )
        state = self.daemon.default_state()

        def command(arguments, **_kwargs):
            if arguments[1] == "list-panes":
                return 0, self._pane_listing(), ""
            if arguments[1] == "capture-pane":
                return 0, capture, ""
            return 0, "", ""

        with patch.object(self.daemon, "run_command", side_effect=command), \
             patch.object(self.daemon, "_pane_claude_info", return_value={
                 "home": "/claude/active", "pids": ["77"],
             }), patch.object(
                 self.daemon, "claude_live_uuid", return_value=("", None)
             ):
            hits = self.daemon.scan_claude_panes(state, 1000.0, self.log)
        self.assertEqual(1, len(hits))
        self.assertTrue(hits[0]["lastResortConfirmed"])
        self.assertGreater(hits[0]["resetsAt"], 1000.0)

    def test_unanswered_banner_retries_and_registry_fallback_logs_its_source(self):
        state = self.daemon.default_state()
        capture = (
            "You've hit your usage limit · resets 4:30pm (Europe/Berlin)\n"
            "/usage-credits to finish what you're working on.\n"
        )
        registry = Path(self.tempdir.name) / "registry.tsv"
        registry.write_text("forge\tshell-1\t/work\t%s\n" % self.UUID)

        def command(arguments, **kwargs):
            if len(arguments) > 1 and arguments[1] == "list-panes":
                return 0, self._pane_listing(), ""
            if arguments[:2] == ["tmux", "capture-pane"]:
                return 0, capture, ""
            return 0, "", ""

        info = {"home": "/claude/active", "pids": ["77"]}
        with patch.object(self.daemon, "run_command", side_effect=command), \
             patch.object(self.daemon, "_pane_claude_info", return_value=info):
            self.assertEqual(1, len(self.daemon.scan_claude_panes(state, 1000.0, self.log)))
            self.assertEqual(1, len(self.daemon.scan_claude_panes(state, 1001.0, self.log)))
        source, found = self.daemon.claude_resume_uuid(
            {"pane": "%9", "pids": [], "home": "/claude/active", "session": "forge",
             "window": "shell-1", "cwd": "/work"},
            {"registryPath": str(registry)}, self.log,
        )
        self.assertEqual(("registry", self.UUID), (source, found))
        self.assertIn("source=registry", self.log.path.read_text())

    def test_registry_uuid_never_authorizes_destructive_resume(self):
        first, second = (Path(self.tempdir.name) / value for value in ("one", "two"))
        first.mkdir(); second.mkdir()
        hit = {
            "pane": "%1", "pids": ["7"], "claudePid": "7", "home": str(first),
            "accountId": "1", "session": "forge", "window": "one",
            "windowId": "@1", "cwd": "/tmp",
        }
        result = self.daemon.PolicyResult((), self.daemon.PolicyState(), (
            self.daemon.AccountEvaluation(
                "1", True, float("inf"), 100.0, True,
                five_hour_percent=100.0, universal_blocked=True,
            ),
            self.daemon.AccountEvaluation(
                "2", True, 0.1, 10.0, False, five_hour_percent=10.0,
            ),
        ))
        with patch.object(
            self.daemon, "claude_resume_uuid", return_value=("registry", self.UUID)
        ), patch.object(self.daemon, "run_command") as command:
            self.daemon.resume_claude_panes(
                [hit], result,
                {"homes": [str(first), str(second)], "watcher": {"autoResume": True}},
                self.daemon.default_state(), 1000.0, True, self.log,
                landed_account="2",
            )
        command.assert_not_called()

    def test_historical_banner_stops_being_wall_evidence_at_its_reset(self):
        state = self.daemon.default_state()
        capture = (
            "You've hit your session limit · resets 4:30pm (Europe/Berlin)\n"
            "/usage-credits to finish what you're working on.\n"
        )
        fingerprint = self.daemon.claude_limit_fingerprint(capture, 100, 1000.0)
        state["claudePanes"]["%9"] = {
            "messageFingerprint": fingerprint,
            "wallFingerprint": fingerprint,
            "wallAccountId": "1",
            "wallIncidentSubject": "1",
            "wallResetsAt": 999.0,
        }

        def command(arguments, **kwargs):
            if arguments[1] == "list-panes":
                return 0, self._pane_listing(), ""
            return 0, capture, ""

        with patch.object(self.daemon, "run_command", side_effect=command), \
             patch.object(self.daemon, "_pane_claude_info", return_value={
                 "home": "/claude/active", "pids": ["77"],
             }):
            self.assertEqual([], self.daemon.scan_claude_panes(
                state, 1000.0, self.log
            ))
        self.assertEqual(1, len(state["wallHitTombstones"]))
        self.assertEqual(
            {
                "tombstonedAt": 1000.0,
                "reason": "parsed-banner",
                "consumed": [{
                    "fingerprint": fingerprint,
                    "observedAt": 1000.0,
                }],
            },
            next(iter(state["wallHitTombstones"].values())),
        )
        self.assertNotIn(
            "expiredWallFingerprint", state["claudePanes"]["%9"]
        )
        for key in (
            "messageFingerprint", "wallFingerprint", "wallAccountId",
            "wallIncidentSubject", "wallResetsAt",
        ):
            self.assertNotIn(key, state["claudePanes"]["%9"])

    def test_banner_gone_does_not_resolve_before_home_reset(self):
        state = self.daemon.default_state()
        pane_state = state["claudePanes"].setdefault("%9", {})
        pane_state.update({
            "messageFingerprint": "old-wall", "wallFingerprint": "old-wall",
            "wallAccountId": "1", "wallIncidentSubject": "1",
            "wallResetsAt": 15000.0,
        })

        def command(arguments, **kwargs):
            if arguments[1] == "list-panes":
                return 0, self._pane_listing(), ""
            return 0, "Claude is ready\n", ""

        with self.capture_alert_deliveries() as (messages, _commands):
            self.daemon.open_incident(
                state, "claude", "1", "wall", "wall", "provider wall",
                "auto-resume pending", 15000.0, 10000.0, self.log, True,
            )
            with patch.object(self.daemon, "run_command", side_effect=command), \
                 patch.object(self.daemon, "_pane_claude_info", return_value={
                     "home": "/claude/active", "pids": ["77"],
                 }):
                self.assertEqual([], self.daemon.scan_claude_panes(
                    state, 10001.0, self.log
                ))
            self.daemon.evaluate_wall_incidents(
                state, [], [], 10001.0, self.log, True,
            )
        self.assertEqual(["OPEN"], [
            message.split("event=", 1)[1].split()[0] for message in messages
        ])

    def test_jsonl_uuid_is_upserted_through_forge_registry_writer(self):
        state = self.daemon.default_state()
        hit = {
            "pane": "%139", "session": "shell-139", "window": "agent",
            "cwd": "/work", "pids": ["77"], "home": "/claude/active",
        }
        calls = []

        def command(arguments, **kwargs):
            calls.append(arguments)
            return 0, "", ""

        with patch.object(self.daemon, "run_command", side_effect=command):
            self.daemon.refresh_forge_registry(
                hit, self.UUID, "jsonl-linux", state, self.log
            )

        self.assertEqual(
            ["--upsert", "shell-139", "agent", "/work", self.UUID],
            calls[0][1:],
        )
        self.assertIn("forge-registry-update", calls[0][0])
        self.assertEqual(self.UUID, state["claudePanes"]["%139"]["registryUuid"])
        self.assertIn("source=jsonl-linux", self.log.path.read_text())
        # A timer invalidation cannot leave the in-memory cache authoritative.
        calls.clear()
        with patch.object(self.daemon, "run_command", side_effect=command), \
                patch.object(self.daemon, "claude_registry_uuid", return_value=None):
            self.daemon.refresh_forge_registry(hit, self.UUID, "jsonl-linux", state, self.log)
        self.assertEqual(1, len(calls))
        calls.clear()
        with patch.object(self.daemon, "run_command", side_effect=command), \
                patch.object(self.daemon, "claude_registry_uuid", return_value=self.UUID):
            self.daemon.refresh_forge_registry(hit, self.UUID, "jsonl-linux", state, self.log)
        self.assertEqual([], calls)

    def test_wall_hits_map_config_homes_to_slots_and_only_active_sets_compat_flag(self):
        one, two = (Path(self.tempdir.name) / item for item in ("one", "two"))
        one.mkdir(); two.mkdir()
        snapshot = self.daemon.ProviderSnapshot(
            "claude", "1", (
                self.daemon.AccountSnapshot("1"), self.daemon.AccountSnapshot("2"),
            ),
        )
        config = {"homes": [str(one), str(two)]}
        state = self.daemon.default_state()
        active_hit = {
            "pane": "%9", "fingerprint": "same-wall",
            # A hit's deadline is bounded by its own observation clock, so
            # this fixture states the instant the banner was scanned.
            "home": str(one), "scannedAt": 1000.0, "resetsAt": 2000.0,
        }
        active = self.daemon.apply_claude_wall_hits(
            snapshot, [active_hit], config, state
        )
        self.assertTrue(active.hard_limit_observed)
        self.assertTrue(active.accounts[0].limit_observed)
        self.assertFalse(active.accounts[1].limit_observed)
        inactive = self.daemon.apply_claude_wall_hits(
            snapshot, [{"pane": "%10", "fingerprint": "other-wall",
                        "home": str(two), "scannedAt": 1000.0,
                        "resetsAt": 2000.0}], config, state
        )
        self.assertFalse(inactive.hard_limit_observed)
        self.assertFalse(inactive.accounts[0].limit_observed)
        self.assertTrue(inactive.accounts[1].limit_observed)
        self.assertEqual(2000.0, inactive.accounts[1].limit_resets_at)

        # The same unanswered pane still belongs to the account it first
        # walled, even after cswap changes the global active slot.
        switched = self.daemon.apply_claude_wall_hits(
            self.daemon.dataclasses.replace(snapshot, active_account_id="2"),
            [active_hit], config, state,
        )
        self.assertTrue(switched.accounts[0].limit_observed)
        self.assertFalse(switched.accounts[1].limit_observed)

    def test_denied_cached_telemetry_ages_forward_and_is_not_valid_observation(self):
        state = self.daemon.default_state()
        state["claudeTelemetry"] = {
            "at": 900.0,
            "payload": {"activeAccountNumber": 1, "accounts": [{
                "number": 1, "usageStatus": "ok", "usageAgeSeconds": 10,
                "usage": {"fiveHour": {"pct": 10}, "sevenDay": {"pct": 10}},
            }]},
        }
        with patch.object(
            self.daemon, "_run_claude_roster",
            return_value=(1, "", "HTTP 429"),
        ):
            snapshot = self.daemon.collect_claude(
                {"directFallback": False}, 1000.0, self.log, state, telemetry=True
            )
        account = snapshot.accounts[0]
        self.assertFalse(account.valid_observation)
        self.assertEqual(890.0, account.observed_at)

    def test_linux_live_uuid_prefers_resume_and_refuses_ambiguous_open_jsonls(self):
        config_dir = Path(self.tempdir.name) / "claude"
        oldest = config_dir / "projects" / "one" / ("123e4567-e89b-12d3-a456-426614174001.jsonl")
        newest = config_dir / "projects" / "two" / self.UUID
        newest = newest.with_suffix(".jsonl")
        oldest.parent.mkdir(parents=True); newest.parent.mkdir(parents=True)
        oldest.write_text("{}\n"); newest.write_text("{}\n")
        os.utime(oldest, (1000, 1000)); os.utime(newest, (2000, 2000))
        proc = Path(self.tempdir.name) / "proc"
        fd = proc / "77" / "fd"; fd.mkdir(parents=True)
        (fd / "3").symlink_to(oldest); (fd / "4").symlink_to(newest)

        with patch.object(self.daemon.sys, "platform", "linux"), \
             patch.object(self.daemon, "CLAUDE_PROC_ROOT", proc):
            source, found = self.daemon.claude_live_uuid(
                {"pids": ["77"], "home": str(config_dir)}, self.log
            )
        self.assertEqual("ambiguous-uuid", source)
        self.assertIsNone(found)

        with patch.object(self.daemon.sys, "platform", "linux"), \
             patch.object(self.daemon, "CLAUDE_PROC_ROOT", proc), \
             patch.object(self.daemon, "_claude_process_argv", return_value=(
                 ["claude", "--resume", self.UUID], str(config_dir)
             )):
            source, found = self.daemon.claude_live_uuid(
                {"pids": ["77"], "home": str(config_dir)}, self.log
            )
        self.assertEqual("ambiguous-uuid", source)
        self.assertIsNone(found)

        # Argv is accepted only when every live descriptor agrees with it.
        (fd / "3").unlink()
        with patch.object(self.daemon.sys, "platform", "linux"), \
             patch.object(self.daemon, "CLAUDE_PROC_ROOT", proc), \
             patch.object(self.daemon, "_claude_process_argv", return_value=(
                 ["claude", "--resume", self.UUID], str(config_dir)
             )):
            source, found = self.daemon.claude_live_uuid(
                {"pids": ["77"], "home": str(config_dir)}, self.log
            )
        self.assertEqual("jsonl-linux", source)
        self.assertEqual(self.UUID, found)

    def test_linux_inventory_reads_only_validated_process_session_receipt(self):
        proc = Path(self.tempdir.name) / "proc"
        process = proc / "77"
        process.mkdir(parents=True)
        (proc / "uptime").write_text("1000.00 0.00\n")
        (process / "cmdline").write_bytes(b"claude\0")
        home = Path(self.tempdir.name) / "claude"
        (home / "sessions").mkdir(parents=True)
        (process / "environ").write_bytes(
            ("CLAUDE_CONFIG_DIR=%s\0" % home).encode()
        )
        (process / "status").write_text("PPid:\t1\nUid:\t%d\t%d\t%d\t%d\n" % (
            os.geteuid(), os.geteuid(), os.geteuid(), os.geteuid(),
        ))
        (process / "stat").write_text("77 (claude) S " + "0 " * 18 + "123\n")
        (process / "ns").mkdir()
        (process / "ns" / "pid").symlink_to("pid:[4026531836]")
        machine_id = Path("/etc/machine-id").read_text(encoding="utf-8").strip()
        receipt = {
            "pid": 77, "sessionId": self.UUID, "procStart": "123",
            "pidDomain": "linux:%s:pid:[4026531836]" % machine_id,
            "tmux": "forge:@1.%77", "kind": "interactive",
        }
        (home / "sessions" / "77.json").write_text(json.dumps(receipt))

        inventory = self.daemon._linux_claude_inventory(
            proc, Path(self.tempdir.name) / "bin", 999999, os.geteuid(),
        )

        self.assertEqual(receipt, inventory["77"]["sessionRecord"])
        self.assertEqual(str(home.resolve()), inventory["77"]["sessionRecordHome"])
        with patch.object(self.daemon, "_linux_claude_open_paths", side_effect=AssertionError):
            self.assertEqual(
                ("session-record", self.UUID),
                self.daemon.claude_live_uuid(
                    {"claudePid": "77", "pids": ["77"], "home": str(home),
                     "session": "forge", "windowId": "@1", "pane": "%77"},
                    self.log, inventory_source=lambda: inventory,
                ),
            )

    def test_linux_inventory_reads_default_home_receipt_for_raw_claude(self):
        """An unpinned same-owner Claude still has its default-home receipt."""

        proc = Path(self.tempdir.name) / "proc"
        process = proc / "77"
        process.mkdir(parents=True)
        (process / "fd").mkdir()
        (proc / "uptime").write_text("1000.00 0.00\n")
        (process / "cmdline").write_bytes(b"claude\0")
        (process / "environ").write_bytes(b"PATH=/usr/bin\0")
        (process / "status").write_text("PPid:\t1\nUid:\t%d\t%d\t%d\t%d\n" % (
            os.geteuid(), os.geteuid(), os.geteuid(), os.geteuid(),
        ))
        (process / "stat").write_text("77 (claude) S " + "0 " * 18 + "123\n")
        (process / "ns").mkdir()
        (process / "ns" / "pid").symlink_to("pid:[4026531836]")
        home_root = Path(self.tempdir.name) / "home"
        home = home_root / ".claude"
        (home / "sessions").mkdir(parents=True)
        machine_id = Path("/etc/machine-id").read_text(encoding="utf-8").strip()
        receipt = {
            "pid": 77, "sessionId": self.UUID, "procStart": "123",
            "pidDomain": "linux:%s:pid:[4026531836]" % machine_id,
            "tmux": "customer-a:@1.%77", "kind": "interactive",
        }
        (home / "sessions" / "77.json").write_text(json.dumps(receipt))

        with patch.dict(os.environ, {"HOME": str(home_root)}), \
                patch.object(self.daemon.Path, "home", return_value=home_root):
            inventory = self.daemon._linux_claude_inventory(
                proc, Path(self.tempdir.name) / "bin", 999999, os.geteuid(),
            )
            self.assertTrue(inventory["77"]["raw"])
            self.assertEqual(receipt, inventory["77"]["sessionRecord"])
            self.assertEqual(str(home.resolve()), inventory["77"]["sessionRecordHome"])
            self.assertEqual(
                ("session-record", self.UUID),
                self.daemon.claude_live_uuid(
                    {"claudePid": "77", "pids": ["77"], "home": str(home),
                     "session": "customer-a", "windowId": "@1", "pane": "%77"},
                    self.log, inventory_source=lambda: inventory,
                ),
            )

    def test_linux_default_home_receipt_keeps_owner_birth_and_env_guards(self):
        """Default-home lookup never bypasses owner, PID-birth, or env proof."""

        for label, uid, environment, proc_start, expected_record, expected_uuid in (
            ("foreign-owner", os.geteuid() + 1, b"PATH=/usr/bin\0", "123", False, None),
            ("stale-pid", os.geteuid(), b"PATH=/usr/bin\0", "124", True, None),
            ("invalid-env", os.geteuid(), b"CLAUDE_CONFIG_DIR=\0", "123", False, None),
        ):
            with self.subTest(label=label):
                proc = Path(self.tempdir.name) / label / "proc"
                process = proc / "77"
                process.mkdir(parents=True)
                (process / "fd").mkdir()
                (proc / "uptime").write_text("1000.00 0.00\n")
                (process / "cmdline").write_bytes(b"claude\0")
                (process / "environ").write_bytes(environment)
                (process / "status").write_text("PPid:\t1\nUid:\t%d\t%d\t%d\t%d\n" % (
                    uid, uid, uid, uid,
                ))
                (process / "stat").write_text("77 (claude) S " + "0 " * 18 + "123\n")
                (process / "ns").mkdir()
                (process / "ns" / "pid").symlink_to("pid:[4026531836]")
                home_root = Path(self.tempdir.name) / label / "home"
                home = home_root / ".claude"
                (home / "sessions").mkdir(parents=True)
                machine_id = Path("/etc/machine-id").read_text(encoding="utf-8").strip()
                receipt = {
                    "pid": 77, "sessionId": self.UUID, "procStart": proc_start,
                    "pidDomain": "linux:%s:pid:[4026531836]" % machine_id,
                    "tmux": "customer-a:@1.%77", "kind": "interactive",
                }
                (home / "sessions" / "77.json").write_text(json.dumps(receipt))

                with patch.dict(os.environ, {"HOME": str(home_root)}), \
                        patch.object(self.daemon.Path, "home", return_value=home_root):
                    inventory = self.daemon._linux_claude_inventory(
                        proc, Path(self.tempdir.name) / "bin", 999999, os.geteuid(),
                    )
                    self.assertEqual(expected_record, "sessionRecord" in inventory["77"])
                    if label == "foreign-owner":
                        self.assertFalse(inventory["77"]["claude"])
                        self.assertFalse(inventory["77"]["raw"])
                    source, found = self.daemon.claude_live_uuid(
                        {"claudePid": "77", "pids": ["77"], "home": str(home),
                         "session": "customer-a", "windowId": "@1", "pane": "%77"},
                        self.log, inventory_source=lambda: inventory,
                    )
                self.assertEqual(expected_uuid, found)
                if label == "stale-pid":
                    self.assertEqual("invalid-session-record", source)
                else:
                    self.assertNotEqual("session-record", source)

    def test_macos_live_uuid_reads_lsof_jsonl(self):
        config_dir = Path(self.tempdir.name) / "claude"
        session = config_dir / "projects" / "x" / (self.UUID + ".jsonl")
        session.parent.mkdir(parents=True); session.write_text("{}\n")

        def command(arguments, **kwargs):
            lsof = self.daemon.shutil.which("lsof") or "/usr/sbin/lsof"
            self.assertEqual([lsof, "-p", "88", "-Fn"], arguments)
            return 0, "p88\nn%s\n" % session, ""

        with patch.object(self.daemon.sys, "platform", "darwin"), \
             patch.object(self.daemon, "run_command", side_effect=command), \
             patch.object(self.daemon, "_claude_process_argv", return_value=None):
            source, found = self.daemon.claude_live_uuid(
                {"pids": ["88"], "home": str(config_dir)}, self.log
            )
        self.assertEqual("jsonl-macos", source)
        self.assertEqual(self.UUID, found)

    def test_symlinked_projects_root_accepts_unique_held_jsonl(self):
        config_dir = Path(self.tempdir.name) / "thin"
        real_projects = Path(self.tempdir.name) / "real-projects"
        session = real_projects / "x" / (self.UUID + ".jsonl")
        session.parent.mkdir(parents=True)
        session.write_text("{}\n")
        config_dir.mkdir()
        (config_dir / "projects").symlink_to(real_projects, target_is_directory=True)
        with patch.object(self.daemon, "_claude_process_argv", return_value=None), \
             patch.object(self.daemon, "_claude_open_paths", return_value=[str(session)]), \
             patch.object(self.daemon.sys, "platform", "linux"):
            self.assertEqual(
                ("jsonl-linux", self.UUID),
                self.daemon.claude_live_uuid(
                    {"claudePid": "77", "pids": ["77"], "home": str(config_dir)}, self.log
                ),
            )

    def test_process_home_uses_held_credentials_before_default_home(self):
        proc = Path(self.tempdir.name) / "proc"
        process = proc / "77"
        fd = process / "fd"
        fd.mkdir(parents=True)
        (process / "cmdline").write_bytes(b"claude\0")
        (process / "environ").write_bytes(b"PATH=/usr/bin\0")
        config_dir = Path(self.tempdir.name) / "claude-three"
        config_dir.mkdir()
        credentials = config_dir / ".credentials.json"
        credentials.write_text("{}\n")
        (fd / "3").symlink_to(credentials)
        with patch.object(self.daemon, "CLAUDE_PROC_ROOT", proc):
            argv, home = self.daemon._linux_claude_process_argv("77")
        self.assertEqual(["claude"], argv)
        self.assertEqual(str(config_dir.resolve()), home)

    def test_linux_unreadable_environ_keeps_argv_and_falls_back_after_held_credentials(self):
        proc = Path(self.tempdir.name) / "proc"
        process = proc / "77"
        fd = process / "fd"
        fd.mkdir(parents=True)
        (process / "cmdline").write_bytes(b"claude\0--resume\0" + self.UUID.encode() + b"\0")
        config_dir = Path(self.tempdir.name) / "claude-three"
        config_dir.mkdir()
        credentials = config_dir / ".credentials.json"
        credentials.write_text("{}\n")
        held = fd / "3"
        held.symlink_to(credentials)
        with patch.object(self.daemon, "CLAUDE_PROC_ROOT", proc):
            argv, home = self.daemon._linux_claude_process_argv("77")
            self.assertEqual(["claude", "--resume", self.UUID], argv)
            self.assertEqual(str(config_dir.resolve()), home)
            held.unlink()
            argv, home = self.daemon._linux_claude_process_argv("77")
        self.assertEqual(["claude", "--resume", self.UUID], argv)
        self.assertEqual(str((Path.home() / ".claude").resolve()), home)

    def test_process_home_refuses_multiple_held_credential_files(self):
        proc = Path(self.tempdir.name) / "proc"
        process = proc / "77"
        fd = process / "fd"
        fd.mkdir(parents=True)
        (process / "cmdline").write_bytes(b"claude\0")
        (process / "environ").write_bytes(b"PATH=/usr/bin\0")
        for number in (1, 2):
            config_dir = Path(self.tempdir.name) / ("claude-%d" % number)
            config_dir.mkdir()
            credentials = config_dir / ".credentials.json"
            credentials.write_text("{}\n")
            (fd / str(number)).symlink_to(credentials)
        with patch.object(self.daemon, "CLAUDE_PROC_ROOT", proc):
            self.assertIsNone(self.daemon._linux_claude_process_argv("77"))

    def test_ambiguous_live_uuid_never_falls_through_to_registry(self):
        with patch.object(
            self.daemon, "claude_live_uuid", return_value=("ambiguous-uuid", None)
        ), patch.object(self.daemon, "claude_registry_uuid") as registry:
            self.assertEqual(
                ("ambiguous-uuid", None),
                self.daemon.claude_resume_uuid({"pane": "%9"}, {}, self.log),
            )
        registry.assert_not_called()
        self.assertIn("reason=ambiguous-uuid", self.log.path.read_text())

    def test_duplicate_session_detects_bare_process_holding_jsonl(self):
        proc = Path(self.tempdir.name) / "proc"
        transcript = Path(self.tempdir.name) / (self.UUID + ".jsonl")
        transcript.write_text("{}\n")
        fd = proc / "991" / "fd"
        fd.mkdir(parents=True)
        (fd / "4").symlink_to(transcript)
        with patch.object(self.daemon.sys, "platform", "linux"), \
             patch.object(self.daemon, "CLAUDE_PROC_ROOT", proc), \
             patch.object(self.daemon, "_claude_process_argv", return_value=None):
            self.assertEqual(
                ["991"],
                self.daemon._live_claude_processes_with_uuid(
                    self.UUID, str(transcript)
                ),
            )

    def test_default_process_home_never_tracks_current_active_slot(self):
        snapshot = self.daemon.ProviderSnapshot(
            "claude", "2", (self.daemon.AccountSnapshot("1"), self.daemon.AccountSnapshot("2"))
        )
        self.assertEqual(
            "1",
            self.daemon._claude_hit_account_id(
                str((Path.home() / ".claude").resolve()), snapshot, {}
            ),
        )

    def test_macos_process_adapter_reads_config_dir_after_argv(self):
        config_dir = Path(self.tempdir.name) / "claude-two"
        with patch.object(self.daemon, "run_command", side_effect=(
            (0, "/usr/local/bin/claude\n", ""),
            (0, "claude --resume %s CLAUDE_CONFIG_DIR=%s\n" % (self.UUID, config_dir), ""),
        )):
            argv, home = self.daemon._macos_claude_process_argv("88")
        self.assertEqual(["claude", "--resume", self.UUID, "CLAUDE_CONFIG_DIR=%s" % config_dir], argv)
        self.assertEqual(str(config_dir.resolve()), home)

    def test_macos_failed_or_empty_ps_environment_keeps_confirmed_claude(self):
        config_dir = Path(self.tempdir.name) / "claude-four"
        config_dir.mkdir()
        credentials = config_dir / ".credentials.json"
        credentials.write_text("{}\n")
        for environment_result in ((1, "", "denied"), (0, "", "")):
            with self.subTest(environment_result=environment_result):
                with patch.object(self.daemon, "run_command", side_effect=(
                    (0, "/usr/local/bin/claude\n", ""), environment_result,
                )), patch.object(
                    self.daemon, "_macos_claude_open_paths",
                    return_value=[str(credentials)],
                ):
                    argv, home = self.daemon._macos_claude_process_argv("88")
                self.assertEqual(["claude"], argv)
                self.assertEqual(str(config_dir.resolve()), home)
                with patch.object(self.daemon, "run_command", side_effect=(
                    (0, "/usr/local/bin/claude\n", ""), environment_result,
                )), patch.object(
                    self.daemon, "_macos_claude_open_paths", return_value=[],
                ):
                    argv, home = self.daemon._macos_claude_process_argv("88")
                self.assertEqual(["claude"], argv)
                self.assertEqual(str((Path.home() / ".claude").resolve()), home)

    def test_macos_process_adapter_rejects_shell_that_mentions_claude(self):
        with patch.object(self.daemon, "run_command", return_value=(
            0, "/bin/zsh\n", ""
        )) as command:
            self.assertIsNone(self.daemon._macos_claude_process_argv("88"))
        self.assertEqual(1, command.call_count)

    def test_macos_duplicate_session_detects_bare_jsonl_holder(self):
        transcript = "/tmp/%s.jsonl" % self.UUID

        def command(arguments, **_kwargs):
            if arguments[1:] == ["-Fn"]:
                return 0, "p991\nn%s\n" % transcript, ""
            if arguments[:3] == ["pgrep", "-x", "claude"]:
                return 1, "", ""
            return 1, "", ""

        with patch.object(self.daemon.sys, "platform", "darwin"), \
             patch.object(self.daemon.Path, "is_file", return_value=True), \
             patch.object(self.daemon, "run_command", side_effect=command), \
             patch.object(self.daemon, "_claude_process_argv", return_value=None):
            self.assertEqual(
                ["991"], self.daemon._live_claude_processes_with_uuid(self.UUID)
            )

    def test_auto_resume_waits_for_old_process_and_completes_handoff(self):
        first, second = (Path(self.tempdir.name) / item for item in ("one", "two"))
        first.mkdir(); second.mkdir()
        (second / ".claude.json").write_text(
            json.dumps({"hasCompletedOnboarding": True}), encoding="utf-8"
        )
        transcript = second / "projects" / "recovery" / (self.UUID + ".jsonl")
        transcript.parent.mkdir(parents=True)
        transcript.write_text("{}\n", encoding="utf-8")
        source_history = first / "projects" / "recovery" / (self.UUID + ".jsonl")
        source_history.parent.mkdir(parents=True)
        source_history.write_bytes(transcript.read_bytes())
        result = self.daemon.PolicyResult(
            (), self.daemon.PolicyState(), (
                self.daemon.AccountEvaluation(
                    "1", True, float("inf"), 100.0, True,
                    five_hour_percent=100.0, universal_blocked=True,
                ),
                self.daemon.AccountEvaluation(
                    "2", True, 0.1, 10.0, False, five_hour_percent=10.0,
                ),
            )
        )
        hit = {
            "pane": "%9", "pids": ["77"], "claudePid": "77", "pid": "77",
            "agentStartedAt": 900.0, "tmuxSessionId": "$old",
            "screenCapture": "❯\n  Opus 5 | ctx: 1k/200k\n", "home": str(first.resolve()),
            "session": "forge", "window": "shell-1", "windowId": "@old",
            "cwd": "/work", "fingerprint": "wall",
        }
        calls = []
        owner = ""
        modal_observations = iter((
            "resume-picker", "bypass-confirm", "bare-prompt",
        ))

        def authorize(_pane, _wall, kind, **kwargs):
            state_name = (
                next(modal_observations)
                if kind == "observe" else
                str(kwargs.get("expected", {}).get("modalState") or "bare-prompt")
            )
            readiness = self.daemon.ClaudeResumeReadiness(
                prompt_present=state_name == "bare-prompt",
                bare_prompt=state_name == "bare-prompt",
                spinner_absent=True, background_pending=False,
                expected_wall_current=True, pane_pid_pinned=True,
                agent_pid_pinned=True, agent_start_pinned=True,
                no_direct_children=True, target_home_exact=True,
                uuid_holder_in_pane_tree=True, pane_alive=True,
            )
            return self.daemon.ClaudeActionAuthorization(
                True, self.daemon.time.monotonic(), kind, state_name, "",
                readiness,
            )

        def command(arguments, **kwargs):
            nonlocal owner
            calls.append(arguments)
            if arguments[1] == "list-windows":
                return 0, (
                    "@old\t$old\tshell-1\t\n"
                    + ("@new\t$old\ttemporary\t%s\n" % owner if owner else "")
                ), ""
            if arguments[1] == "new-window":
                return 0, "@new\t%new\n", ""
            if arguments[1] == "set-option":
                self.assertEqual(
                    ["tmux", "set-option", "-w", "-t", "@new",
                     "@subswitch_owner"], arguments[:-1],
                )
                owner = arguments[-1]
                return 0, "", ""
            if arguments[1] == "show-options":
                target = arguments[arguments.index("-t") + 1]
                if target == "@new" and owner:
                    return 0, owner + "\n", ""
                return 1, "", "invalid option: @subswitch_owner"
            return 0, "", ""

        state = self.daemon.default_state()
        config = {
            "homes": [str(first), str(second)],
            "watcher": {"autoResume": True, "resumeMode": "enforce"},
        }
        with patch.object(self.daemon, "run_command", side_effect=command), \
             patch.object(self.daemon, "_authorize_claude_action", side_effect=authorize), \
             patch.object(self.daemon, "claude_resume_uuid", return_value=("argv", self.UUID)), \
             patch.object(self.daemon, "_authorize_claude_resume_observation", return_value=True), \
             patch.object(
                 self.daemon, "_reverify_original_claude_pane",
                 side_effect=(("alive", ""), ("alive", ""), ("gone", "")),
             ), \
             patch.object(self.daemon, "_verify_claude_replacement", return_value=(True, "ok")), \
             patch.object(
                 self.daemon, "_live_claude_processes_with_uuid",
                 side_effect=[["77"], ["77"], []],
             ), \
             patch.object(self.daemon.time, "sleep"):
            self.daemon.resume_claude_panes(
                [hit], result, config, state, 1000.0, True, self.log,
                landed_account="2", inventory_source=lambda: {
                    "77": {
                        "argv": ["claude", "--resume", self.UUID],
                        "executable": "claude",
                        "environment": ["CLAUDE_CONFIG_DIR=" + str(first.resolve())],
                        "parent": "1", "start_time": 900.0,
                    },
                },
            )

        operations = [call[1] for call in calls]
        self.assertLess(operations.index("new-window"), operations.index("kill-pane"))
        self.assertLess(operations.index("set-option"), operations.index("rename-window"))
        self.assertNotIn("respawn-pane", operations)
        keys = [call for call in calls if call[1] == "send-keys"]
        self.assertEqual(["Down", "Enter", "Down", "Enter"], [
            item[-1] for item in keys[:4]
        ])
        self.assertEqual("[subswitch] " + self.daemon.CLAUDE_RESUME_MESSAGE,
                         keys[4][-1])
        self.assertEqual("Enter", keys[5][-1])
        # Dispatch is not recovery success; only a later exact transcript
        # receipt increments the durable recovered-work counter.
        self.assertEqual(0, state["claudeAutoResumes"])
        self.assertEqual(1000.0, state["claudePanes"]["%new"]["lastResumeAt"])

    def test_global_home_resume_requires_a_different_landed_account(self):
        result = self.daemon.PolicyResult(
            (), self.daemon.PolicyState(), (
                self.daemon.AccountEvaluation("1", True, float("inf"), 100.0, True,
                                              five_hour_percent=100.0, universal_blocked=True),
                self.daemon.AccountEvaluation("2", True, 0.1, 10.0, False,
                                              five_hour_percent=10.0),
            )
        )
        hit = {
            "pane": "%9", "pids": ["77"], "claudePid": "77",
            "agentStartedAt": 900.0,
            "home": str((Path.home() / ".claude").resolve()), "accountId": "1",
            "session": "forge", "window": "shell-1", "windowId": "@old",
            "cwd": "/work", "fingerprint": "wall",
        }
        with patch.object(self.daemon, "claude_resume_uuid", return_value=("argv", self.UUID)), \
             patch.object(self.daemon, "run_command") as command:
            self.daemon.resume_claude_panes(
                [hit], result, {"watcher": {"autoResume": True}},
                self.daemon.default_state(), 1000.0, True, self.log,
                landed_account=None,
            )
        command.assert_not_called()

    def test_per_home_resume_refuses_known_but_nonhealthy_target(self):
        first, second = (Path(self.tempdir.name) / item for item in ("one", "two"))
        first.mkdir(); second.mkdir()
        result = self.daemon.PolicyResult(
            (), self.daemon.PolicyState(), (
                self.daemon.AccountEvaluation(
                    "1", True, float("inf"), 100.0, True,
                    five_hour_percent=100.0, universal_blocked=True,
                ),
                self.daemon.AccountEvaluation(
                    "2", True, 1.1, 96.0, True, five_hour_percent=96.0,
                ),
            )
        )
        hit = {
            "pane": "%9", "pids": ["77"], "claudePid": "77",
            "screenCapture": "❯\n  Opus 5 | ctx: 1k/200k\n", "home": str(first.resolve()),
            "accountId": "1", "session": "forge", "window": "shell-1",
            "windowId": "@old", "cwd": "/work", "fingerprint": "wall",
        }
        config = {
            "homes": [str(first), str(second)],
            "watcher": {"autoResume": True, "resumeMode": "enforce"},
        }
        with patch.object(
            self.daemon, "claude_resume_uuid", return_value=("argv", self.UUID)
        ), patch.object(self.daemon, "run_command") as command:
            self.daemon.resume_claude_panes(
                [hit], result, config, self.daemon.default_state(),
                1000.0, True, self.log,
            )
        command.assert_not_called()

    def test_exact_landed_last_resort_target_may_resume_after_safety_checks(self):
        first, second = (Path(self.tempdir.name) / item for item in ("one", "two"))
        first.mkdir(); second.mkdir()
        (second / ".claude.json").write_text(
            json.dumps({"hasCompletedOnboarding": True}), encoding="utf-8"
        )
        transcript = second / "projects" / "recovery" / (self.UUID + ".jsonl")
        transcript.parent.mkdir(parents=True)
        transcript.write_text("{}\n", encoding="utf-8")
        source_history = first / "projects" / "recovery" / (self.UUID + ".jsonl")
        source_history.parent.mkdir(parents=True)
        source_history.write_bytes(transcript.read_bytes())
        decision = self.daemon.SwitchDecision(
            "claude", "confirmed-wall target=last-resort", "1", "2", True
        )
        result = self.daemon.PolicyResult(
            (decision,),
            self.daemon.PolicyState(exhausted={
                "1": {"reason": "provider-wall", "observedAt": 999.0},
            }),
            (
                self.daemon.AccountEvaluation(
                    "1", True, float("inf"), 100.0, True,
                    five_hour_percent=100.0, universal_blocked=True,
                ),
                self.daemon.AccountEvaluation(
                    "2", False, None, None, False, "usageStatus=unavailable",
                ),
            ),
        )
        hit = {
            "pane": "%9", "pids": ["77"], "claudePid": "77",
            "agentStartedAt": 900.0,
            "screenCapture": "❯\n  Opus 5 | ctx: 1k/200k\n", "home": str(first.resolve()),
            "accountId": "1", "session": "forge", "window": "shell-1",
            "tmuxSessionId": "$old", "windowId": "@old", "cwd": "/work",
            "fingerprint": "wall",
        }
        calls = []
        owner = ""

        def command(arguments, **_kwargs):
            nonlocal owner
            calls.append(arguments)
            if arguments[1] == "list-windows":
                return 0, (
                    "@old\t$old\tshell-1\t\n"
                    + ("@new\t$old\ttemporary\t%s\n" % owner if owner else "")
                ), ""
            if arguments[1] == "new-window":
                return 0, "@new\t%new\n", ""
            if arguments[1] == "set-option":
                self.assertEqual(
                    ["tmux", "set-option", "-w", "-t", "@new",
                     "@subswitch_owner"], arguments[:-1],
                )
                owner = arguments[-1]
                return 0, "", ""
            if arguments[1] == "show-options":
                target = arguments[arguments.index("-t") + 1]
                if target == "@new" and owner:
                    return 0, owner + "\n", ""
                return 1, "", "invalid option: @subswitch_owner"
            return 0, "", ""

        config = {
            "homes": [str(first), str(second)],
            "watcher": {"autoResume": True, "resumeMode": "enforce"},
        }
        def authorize(_pane, _wall, kind, **_kwargs):
            readiness = self.daemon.ClaudeResumeReadiness(
                prompt_present=True, bare_prompt=True, spinner_absent=True,
                background_pending=False, expected_wall_current=True,
                pane_pid_pinned=True, agent_pid_pinned=True,
                agent_start_pinned=True, no_direct_children=True,
                target_home_exact=True, uuid_holder_in_pane_tree=True,
                pane_alive=True,
            )
            return self.daemon.ClaudeActionAuthorization(
                True, self.daemon.time.monotonic(), kind, "bare-prompt", "",
                readiness,
            )
        with patch.object(self.daemon, "run_command", side_effect=command), \
             patch.object(self.daemon, "_authorize_claude_action", side_effect=authorize), \
             patch.object(self.daemon, "claude_resume_uuid", return_value=("argv", self.UUID)), \
             patch.object(self.daemon, "_authorize_claude_resume_observation", return_value=True), \
             patch.object(self.daemon, "_verify_claude_replacement", return_value=(True, "ok")), \
             patch.object(self.daemon, "_reverify_original_claude_pane", return_value=("alive", "")), \
             patch.object(self.daemon, "_live_claude_processes_with_uuid", return_value=[]), \
             patch.object(self.daemon, "_claude_prompt_and_message", return_value=True):
            self.daemon.resume_claude_panes(
                [hit], result, config, self.daemon.default_state(),
                1000.0, True, self.log, landed_account="2",
                inventory_source=lambda: {
                    "77": {
                        "argv": ["claude", "--resume", self.UUID],
                        "executable": "claude",
                        "environment": ["CLAUDE_CONFIG_DIR=" + str(first.resolve())],
                        "parent": "1", "start_time": 900.0,
                    },
                },
            )
        self.assertTrue(any(
            call[1] == "kill-pane" and call[-1] == "%9" for call in calls
        ))

        unsafe_states = (
            self.daemon.PolicyState(
                auth_dead_accounts={"claude": {"2": True}},
                exhausted=result.next_state.exhausted,
            ),
            self.daemon.PolicyState(exhausted={
                **result.next_state.exhausted,
                "2": {"reason": "provider-wall", "observedAt": 999.0},
            }),
        )
        for unsafe_state in unsafe_states:
            with self.subTest(unsafe_state=unsafe_state), patch.object(
                self.daemon, "claude_resume_uuid", return_value=("argv", self.UUID)
            ), patch.object(self.daemon, "run_command") as command:
                self.daemon.resume_claude_panes(
                    [hit], self.daemon.dataclasses.replace(
                        result, next_state=unsafe_state
                    ), config, self.daemon.default_state(),
                    2000.0, True, self.log, landed_account="2",
                )
            command.assert_not_called()


class FakeSchedulerClock:
    """One controllable wall/monotonic pair for scheduler tests."""

    def __init__(
        self, wall, mono=0.0, boot_id="test-boot", process_clock_id="test-process"
    ):
        self.wall = float(wall)
        self.mono = float(mono)
        self.boot_id = boot_id
        self.process_clock_id = process_clock_id

    def now_wall(self):
        return self.wall

    def now_mono(self):
        return self.mono

    def advance(self, seconds):
        self.wall += float(seconds)
        self.mono += float(seconds)

    def jump_wall(self, seconds):
        self.wall += float(seconds)


class ProviderCallSiteCompletenessTests(SubswitchdTestCase):
    """No provider request may escape the one persisted admission boundary."""

    PROVIDER_COMMANDS = frozenset(("cswap", "codexbar"))

    @staticmethod
    def _is_provider_command(node):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
            return False
        if node.func.id != "run_command" or not node.args:
            return False
        command = node.args[0]
        if not isinstance(command, (ast.List, ast.Tuple)) or not command.elts:
            return False
        first = command.elts[0]
        if not isinstance(first, ast.Constant) or not isinstance(first.value, str):
            return False
        return first.value in ProviderCallSiteCompletenessTests.PROVIDER_COMMANDS or (
            first.value.endswith("/codexbar")
        )

    def test_every_provider_network_primitive_has_local_or_delegated_admission(self):
        """A new endpoint/CLI cannot silently bypass a classified admission path."""
        source_path = REPO_ROOT / "daemon" / "subswitchd.py"
        tree = ast.parse(source_path.read_text(encoding="utf-8"), filename=str(source_path))
        parents = {}
        for parent in ast.walk(tree):
            for child in ast.iter_child_nodes(parent):
                parents[child] = parent

        def within_provider_call(node):
            current = node
            while current in parents:
                current = parents[current]
                if isinstance(current, ast.Call) and isinstance(current.func, ast.Name) \
                        and current.func.id == "provider_call":
                    return True
            return False

        def enclosing_function(node):
            current = node
            while current in parents:
                current = parents[current]
                if isinstance(current, ast.FunctionDef):
                    return current.name
            return "<module>"

        primitives = []
        for node in ast.walk(tree):
            is_urlopen = (
                isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "urlopen"
            )
            if is_urlopen or self._is_provider_command(node):
                primitives.append(node)

        self.assertTrue(
            any(isinstance(node, ast.FunctionDef) and node.name == "provider_call" for node in ast.walk(tree)),
            "provider_call must be the sole provider-network admission API",
        )
        self.assertTrue(primitives, "the completeness test must see real provider call sites")
        discovered = []
        for node in primitives:
            kind = "urlopen"
            if self._is_provider_command(node):
                kind = node.args[0].elts[0].value.rsplit("/", 1)[-1]
            discovered.append((enclosing_function(node), kind))
        gated = [item for item, node in zip(discovered, primitives) if within_provider_call(node)]
        delegated = [
            item for item, node in zip(discovered, primitives)
            if not within_provider_call(node)
        ]
        self.assertCountEqual(
            self.daemon.PROVIDER_NETWORK_CALL_SITES,
            gated,
            "provider call-site inventory changed; classify the new/removed site",
        )
        self.assertCountEqual(
            self.daemon.PROVIDER_DELEGATED_CALL_SITES,
            delegated,
            "delegated provider call-site inventory changed",
        )

    def test_direct_notify_calls_are_confined_to_delivery_primitives(self):
        """Operational incidents must use durable OPEN/RESOLVE state."""

        source_path = REPO_ROOT / "daemon" / "subswitchd.py"
        tree = ast.parse(source_path.read_text(encoding="utf-8"), filename=str(source_path))
        parents = {}
        for parent in ast.walk(tree):
            for child in ast.iter_child_nodes(parent):
                parents[child] = parent

        callers = []
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                    and node.func.id == "notify"):
                continue
            current = node
            while current in parents and not isinstance(current, ast.FunctionDef):
                current = parents[current]
            callers.append(current.name if isinstance(current, ast.FunctionDef) else "<module>")
        self.assertCountEqual(
            ["open_incident", "resolve_incident", "maybe_send_daily_proof",
             "deliver_policy_notification", "evaluate_stuck_panes"],
            callers,
        )

    def test_claude_roster_uses_cswap_cache_only_api(self):
        cswap = Path(self.tempdir.name) / "cswap"
        interpreter = Path(self.tempdir.name) / "python3"
        cswap.write_text("#!%s\n" % interpreter, encoding="utf-8")
        with patch.object(self.daemon.sys, "platform", "darwin"), patch.object(
            self.daemon.shutil, "which", return_value=str(cswap)
        ), patch.object(
            self.daemon, "run_command", return_value=(0, "{}", "")
        ) as command:
            self.daemon._run_claude_roster()
        arguments = command.call_args.args[0]
        self.assertEqual(str(interpreter), arguments[0])
        self.assertEqual("-c", arguments[1])
        self.assertIn("fetch=set()", arguments[2])
        self.assertNotIn("cswap list", " ".join(arguments))

    def test_linux_claude_roster_uses_repo_cache_only_api(self):
        with patch.object(self.daemon.sys, "platform", "linux"), patch.object(
            self.daemon, "run_command", return_value=(0, "{}", "")
        ) as command:
            self.daemon._run_claude_roster()
        self.assertEqual(
            [
                self.daemon.sys.executable,
                str(REPO_ROOT / "bin" / "claude_pointer.py"),
                "roster",
                "--json",
            ],
            command.call_args.args[0],
        )

    def test_probe_admit_explain_does_not_reserve_or_change_counters(self):
        state = self.daemon.default_state()
        self.config_root.mkdir(parents=True)
        self.daemon.STATE_PATH.write_text(
            json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        before = self.daemon.STATE_PATH.read_bytes()
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = self.daemon.control_main([
                "probe-admit", "--provider", "claude", "--slot", "2",
                "--kind", "identity", "--explain",
            ])
        self.assertEqual(0, code)
        self.assertTrue(json.loads(output.getvalue())["admitted"])
        self.assertTrue(json.loads(output.getvalue())["explain"])
        self.assertEqual(before, self.daemon.STATE_PATH.read_bytes())

        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = self.daemon.control_main([
                "probe-admit", "--provider", "claude", "--slot", "2",
                "--kind", "identity",
            ])
        self.assertEqual(0, code)
        self.assertFalse(json.loads(output.getvalue())["explain"])
        saved = json.loads(self.daemon.STATE_PATH.read_text(encoding="utf-8"))
        self.assertEqual("reserved", saved["probeLedger"]["claude"]["2"]["reason"])

    def test_probe_record_429_backs_off_only_the_reserved_physical_slot(self):
        self.config_root.mkdir(parents=True)
        self.daemon.STATE_PATH.write_text(
            json.dumps(self.daemon.default_state(), indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(0, self.daemon.control_main([
                "probe-admit", "--provider", "claude", "--slot", "2",
                "--kind", "telemetry",
            ]))
            self.assertEqual(0, self.daemon.control_main([
                "probe-record", "--provider", "claude", "--slot", "2",
                "--kind", "telemetry", "--status", "429",
            ]))
        saved = json.loads(self.daemon.STATE_PATH.read_text(encoding="utf-8"))
        self.assertEqual("http-429", saved["probeLedger"]["claude"]["2"]["reason"])
        self.assertNotIn("1", saved["probeLedger"]["claude"])
        self.assertNotIn("3", saved["probeLedger"]["claude"])
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(0, self.daemon.control_main([
                "probe-admit", "--provider", "claude", "--slot", "3",
                "--kind", "telemetry", "--explain",
            ]))
        self.assertTrue(json.loads(output.getvalue())["admitted"])

    def test_switch_lane_ignores_telemetry_backoff_and_has_own_persisted_limits(self):
        state = self.daemon.default_state()
        clock = FakeSchedulerClock(1000.0, 10.0)
        config = {"probing": {
            "directMinIntervalSeconds": 900,
            "http429BackoffSeconds": 3600,
        }}
        self.config_root.mkdir(parents=True)
        for slot in ("1", "2", "3"):
            entry = state["probeLedger"]["claude"].setdefault(slot, {})
            self.daemon._set_deadline(entry, "backoff", 3600.0, {
                "wall": clock.wall, "mono": clock.mono, "boot_id": clock.boot_id,
                "process_clock_id": clock.process_clock_id,
            })
        self.daemon.STATE_PATH.write_text(
            json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        calls = []

        def successful_switch():
            calls.append("success")
            return 0, json.dumps({"activeAccountNumber": 2}), ""

        first = self.daemon.provider_call(
            state, self.daemon._provider_key("claude", "2"), "switch",
            clock.wall, config, self.log, successful_switch, clock=clock,
        )
        self.assertTrue(first.attempted)
        self.assertEqual(["success"], calls)
        self.assertEqual(1, state["probeCounters"]["probes_switch"])
        switch_entry = state["probeLedger"]["claude"][self.daemon.SWITCH_LEDGER_SLOT]
        self.assertAlmostEqual(1300.0, switch_entry["switch_until_wall"])
        state = self.daemon.merge_state(json.loads(
            self.daemon.STATE_PATH.read_text(encoding="utf-8")
        ))
        denied = self.daemon.provider_call(
            state, self.daemon._provider_key("claude", "3"), "switch",
            clock.wall, config, self.log, successful_switch, clock=clock,
        )
        self.assertFalse(denied.attempted)
        self.assertEqual(["success"], calls)

        clock.advance(300.0)
        telemetry_before = json.loads(json.dumps(state["probeLedger"]["claude"]["2"]))
        rate_limited = self.daemon.provider_call(
            state, self.daemon._provider_key("claude", "3"), "switch",
            clock.wall, config, self.log,
            lambda: (1, "", "HTTP 429"), clock=clock,
        )
        self.assertTrue(rate_limited.attempted)
        state = self.daemon.merge_state(json.loads(
            self.daemon.STATE_PATH.read_text(encoding="utf-8")
        ))
        switch_entry = state["probeLedger"]["claude"][self.daemon.SWITCH_LEDGER_SLOT]
        self.assertAlmostEqual(2200.0, switch_entry["backoff_until_wall"])
        self.assertEqual(telemetry_before, state["probeLedger"]["claude"]["2"])
        clock.advance(899.0)
        self.assertFalse(self.daemon.provider_call(
            state, self.daemon._provider_key("claude", "1"), "switch",
            clock.wall, config, self.log, successful_switch, clock=clock,
        ).attempted)
        clock.advance(1.0)
        self.assertTrue(self.daemon.provider_call(
            state, self.daemon._provider_key("claude", "1"), "switch",
            clock.wall, config, self.log, successful_switch, clock=clock,
        ).attempted)

    def test_provider_call_bypass_allowlist_is_deliberately_empty(self):
        self.assertTrue(
            hasattr(self.daemon, "PROVIDER_CALL_BYPASS_ALLOWLIST"),
            "declare an auditable bypass allowlist even when it is empty",
        )
        self.assertEqual((), self.daemon.PROVIDER_CALL_BYPASS_ALLOWLIST)

    def test_network_inventory_covers_daemon_cswap_doctor_and_keepalive(self):
        """Every Linux provider surface is either gated or provably state-only."""

        pointer_path = REPO_ROOT / "bin" / "claude_pointer.py"
        pointer_source = pointer_path.read_text(encoding="utf-8")
        pointer_tree = ast.parse(pointer_source, filename=str(pointer_path))
        pointer_functions = {
            node.name: node
            for node in ast.walk(pointer_tree)
            if isinstance(node, ast.FunctionDef)
        }
        request = pointer_functions["_request_json"]
        transports = [
            node for node in ast.walk(request)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "urlopen"
        ]
        self.assertEqual(1, len(transports))
        guarded_request = ast.get_source_segment(pointer_source, request) or ""
        provider_request = ast.get_source_segment(
            pointer_source, pointer_functions["_provider_request_json"]
        ) or ""
        self.assertIn("SUBSWITCH_NETWORK_GUARD", guarded_request)
        self.assertIn("_PROBE_ADMISSION_DEPTH", guarded_request)
        self.assertIn("_probe_admit(slot, kind, episode, identity)", provider_request)
        self.assertGreaterEqual(provider_request.count("_probe_record("), 3)

        forbidden = ("curl ", "wget ", "urllib.request", "api.anthropic.com")
        for relative in ("bin/doctor.sh", "bin/codex-keepalive.sh"):
            source = (REPO_ROOT / relative).read_text(encoding="utf-8")
            self.assertEqual(
                [], [token for token in forbidden if token in source],
                "%s added an independent provider transport" % relative,
            )

        codex_shim = (REPO_ROOT / "bin" / "codex").read_text(encoding="utf-8")
        self.assertIn("subswitchctl", codex_shim)

    def test_runtime_guard_rejects_unguarded_provider_primitives(self):
        """The primary completeness layer is runtime and process-wide."""

        with self.assertRaises(ProviderNetworkBypassError):
            self.daemon.urllib.request.urlopen("https://provider.invalid")
        with self.assertRaises(ProviderNetworkBypassError):
            self.daemon.http.client.HTTPConnection("provider.invalid").request("GET", "/")
        with self.assertRaises(ProviderNetworkBypassError):
            __import__("socket").create_connection(("provider.invalid", 443))
        with self.assertRaises(ProviderNetworkBypassError):
            self.daemon.subprocess.Popen(["curl", "https://provider.invalid"])
        with self.assertRaises(ProviderNetworkBypassError):
            self.daemon.subprocess.run(
                ["/bin/sh", "-c", "curl https://provider.invalid"]
            )
        with self.assertRaises(ProviderNetworkBypassError):
            self.daemon.subprocess.run(
                ["/bin/sh", "-c", "cswap list --json; curl https://provider.invalid"]
            )
        # The delivery guard is checked at the real subprocess primitive, not
        # through provider_call and not only for the Mac transport name.
        with patch.dict(
            os.environ, {"SUBSWITCH_ALERT_COMMAND": "forge-alert"}, clear=False
        ), self.assertRaises(ProviderNetworkBypassError):
            self.daemon._whatsapp_alert("fixture alert", 1000.0, self.log)

        completed = subprocess.CompletedProcess(["cswap"], 0, "{}", "")
        with patch.object(
            self.daemon.subprocess, "run", return_value=completed
        ) as child:
            self.assertIs(
                completed,
                self.daemon.subprocess.run(["cswap", "list", "--json"]),
            )
        self.assertEqual(
            "1", child.call_args.kwargs["env"]["SUBSWITCH_NETWORK_GUARD"]
        )
        with patch.object(
            self.daemon.subprocess, "run", return_value=completed
        ) as codex_child:
            self.daemon.subprocess.run(["codex", "exec", "probe"])
        self.assertEqual(
            "1", codex_child.call_args.kwargs["env"]["SUBSWITCH_NETWORK_GUARD"]
        )

    def test_probe_control_contract_reserves_records_and_shares_hour_backoff(self):
        clock = FakeSchedulerClock(1000.0, 100.0, "probe-cli-boot")
        episode = {"SUBSWITCH_PROBE_EPISODE": "cswap:test:one"}
        with patch.dict(os.environ, episode), contextlib.redirect_stdout(io.StringIO()) as output:
            code = self.daemon.control_probe_admit(
                "claude", "1", "usage", clock
            )
        self.assertEqual(0, code)
        self.assertEqual({
            "admitted": True,
            "cachedUsage": None,
            "explain": False,
            "kind": "usage",
            "provider": "claude",
            "reason": "due",
            "slot": "1",
        }, json.loads(output.getvalue()))

        with patch.dict(os.environ, episode), contextlib.redirect_stdout(io.StringIO()) as output:
            code = self.daemon.control_probe_record(
                "claude", "1", "usage", "429", None, clock
            )
        self.assertEqual(0, code)
        self.assertEqual({
            "kind": "usage",
            "provider": "claude",
            "recorded": True,
            "slot": "1",
            "status": "429",
        }, json.loads(output.getvalue()))

        clock.advance(3599.0)
        with patch.dict(
            os.environ, {"SUBSWITCH_PROBE_EPISODE": "daemon:next"}
        ), contextlib.redirect_stdout(io.StringIO()) as output:
            code = self.daemon.control_probe_admit(
                "claude", "1", "plan", clock
            )
        self.assertEqual(75, code)
        denied = json.loads(output.getvalue())
        self.assertFalse(denied["admitted"])
        self.assertEqual("backoff", denied["reason"])
        state = json.loads((self.config_root / "state.json").read_text())
        self.assertGreaterEqual(
            state["probeLedger"]["claude"]["1"]["backoff_original_duration"],
            3600,
        )

    def test_probe_control_episode_option_continues_a_list_reservation(self):
        clock = FakeSchedulerClock(1000.0, 100.0, "probe-cli-boot")
        episode = "cswap:list:slot-1"
        with patch.object(self.daemon, "SYSTEM_CLOCK", clock), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(0, self.daemon.control_main([
                "probe-admit", "--provider", "claude", "--slot", "1",
                "--kind", "usage", "--episode", episode,
            ]))
        with patch.object(self.daemon, "SYSTEM_CLOCK", clock), contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(0, self.daemon.control_main([
                "probe-admit", "--provider", "claude", "--slot", "1",
                "--kind", "identity", "--episode", episode,
            ]))
        self.assertTrue(json.loads(output.getvalue())["admitted"])
        state = json.loads((self.config_root / "state.json").read_text())
        self.assertEqual(
            ["usage", "identity"],
            state["probeLedger"]["claude"]["1"]["episode_kinds"],
        )

    def test_runtime_guard_stays_above_later_fake_urlopen_patch(self):
        class Resp:
            def read(self):
                return b"ok"

            def __enter__(self):
                return self

            def __exit__(self, *args):
                del args
                return False

        with patch.object(
            self.daemon.urllib.request, "urlopen", return_value=Resp()
        ) as fake_transport:
            with self.assertRaises(ProviderNetworkBypassError):
                self.daemon.urllib.request.urlopen("https://provider.invalid")

            result = self.daemon.provider_call(
                self.daemon.default_state(),
                self.daemon._provider_key("claude", "guard-test"),
                "direct",
                1000.0,
                {},
                self.log,
                lambda: self.daemon.urllib.request.urlopen(
                    "https://provider.invalid"
                ).read(),
                clock=FakeSchedulerClock(1000.0),
            )

        self.assertTrue(result.attempted)
        self.assertEqual(b"ok", result.value)
        fake_transport.assert_called_once_with("https://provider.invalid")

    def test_doctor_has_no_independent_provider_usage_command(self):
        """doctor reads persisted state; it may not open a second poll lane."""
        doctor = (REPO_ROOT / "bin" / "doctor.sh").read_text(encoding="utf-8")
        bypasses = [
            command for command in (
                "cswap list --json",
                "codexbar usage --provider codex --format json",
            ) if command in doctor
        ]
        self.assertEqual([], bypasses, "doctor provider bypasses: %s" % ", ".join(bypasses))

    def test_identity_change_invalidates_cache_and_makes_physical_slot_due_linux(self):
        """A new login has no matching observation and must be read next tick."""
        state = self.daemon.default_state()
        config = {"probing": {"directMinIntervalSeconds": 900}}
        clock = FakeSchedulerClock(1000.0)
        calls = []
        first_identity = "acct-a|a@example.com"
        second_identity = "acct-b|b@example.com"
        windows = (
            self.daemon.Window("weekly", 20.0, self.daemon.WindowKind.WEEKLY),
        )

        first = self.daemon.provider_call(
            state, self.daemon._provider_key("codex", "/home/codex"), "direct",
            1000.0, config, self.log,
            lambda: calls.append("token-a") or b"first",
            identity=first_identity, clock=clock,
        )
        self.assertTrue(first.attempted)
        self.daemon.record_direct_probe(
            state, self.daemon._provider_key("codex", "/home/codex"),
            1000.0, config, "success", windows,
            identity=first_identity, clock=clock,
        )

        # A rotated token for the same account is still the same identity and
        # therefore cannot spend a second interval budget.
        rotated = self.daemon.provider_call(
            state, self.daemon._provider_key("codex", "/home/codex"), "direct",
            1001.0, config, self.log,
            lambda: calls.append("rotated-token") or b"rotated",
            identity=first_identity, clock=clock,
        )
        self.assertFalse(rotated.attempted)
        self.assertEqual(windows, rotated.cached_windows)
        clock.advance(1.0)

        # Replacing the credential discards the old account's observation. The
        # retained physical ledger has no matching usage and is therefore due.
        changed = self.daemon.provider_call(
            state, self.daemon._provider_key("codex", "/home/codex"), "direct",
            1001.0, config, self.log,
            lambda: calls.append("token-b") or b"second",
            identity=second_identity, clock=clock,
        )
        self.assertTrue(changed.attempted)
        self.assertEqual("success", changed.reason)
        self.assertEqual((), changed.cached_windows)
        self.assertEqual(["token-a", "token-b"], calls)
        keys = list(state["probeLedger"]["codex"])
        self.assertEqual(["/home/codex"], keys)
        self.assertNotIn("windows", state["probeLedger"]["codex"]["/home/codex"])

    def test_backoff_restart_uses_monotonic_on_same_boot_and_wall_on_new_boot(self):
        state = self.daemon.default_state()
        config = {"probing": {"http429BackoffSeconds": 3600}}
        first_clock = FakeSchedulerClock(1000.0, 50.0, "boot-a")

        with self.assertRaises(urllib.error.HTTPError):
            self.daemon.provider_call(
                state, self.daemon._provider_key("claude", "1"), "direct",
                first_clock.now_wall(), config,
                self.log,
                lambda: (_ for _ in ()).throw(
                    urllib.error.HTTPError("https://provider.invalid", 429, "rate", {}, None)
                ),
                identity="a@example.test", clock=first_clock,
        )

        first_clock.jump_wall(86_400.0)
        denied_forward = self.daemon.provider_call(
            state, self.daemon._provider_key("claude", "1"), "plan",
            first_clock.now_wall(), config,
            self.log, lambda: "should-not-run", clock=first_clock,
        )
        self.assertEqual("backoff", denied_forward.reason)
        first_clock.jump_wall(-172_800.0)
        first_clock.advance(3600.0)
        admitted = self.daemon.provider_call(
            state, self.daemon._provider_key("claude", "1"), "plan",
            first_clock.now_wall(), config,
            self.log, lambda: "same-process-monotonic-expiry", clock=first_clock,
        )
        self.assertTrue(admitted.attempted)

        # Seed another 429 and reload it in a NEW process on the SAME boot.
        # Process-relative monotonic readings are incomparable, so the original
        # wall deadline releases this wait after its hour.
        first_clock.wall = 2000.0
        first_clock.mono = 5000.0
        with self.assertRaises(urllib.error.HTTPError):
            self.daemon.provider_call(
                state, self.daemon._provider_key("claude", "2"), "direct",
                first_clock.now_wall(), config,
                self.log,
                lambda: (_ for _ in ()).throw(
                    urllib.error.HTTPError("https://provider.invalid", 429, "rate", {}, None)
                ),
                identity="b@example.test", clock=first_clock,
            )
        restored = self.daemon.merge_state(json.loads(json.dumps(state)))
        restart_clock = FakeSchedulerClock(
            5600.0, 5010.0, "boot-a", "process-after-restart"
        )
        released_restart = self.daemon.provider_call(
            restored, self.daemon._provider_key("claude", "2"), "identity",
            restart_clock.now_wall(), config,
            self.log, lambda: "restart-wall-expired", clock=restart_clock,
        )
        self.assertTrue(released_restart.attempted)
        entry = restored["probeLedger"]["claude"]["2"]
        self.assertFalse(any(name.startswith("backoff_") for name in entry))

        # On a different boot, monotonic values are unrelated. Only the original
        # wall deadline can safely decide whether the persisted wait remains.
        first_clock.wall = 10_000.0
        first_clock.mono = 20_000.0
        with self.assertRaises(urllib.error.HTTPError):
            self.daemon.provider_call(
                state, self.daemon._provider_key("claude", "4"), "direct",
                first_clock.now_wall(), config, self.log,
                lambda: (_ for _ in ()).throw(
                    urllib.error.HTTPError("https://provider.invalid", 429, "rate", {}, None)
                ),
                clock=first_clock,
            )
        new_boot = self.daemon.merge_state(json.loads(json.dumps(state)))
        changed_boot_clock = FakeSchedulerClock(13_601.0, 1.0, "boot-b")
        changed_boot_result = self.daemon.provider_call(
            new_boot, self.daemon._provider_key("claude", "4"), "plan",
            changed_boot_clock.now_wall(), config, self.log,
            lambda: "new-boot-wall-expired", clock=changed_boot_clock,
        )
        self.assertTrue(changed_boot_result.attempted)

        success_clock = FakeSchedulerClock(3000.0, 7000.0, "epoch-a")
        with self.assertRaises(urllib.error.HTTPError):
            self.daemon.provider_call(
                state, self.daemon._provider_key("claude", "3"), "direct",
                success_clock.now_wall(), config, self.log,
                lambda: (_ for _ in ()).throw(
                    urllib.error.HTTPError("https://provider.invalid", 429, "rate", {}, None)
                ),
                clock=success_clock,
            )
        # Force never bypasses a 429. Freshness recovery is independently due.
        success_clock.advance(self.daemon.observation_freshness_seconds(config, "claude"))
        forced_success = self.daemon.provider_call(
            state, self.daemon._provider_key("claude", "3"), "identity",
            success_clock.now_wall(), config, self.log, lambda: "forced-success",
            force=True, clock=success_clock,
        )
        self.assertTrue(forced_success.attempted)
        success_entry = state["probeLedger"]["claude"]["3"]
        self.assertFalse(any(name.startswith("backoff_") for name in success_entry))




class Fold182022PortTests(SubswitchdTestCase):
    ROOT_CONFIG = {
        "probing": {"directMinIntervalSeconds": 900},
        "pendingSwitchMaxSeconds": 900,
        "claude": {"homes": ["/h/one", "/h/two"], "staleMaxSeconds": 30},
        "codex": {
            "homes": ["/h/active", "/h/peer"],
            "requireFiveHour": False,
            "staleMaxSeconds": 30,
        },
    }

    @staticmethod
    def _usage_entry(percent, observed_at, identity=None):
        reading = {
            "wall": observed_at,
            "mono": observed_at,
            "boot_id": "boot",
            "process_clock_id": "writer",
        }
        entry = {
            "reason": "success",
            "direct_reason": "success",
            "direct_observation_clock": dict(reading),
            "last_call_clock": dict(reading),
            "last_call_kind": "direct",
            "last_direct_probe_at": observed_at,
            "last_usage_probe_at": observed_at,
            "observed_at": observed_at,
            "source": "direct",
                "windows": [{
                    "name": "weekly", "used_percent": percent,
                    "kind": "weekly", "resets_at": 4_070_908_800.0,
            }],
            "call_outcomes": {"direct": {
                "reason": "success", "clock": dict(reading),
            }},
        }
        if identity is not None:
            entry["cache_identity"] = identity
        return entry

    def test_non_usage_outcome_cannot_poison_direct_observation_and_backoff_is_exponential(self):
        config = {"probing": {"directMinIntervalSeconds": 900}}
        windows = (self.daemon.Window(
            "weekly", 93.0, self.daemon.WindowKind.WEEKLY,
        ),)
        for provider in ("claude", "codex"):
            with self.subTest(provider=provider):
                state = self.daemon.default_state()
                key = self.daemon._provider_key(provider, "slot")
                clock = FakeSchedulerClock(1000.0, 10.0, "boot")
                episode = "episode-%s" % provider
                self.assertTrue(self.daemon.provider_call(
                    state, key, "direct", 1000.0, config, self.log,
                    lambda: windows, episode_id=episode, clock=clock,
                ).attempted)
                self.daemon.record_direct_probe(
                    state, key, 1000.0, config, "success", windows,
                    clock=clock,
                )
                clock.advance(1.0)
                with self.assertRaises(urllib.error.HTTPError):
                    self.daemon.provider_call(
                        state, key, "identity", 1001.0, config, self.log,
                        lambda: (_ for _ in ()).throw(urllib.error.HTTPError(
                            "https://provider.invalid", 429, "rate", {}, None,
                        )), episode_id=episode, clock=clock,
                    )
                entry = state["probeLedger"][provider]["slot"]
                self.assertEqual("success", entry["direct_reason"])
                self.assertEqual("http-429", entry["call_outcomes"]["identity"]["reason"])
                self.assertTrue(self.daemon._direct_observation_fresh(entry, 1060.0, 900.0))

        state = self.daemon.default_state()
        key = self.daemon._provider_key("codex", "/fixture/backoff")
        clock = FakeSchedulerClock(0.0, 0.0, "backoff")
        durations = []
        for attempt_at in (0.0, 60.0, 180.0, 420.0, 900.0):
            clock.wall = clock.mono = attempt_at
            with self.assertRaises(urllib.error.URLError):
                self.daemon.provider_call(
                    state, key, "direct", attempt_at, config, self.log,
                    lambda: (_ for _ in ()).throw(urllib.error.URLError("dns")),
                    episode_id="failure-%s" % attempt_at, clock=clock,
                )
            durations.append(state["probeLedger"]["codex"][key.slot]["backoff_original_duration"])
        self.assertEqual([60.0, 120.0, 240.0, 480.0, 900.0], durations)
        clock.wall = clock.mono = 1800.0
        self.daemon.provider_call(
            state, key, "direct", 1800.0, config, self.log,
            lambda: b"ok", episode_id="success", clock=clock,
        )
        self.assertEqual(0, state["probeLedger"]["codex"][key.slot]["consecutive_failures"])

    def test_same_episode_requires_matching_process_clock_identity(self):
        state = self.daemon.default_state()
        key = self.daemon._provider_key("claude", "episode-clock")
        episode = "persisted-episode"
        first_clock = FakeSchedulerClock(
            1_000.0, 100.0, "shared-boot", "process-before-restart"
        )

        first = self.daemon.provider_call(
            state, key, "identity", first_clock.wall, {}, self.log,
            lambda: "first", episode_id=episode, clock=first_clock,
        )
        self.assertTrue(first.attempted)

        restarted_clock = FakeSchedulerClock(
            1_001.0, 1.0, "shared-boot", "process-after-restart"
        )
        second = self.daemon.provider_call(
            state, key, "identity", restarted_clock.wall, {}, self.log,
            lambda: "second", episode_id=episode, clock=restarted_clock,
        )

        self.assertTrue(second.attempted)
        self.assertEqual("second", second.value)

    def test_observation_freshness_is_the_only_policy_scanner_and_control_clock(self):
        self.assertEqual(
            1200.0,
            self.daemon.observation_freshness_seconds(self.ROOT_CONFIG, "codex"),
        )
        for provider in ("claude", "codex"):
            policy = self.daemon.policy_config(
                self.ROOT_CONFIG[provider], self.ROOT_CONFIG, provider,
            )
            self.assertEqual(
                1200.0,
                policy.stale_max_seconds,
            )

        now = 2000.0
        account = self.daemon.AccountSnapshot(
            "/h/peer",
            (self.daemon.Window("weekly", 89.0, self.daemon.WindowKind.WEEKLY),),
            now - 60.0,
            probe_succeeded_at=now - 60.0,
            probe_allowed=True,
        )
        snapshot = self.daemon.ProviderSnapshot("codex", "/h/active", (account,))
        state = self.daemon.default_state()
        with patch.object(self.daemon, "resolve_incident") as resolved:
            self.daemon.scan_unusable_codex_fleet(
                self.ROOT_CONFIG["codex"], state, snapshot, now, self.log,
                False, runtime_config=self.ROOT_CONFIG,
            )
        self.assertTrue(any(call.args[3] == "fleet-unusable" for call in resolved.call_args_list))
        proof = self.daemon.daily_proof_line(
            self.ROOT_CONFIG, self.daemon.default_state(), {"codex": snapshot},
            {"raw_claude_processes": 0, "unregistered_claude_panes": 0},
            "codex", now, "2026-09-03", hostname="fixture",
        )
        self.assertIn("s=1/1", proof)

    def test_codex_freshness_follows_longer_direct_interval(self):
        config = {"probing": {"directMinIntervalSeconds": 1800}}
        state = self.daemon.default_state()
        key = self.daemon._provider_key("codex", "/fixture/ttl-ceiling")
        clock = FakeSchedulerClock(1000.0)
        windows = (self.daemon.Window(
            "weekly", 10.0, self.daemon.WindowKind.WEEKLY,
        ),)

        self.assertTrue(self.daemon.direct_probe_budget(
            state, key, 1000.0, config, self.log, clock=clock,
        ).allowed)
        self.daemon.record_direct_probe(
            state, key, 1000.0, config, "success", windows,
            probe_allowed=True, clock=clock,
        )
        clock.advance(1801.0)
        entry = state["probeLedger"]["codex"][key.slot]

        self.assertEqual(
            2100.0,
            self.daemon.observation_freshness_seconds(config, "codex"),
        )
        self.assertTrue(self.daemon._direct_observation_fresh(
            entry, 2801.0,
            self.daemon.observation_freshness_seconds(config, "codex"),
        ))
        self.assertTrue(self.daemon.direct_probe_budget(
            state, key, 2801.0, config, self.log, clock=clock,
        ).allowed)
        self.assertEqual(
            2100.0,
            self.daemon.observation_freshness_seconds(config, "claude"),
        )

    def test_configured_freshness_below_interval_warns_once(self):
        self.daemon._LOW_FRESHNESS_CONFIG_WARNED.clear()
        config = {"probing": {
            "directMinIntervalSeconds": 900,
            "observationFreshnessSeconds": 1100,
        }}
        self.daemon.warn_configured_freshness_below_interval(config, self.log)
        self.daemon.warn_configured_freshness_below_interval(config, self.log)
        self.assertEqual(1200.0, self.daemon.observation_freshness_seconds(config, "claude"))
        self.assertEqual(1200.0, self.daemon.observation_freshness_seconds(config, "codex"))
        self.assertEqual(
            1,
            self.log.path.read_text(encoding="utf-8").count(
                "observationFreshnessSeconds (1100.0) is below"
            ),
        )

    def test_fieldwise_merge_keeps_newest_successful_usage_and_each_outcome_clock(self):
        memory = self._usage_entry(10.0, 100.0)
        memory["call_outcomes"]["identity"] = {
            "reason": "http-429",
            "clock": {"wall": 110.0, "mono": 110.0, "boot_id": "boot", "process_clock_id": "a"},
        }
        memory["last_outcome_kind"] = "identity"
        memory["last_outcome_clock"] = dict(memory["call_outcomes"]["identity"]["clock"])
        memory["reason"] = "http-429"
        disk = self._usage_entry(93.0, 105.0)
        disk["direct_until_wall"] = 1005.0
        merged = self.daemon._merge_probe_entry(memory, disk)
        self.assertEqual(93.0, self.daemon._ledger_windows(merged)[0].used_percent)
        self.assertEqual("http-429", merged["call_outcomes"]["identity"]["reason"])
        self.assertEqual("success", merged["call_outcomes"]["direct"]["reason"])
        self.assertEqual(1005.0, merged["direct_until_wall"])

    def test_failed_direct_writer_cannot_overwrite_newer_cswap_success(self):
        state = self.daemon.default_state()
        key = self.daemon._provider_key("claude", "1")
        state["probeLedger"]["claude"]["1"] = self._usage_entry(10.0, 100.0)
        self.daemon.STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        self.daemon.STATE_PATH.write_text(json.dumps(state), encoding="utf-8")
        clock = FakeSchedulerClock(110.0, 110.0, "boot")
        self.assertTrue(self.daemon.direct_probe_budget(
            state, key, 110.0, self.ROOT_CONFIG, self.log,
            force=True, clock=clock,
        ).allowed)
        disk = self.daemon.default_state()
        disk["probeLedger"]["claude"]["1"] = self._usage_entry(93.0, 105.0)
        self.daemon.STATE_PATH.write_text(json.dumps(disk), encoding="utf-8")
        self.daemon.record_direct_probe(
            state, key, 110.0, self.ROOT_CONFIG, "transport-returned",
            clock=clock,
        )
        merged = state["probeLedger"]["claude"]["1"]
        self.assertEqual(93.0, self.daemon._ledger_windows(merged)[0].used_percent)
        self.assertEqual(105.0, merged["observed_at"])
        self.assertEqual("success", merged["direct_reason"])
        self.assertEqual("transport-returned", merged["call_outcomes"]["direct"]["reason"])

    def test_returned_switch_failures_are_paced_and_only_landed_success_resets(self):
        state = self.daemon.default_state()
        key = self.daemon._provider_key("claude", "2")
        clock = FakeSchedulerClock(0.0, 0.0, "switch")
        result = self.daemon.provider_call(
            state, key, "switch", 0.0, self.ROOT_CONFIG, self.log,
            lambda: (1, "", "HTTP 500"), clock=clock,
        )
        self.assertTrue(result.attempted)
        self.assertEqual("http-500", result.reason)
        entry = state["probeLedger"]["claude"][self.daemon.SWITCH_LEDGER_SLOT]
        self.assertEqual(60.0, entry["backoff_original_duration"])
        self.assertNotIn("switch_until_wall", entry)

        clock.advance(60.0)
        decision = self.daemon.SwitchDecision("claude", "fixture", "1", "2")
        with patch.object(self.daemon, "run_command", return_value=(0, json.dumps({
            "activeAccountNumber": 1,
        }), "")):
            self.assertFalse(self.daemon.execute_switch(
                decision, True, self.log, state, 60.0, self.ROOT_CONFIG,
                clock=clock,
            ))
        entry = state["probeLedger"]["claude"][self.daemon.SWITCH_LEDGER_SLOT]
        self.assertEqual("switch-not-landed", entry["call_outcomes"]["switch"]["reason"])

    def test_removed_pending_target_is_dropped_once_and_open_incident_resolved(self):
        state = self.daemon.default_state()
        state["pendingSwitch"] = {"claude": {"target": "3", "at": 1.0, "misses": 7}}
        incident = self.daemon.incident_id("claude", "3", "switch-not-landing")
        state["incidents"][incident] = {
            "id": incident, "provider": "claude", "subject": "3",
            "kind": "switch-not-landing", "status": "open", "openSent": True,
        }
        window = self.daemon.Window("weekly", 10.0, self.daemon.WindowKind.WEEKLY)
        snapshots = {"claude": self.daemon.ProviderSnapshot(
            "claude", "1", (
                self.daemon.AccountSnapshot("1", (window,), 100.0),
                self.daemon.AccountSnapshot("2", (window,), 100.0),
            ),
        )}
        self.daemon.drop_ineligible_pending_switches(
            self.ROOT_CONFIG, state, snapshots, 100.0, self.log,
        )
        self.assertNotIn("claude", state["pendingSwitch"])
        self.assertEqual("resolved", state["incidents"][incident]["status"])
        lines = [line for line in self.log.path.read_text().splitlines() if "target left the roster" in line]
        self.assertEqual(1, len(lines))
        self.assertIn(" INFO ", lines[0])

    def test_claude_identity_rekey_to_new_credential_account_invalidates_usage(self):
        state = self.daemon.default_state()
        old_digest = self.daemon._identity_digest("org-old|old@example.test")
        state["claudeIdentities"]["1"] = {"org": "org-old", "email": "old@example.test"}
        state["probeLedger"]["claude"]["1"] = self._usage_entry(93.0, 99.0, old_digest)
        state["claudeTelemetry"] = {"at": 100.0, "payload": {
            "activeAccountNumber": 1,
            "accounts": [
                # A cwap roster copies these fields from the slot credential file.
                {"number": 1, "organizationUuid": "org-new", "email": "new@example.test"},
                {"number": 1, "organizationUuid": "org-new", "email": "new@example.test"},
            ],
        }}
        self.daemon.guard_claude_identities(state, 100.0, self.log)
        self.assertEqual({}, state.get("identityCollisions", {}))
        entry = state["probeLedger"]["claude"]["1"]
        self.assertEqual(
            self.daemon._identity_digest("org-new|new@example.test"),
            entry["cache_identity"],
        )
        self.assertFalse(self.daemon._ledger_windows(entry))
        self.assertIn(" INFO ", self.log.path.read_text())


class ClaudeCollectorTests(SubswitchdTestCase):
    def test_cache_roster_failure_keeps_switch_unlanded_but_peer_budget_open(self):
        now = 1000.0
        payload = {
            "activeAccountNumber": 1,
            "accounts": [
                {
                    "number": 1,
                    "email": "one@example.test",
                    "usageStatus": "ok",
                    "usageAgeSeconds": 0,
                    "usage": {
                        "fiveHour": {
                            "pct": 100.0, "resetsAt": "2099-01-01T00:00:00Z"
                        },
                        "sevenDay": {
                            "pct": 20.0, "resetsAt": "2099-01-08T00:00:00Z"
                        },
                    },
                },
                {
                    "number": 2,
                    "email": "two@example.test",
                    "usageStatus": "ok",
                    "usageAgeSeconds": 0,
                    "usage": {
                        "fiveHour": {
                            "pct": 10.0, "resetsAt": "2099-01-01T00:00:00Z"
                        },
                        "sevenDay": {
                            "pct": 20.0, "resetsAt": "2099-01-08T00:00:00Z"
                        },
                    },
                },
            ],
        }
        state = self.daemon.default_state()
        state["claudeTelemetry"] = {"at": now - 60.0, "payload": payload}
        config = {"probing": {"http429BackoffSeconds": 3600}}
        clock = FakeSchedulerClock(now, now, "boot-a")

        calls = []

        def fake_command(arguments, **kwargs):
            del kwargs
            calls.append(arguments)
            if arguments[:2] == ["cswap", "switch"]:
                return 0, json.dumps({"activeAccountNumber": int(arguments[2])}), ""
            return 0, "{}", ""

        with patch.object(
            self.daemon, "_run_claude_roster", return_value=(1, "", "cache unavailable")
        ), patch.object(self.daemon, "run_command", side_effect=fake_command):
            snapshot = self.daemon.collect_claude(
                {"directFallback": False, "planGuard": False},
                now,
                self.log,
                state,
                runtime_config=config,
                clock=clock,
            )
            result = self.daemon.evaluate(
                snapshot, self.daemon.PolicyState(), self.daemon.PolicyConfig(), now
            )
            switch = next(
                decision for decision in result.decisions
                if isinstance(decision, self.daemon.SwitchDecision)
            )
            budget = self.daemon.direct_probe_budget(
                state,
                self.daemon._provider_key("claude", "2"),
                now,
                config,
                self.log,
                reserve=False,
                clock=clock,
            )
            switched = self.daemon.execute_switch(
                switch, True, self.log, state, now, config, clock=clock
            )

        self.assertTrue(budget.allowed)
        self.assertEqual("2", switch.to_account_id)
        self.assertFalse(switched)
        self.assertEqual(
            [["cswap", "switch", "2", "--json", "--no-probe"]],
            calls,
        )

    def test_outer_telemetry_429_uses_cache_without_backing_off_a_guessed_slot(self):
        payload = {
            "activeAccountNumber": 1,
            "accounts": [{
                "number": 1,
                "email": "one@example.test",
                "usageStatus": "ok",
                "usageAgeSeconds": 0,
                "usage": {
                    "fiveHour": {"pct": 34.0},
                    "sevenDay": {"pct": 20.0},
                },
            }],
        }
        state = self.daemon.default_state()
        state["claudeTelemetry"] = {"at": 900.0, "payload": payload}
        config = {"probing": {"http429BackoffSeconds": 3600}}
        with patch.object(
            self.daemon, "_run_claude_roster", return_value=(1, "", "cache unavailable")
        ) as transport:
            first = self.daemon.collect_claude(
                {"directFallback": False, "planGuard": False}, 1000.0, self.log, state,
                runtime_config=config,
            )
            second = self.daemon.collect_claude(
                {"directFallback": False, "planGuard": False}, 1001.0, self.log, state,
                runtime_config=config,
            )
        self.assertEqual(2, transport.call_count)
        self.assertEqual(("1",), tuple(account.account_id for account in first.accounts))
        self.assertEqual(("1",), tuple(account.account_id for account in second.accounts))
        self.assertEqual(900.0, state["claudeTelemetry"]["at"])
        self.assertNotIn("fleet", state["probeLedger"]["claude"])



class ClaudeCompatibilityTests(SubswitchdTestCase):
    def test_exact_compatibility_schema_maps_universal_and_scoped_windows(self):
        snapshot, command = self.claude_collect(self.claude_payload())
        arguments = command.call_args.args[0]
        if self.d.sys.platform.startswith("linux"):
            self.assertEqual("roster", arguments[2])
            self.assertEqual("--json", arguments[3])
        else:
            self.assertEqual("-c", arguments[1])
            self.assertIn("fetch=set()", arguments[2])
        self.assertEqual("1", snapshot.active_account_id)
        account = snapshot.accounts[0]
        self.assertEqual(1000.0, account.observed_at)
        self.assertEqual(
            [("fiveHour", 12.5, "five_hour"), ("sevenDay", 34.0, "weekly"),
             ("scoped:model-specific-window", 8.0, "weekly")],
            [(item.name, item.used_percent, item.kind.value) for item in account.windows],
        )

    def test_malformed_and_missing_accounts_are_unknown(self):
        with patch.object(self.d, "run_command", return_value=(0, "not-json", "")):
            self.assertEqual((), self.d.collect_claude({}, 1000, self.log).accounts)
        snapshot, _ = self.claude_collect({"activeAccountNumber": 1, "accounts": {}})
        self.assertEqual((), snapshot.accounts)

    def test_missing_age_and_missing_five_hour_remain_unknown(self):
        raw = self.claude_payload()["accounts"][0]
        raw.pop("usageAgeSeconds")
        snapshot, _ = self.claude_collect({"activeAccountNumber": 1, "accounts": [raw]})
        self.assertGreater(snapshot.accounts[0].error is None and 1000 - snapshot.accounts[0].observed_at, 900)
        raw = self.claude_payload()["accounts"][0]
        raw["usage"] = {"sevenDay": {"pct": 1}}
        snapshot, _ = self.claude_collect({"activeAccountNumber": 1, "accounts": [raw]})
        self.assertFalse(snapshot.accounts[0].reset_evidence_complete)
        evaluation = self.d.evaluate_account(snapshot.accounts[0], self.d.PolicyConfig(), 1000)
        self.assertFalse(evaluation.known)
        self.assertIn("reset", evaluation.unknown_reason)

    def test_newer_cached_ok_marks_observation_time_for_auth_latch_recovery(self):
        now = 1060.0
        snapshot, _ = self.claude_collect(
            self.claude_payload(usageAgeSeconds=30),
            config={"directFallback": False, "planGuard": False},
            now=now,
        )

        self.assertEqual(1030.0, snapshot.accounts[0].probe_succeeded_at)
        state = self.d.PolicyState(
            auth_dead_accounts={"claude": {"1": True}},
            auth_dead_at={"claude": {"1": 1000.0}},
        )
        result = self.d.evaluate(snapshot, state, self.d.PolicyConfig(), now)
        self.assertNotIn(
            "1", result.next_state.auth_dead_accounts.get("claude", {})
        )

    def test_older_cached_ok_retains_auth_latch_and_streak_until_failover(self):
        config = self.d.PolicyConfig(
            unknown_ticks=2,
            cooldown_seconds=0.0,
            harvest_enabled=False,
        )
        active_windows = (
            self.d.Window("fiveHour", 10.0, self.d.WindowKind.FIVE_HOUR),
            self.d.Window("sevenDay", 20.0, self.d.WindowKind.WEEKLY),
        )
        target_windows = (
            self.d.Window("fiveHour", 5.0, self.d.WindowKind.FIVE_HOUR),
            self.d.Window("sevenDay", 5.0, self.d.WindowKind.WEEKLY),
        )
        failed = self.d.ProviderSnapshot(
            "claude",
            "1",
            (
                self.d.AccountSnapshot(
                    "1", active_windows, 1000.0,
                    probe_error="auth:http_status=401",
                ),
                self.d.AccountSnapshot("2", target_windows, 1000.0),
            ),
        )
        latched = self.d.evaluate(
            failed, self.d.PolicyState(), config, 1000.0
        ).next_state
        self.assertEqual(
            {"1": True}, latched.auth_dead_accounts.get("claude", {})
        )
        self.assertNotIn("claude", latched.unknown_active_ticks)

        payload = self.claude_payload(usageAgeSeconds=120)
        payload["accounts"].append(
            self.claude_payload(
                number=2,
                active=False,
                email="two@example.test",
                usageAgeSeconds=0,
            )["accounts"][0]
        )
        payload["accounts"][1]["usage"]["fiveHour"]["pct"] = 5
        payload["accounts"][1]["usage"]["sevenDay"]["pct"] = 5
        cached, _ = self.claude_collect(
            payload,
            config={"directFallback": False, "planGuard": False},
            now=1060.0,
        )

        result = self.d.evaluate(cached, latched, config, 1060.0)
        self.assertEqual(940.0, cached.accounts[0].probe_succeeded_at)
        self.assertIn(
            "1", result.next_state.auth_dead_accounts.get("claude", {})
        )
        switches = [
            decision for decision in result.decisions
            if isinstance(decision, self.d.SwitchDecision)
        ]
        self.assertEqual(
            [("1", "2")],
            [
                (decision.from_account_id, decision.to_account_id)
                for decision in switches
            ],
        )

    def test_stale_access_token_fallback_uses_own_home_only(self):
        home = Path(self.tempdir.name) / "claude-1"
        home.mkdir()
        (home / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {"accessToken": "own-access"}}))
        os.chmod(home / ".credentials.json", 0o600)
        raw = self.claude_payload()["accounts"][0]
        raw["usageAgeSeconds"] = 901
        direct = {"limits": [
            {
                "kind": "session",
                "percent": 21,
                "resets_at": "2026-08-27T18:00:00Z",
            },
            {
                "kind": "weekly_all",
                "percent": 34,
                "resets_at": "2026-09-01T00:00:00Z",
            },
        ]}
        daemon_state = self.d.default_state()
        with patch.object(self.d, "_claude_token_email", side_effect=self.verified_claude_owner), \
             patch.object(self.d.urllib.request, "urlopen", return_value=Response(direct)) as open_url:
            snapshot = self.direct_claude_collect(
                {"activeAccountNumber": 1, "accounts": [raw]},
                {"homes": [str(home)], "planGuard": False},
                daemon_state,
                1000,
            )
        self.assertEqual(1000, snapshot.accounts[0].observed_at)
        self.assertEqual("Bearer own-access", open_url.call_args.args[0].headers["Authorization"])

    def test_active_429_backoff_expires_then_reprobes_after_cached_usage_expires(self):
        home = Path(self.tempdir.name) / "claude-1"
        home.mkdir()
        (home / ".credentials.json").write_text(json.dumps({
            "claudeAiOauth": {"accessToken": "own-access"},
        }))
        os.chmod(home / ".credentials.json", 0o600)
        payload = self.claude_payload()
        payload["accounts"][0]["usageStatus"] = "error"

        cache_key = "1"
        cached = (
            self.d.Window(
                "fiveHour", 34.0, self.d.WindowKind.FIVE_HOUR, 4_070_908_800.0
            ),
            self.d.Window(
                "sevenDay", 20.0, self.d.WindowKind.WEEKLY, 4_071_513_600.0
            ),
        )
        daemon_state = self.d.default_state()
        self.seed_claude_identity(daemon_state, home)
        clock = FakeSchedulerClock(700.0, 700.0, "linux-test-boot")
        self.d.record_direct_probe(
            daemon_state, self.d._provider_key("claude", cache_key),
            700.0, {}, "success", cached,
            identity="org-one|one@example.test", clock=clock,
        )
        error = urllib.error.HTTPError("u", 429, "Too Many", {}, None)
        state = self.d.PolicyState()
        switches = []
        reasons = []
        final_active = None
        with patch.object(
            self.d, "run_command", return_value=(0, json.dumps(payload), "")
        ), patch.object(
            self.d.urllib.request, "urlopen", side_effect=error
        ) as probe:
            # Direct cadence and evidence freshness are separate: the failed
            # read at t=1600 does not erase the cache, valid until t=1900.
            # After freshness expires the snapshot must become unknown.
            for tick in range(19):
                now = 1000.0 + tick * 60
                clock.mono = now
                snap = self.direct_claude_collect(
                    payload,
                    {"homes": [str(home)], "planGuard": False},
                    daemon_state,
                    now,
                    clock,
                )
                active = next(a for a in snap.accounts if a.account_id == "1")
                final_active = active
                if now < 1900.0:
                    self.assertIsNone(active.probe_error)
                    self.assertEqual(cached, active.windows)
                else:
                    self.assertEqual("direct probe skipped: backoff", active.probe_error)
                result = self.d.evaluate(
                    snap, state, self.d.PolicyConfig(), now
                )
                switches.extend(
                    d for d in result.decisions
                    if isinstance(d, self.d.SwitchDecision)
                )
                reasons.extend(
                    d.reason for d in result.decisions
                    if isinstance(d, self.d.NoneDecision)
                )
                state = result.next_state

        self.assertEqual([], switches)
        self.assertEqual(3, state.unknown_active_ticks["claude"])
        self.assertEqual(1, probe.call_count)
        self.assertEqual(
            5200.0,
            daemon_state["probeLedger"]["claude"][cache_key]["backoff_until_wall"],
        )
        self.assertEqual((), final_active.windows)
        self.assertTrue(
            all("stay: usage unknown" in reason for reason in reasons[-2:])
        )
        self.assertIn("no cached usage", reasons[-1])

    def test_live_profile_401_fails_over_in_same_tick(self):
        home = Path(self.tempdir.name) / "claude-1"
        home.mkdir()
        (home / ".credentials.json").write_text(json.dumps({
            "claudeAiOauth": {"accessToken": "live"},
        }))
        os.chmod(home / ".credentials.json", 0o600)
        payload = self.claude_payload()
        payload["accounts"][0]["usageStatus"] = "error"
        peer = self.claude_payload(
            number=2,
            active=False,
            email="two@example.test",
        )["accounts"][0]
        payload["accounts"].append(peer)

        profile_401 = urllib.error.HTTPError("u", 401, "Unauthorized", {}, None)
        daemon_state = self.d.default_state()
        clock = FakeSchedulerClock(1000.0, 1000.0, "linux-test-boot")
        state = self.d.PolicyState()
        switches = []
        reasons = []
        with patch.object(
            self.d, "run_command", return_value=(0, json.dumps(payload), "")
        ), patch.object(
            self.d, "_claude_token_email", side_effect=profile_401
        ) as identity_probe, patch.object(
            self.d, "_claude_direct_windows", return_value=tuple()
        ) as usage_probe:
            snap = self.direct_claude_collect(
                payload, {"homes": [str(home)], "planGuard": False},
                daemon_state, 1000.0, clock,
            )
            active = next(a for a in snap.accounts if a.account_id == "1")
            self.assertEqual("HTTP 401", active.probe_error)
            result = self.d.evaluate(snap, state, self.d.PolicyConfig(), 1000.0)
            switches.extend(
                decision for decision in result.decisions
                if isinstance(decision, self.d.SwitchDecision)
            )
            reasons.extend(
                decision.reason for decision in result.decisions
                if isinstance(decision, self.d.NoneDecision)
            )

        self.assertEqual(1, len(switches))
        self.assertEqual("2", switches[0].to_account_id)
        self.assertEqual(1, identity_probe.call_count)
        self.assertEqual(0, usage_probe.call_count)
        self.assertEqual([], reasons)

    def test_omitted_active_cswap_slot_probes_live_credential_and_fails_over_on_tick_three(self):
        """The active slot must remain probeable even when cswap omits it."""
        active_home = Path(self.tempdir.name) / "claude-1"
        active_home.mkdir()
        (active_home / ".credentials.json").write_text(json.dumps({
            "claudeAiOauth": {"accessToken": "live"},
        }))
        os.chmod(active_home / ".credentials.json", 0o600)
        peer = self.claude_payload(
            number=2, active=False, email="two@example.test",
        )["accounts"][0]
        # list's active pointer says slot 1, but its entries are stale and omit
        # slot 1 entirely.  The live credential has a confirmed 401.
        payload = {"activeAccountNumber": 1, "accounts": [peer]}
        profile_401 = urllib.error.HTTPError("u", 401, "Unauthorized", {}, None)
        daemon_state = self.d.default_state()
        self.seed_claude_identity(daemon_state, active_home)
        clock = FakeSchedulerClock(1000.0, 1000.0, "linux-test-boot")
        state = self.d.PolicyState()
        switches = []
        with patch.object(
            self.d, "run_command", return_value=(0, json.dumps(payload), "")
        ), patch.object(
            self.d, "_claude_token_email", side_effect=profile_401
        ) as identity_probe:
            for tick in range(3):
                now = 1000.0 + tick * 60
                snap = self.direct_claude_collect(
                    payload,
                    {"homes": [str(active_home)], "planGuard": False},
                    daemon_state,
                    now,
                    clock,
                )
                active = next(a for a in snap.accounts if a.account_id == "1")
                self.assertEqual("HTTP 401", active.probe_error)
                result = self.d.evaluate(snap, state, self.d.PolicyConfig(), now)
                switches.extend(
                    decision for decision in result.decisions
                    if isinstance(decision, self.d.SwitchDecision)
                )
                state = result.next_state

        # The first confirmed 401 blocks this exact access-token digest.  The
        # cached HTTP 401 remains policy evidence on later ticks, so failover
        # still happens without re-sending a known-expired credential.
        self.assertEqual(1, identity_probe.call_count)
        self.assertEqual(["2"], [decision.to_account_id for decision in switches])

    def test_omitted_active_slot_keeps_known_identity_and_reaches_100_percent_usage_probe(self):
        """A partial cswap list must retain the active slot's verified email."""
        active_home = Path(self.tempdir.name) / "claude-1"
        active_home.mkdir()
        (active_home / ".credentials.json").write_text(json.dumps({
            "claudeAiOauth": {"accessToken": "live"},
        }))
        os.chmod(active_home / ".credentials.json", 0o600)
        full = self.claude_payload()
        omitted = {"activeAccountNumber": 1, "accounts": []}
        state = self.d.default_state()
        exhausted = (
            self.d.Window("fiveHour", 100.0, self.d.WindowKind.FIVE_HOUR),
            self.d.Window("sevenDay", 100.0, self.d.WindowKind.WEEKLY),
        )
        with patch.object(
            self.d, "run_command", return_value=(0, json.dumps(full), "")
        ), patch.object(
            self.d, "_claude_token_email", side_effect=self.verified_claude_owner
        ) as identity_probe, patch.object(
            self.d, "_claude_direct_windows", return_value=exhausted
        ) as usage_probe:
            self.d.collect_claude(
                {"homes": [str(active_home)], "directFallback": False},
                1000.0, self.log, state,
            )
            self.d.guard_claude_identities(state, 1000.0, self.log)
            snapshot = self.direct_claude_collect(
                omitted,
                {"homes": [str(active_home)], "planGuard": False},
                state,
                2000.0,
            )

        active = snapshot.accounts[0]
        self.assertEqual("live", identity_probe.call_args.args[0])
        self.assertEqual("live", usage_probe.call_args.args[0])
        self.assertEqual([100.0, 100.0], [window.used_percent for window in active.windows])
        self.assertEqual(2000.0, active.probe_succeeded_at)

    def test_omitted_active_slot_carries_identity_to_401_usage_probe(self):
        """A real direct usage 401 remains explicit auth evidence, not wrapper text."""
        active_home = Path(self.tempdir.name) / "claude-1"
        active_home.mkdir()
        (active_home / ".credentials.json").write_text(json.dumps({
            "claudeAiOauth": {"accessToken": "live"},
        }))
        os.chmod(active_home / ".credentials.json", 0o600)
        full = self.claude_payload()
        omitted = {"activeAccountNumber": 1, "accounts": []}
        state = self.d.default_state()
        usage_401 = urllib.error.HTTPError("u", 401, "Unauthorized", {}, None)
        with patch.object(
            self.d, "run_command", return_value=(0, json.dumps(full), "")
        ), patch.object(
            self.d, "_claude_token_email", side_effect=self.verified_claude_owner
        ), patch.object(
            self.d, "_claude_direct_windows", side_effect=usage_401
        ) as usage_probe:
            self.d.collect_claude(
                {"homes": [str(active_home)], "directFallback": False},
                1000.0, self.log, state,
            )
            self.d.guard_claude_identities(state, 1000.0, self.log)
            snapshot = self.direct_claude_collect(
                omitted,
                {"homes": [str(active_home)], "planGuard": False},
                state,
                2000.0,
            )

        self.assertEqual("live", usage_probe.call_args.args[0])
        self.assertEqual("auth-401", snapshot.accounts[0].probe_error)

    def test_fresh_direct_cache_denial_stays_known_without_transport(self):
        home = Path(self.tempdir.name) / "claude-1"
        home.mkdir()
        (home / ".credentials.json").write_text(json.dumps({
            "claudeAiOauth": {"accessToken": "own-access"},
        }))
        os.chmod(home / ".credentials.json", 0o600)
        payload = self.claude_payload()
        payload["accounts"][0]["usageStatus"] = "error"
        cache_key = "1"
        cached = (
            self.d.Window(
                "fiveHour", 34.0, self.d.WindowKind.FIVE_HOUR, 4_070_908_800.0
            ),
            self.d.Window(
                "sevenDay", 20.0, self.d.WindowKind.WEEKLY, 4_071_513_600.0
            ),
        )
        daemon_state = self.d.default_state()
        self.seed_claude_identity(daemon_state, home)
        clock = FakeSchedulerClock(700.0, 700.0, "linux-test-boot")
        self.d.direct_probe_budget(
            daemon_state, self.d._provider_key("claude", cache_key),
            700.0, {}, self.log, identity="org-one|one@example.test", clock=clock,
        )
        self.d.record_direct_probe(
            daemon_state, self.d._provider_key("claude", cache_key),
            700.0, {}, "success", cached,
            identity="org-one|one@example.test", clock=clock,
        )
        clock.wall = clock.mono = 1000.0
        error = urllib.error.URLError("offline")
        with patch.object(
            self.d, "_claude_token_email", side_effect=self.verified_claude_owner
        ), patch.object(
            self.d.urllib.request, "urlopen", side_effect=error
        ) as probe:
            snap = self.direct_claude_collect(
                payload,
                {"homes": [str(home)], "planGuard": False},
                daemon_state,
                1000.0,
                clock,
            )

        active = next(a for a in snap.accounts if a.account_id == "1")
        self.assertIsNone(active.error)
        self.assertIsNone(active.probe_error)
        self.assertEqual(cached, active.windows)
        probe.assert_not_called()
        self.assertEqual(
            1600.0,
            daemon_state["probeLedger"]["claude"][cache_key]["direct_until_wall"],
        )
        result = self.d.evaluate(
            snap, self.d.PolicyState(), self.d.PolicyConfig(), 1000.0
        )
        self.assertEqual([], [
            decision for decision in result.decisions
            if isinstance(decision, self.d.SwitchDecision)
        ])
        self.assertEqual(
            "active account is below all thresholds",
            result.decisions[-1].reason,
        )

    def test_newer_actionable_roster_limit_survives_older_current_direct_cache(self):
        """A denied refresh must not hide newer policy-valid roster evidence."""
        home = Path(self.tempdir.name) / "claude-1"
        home.mkdir()
        (home / ".credentials.json").write_text(json.dumps({
            "claudeAiOauth": {"accessToken": "own-access"},
        }))
        os.chmod(home / ".credentials.json", 0o600)
        payload = self.claude_payload(usageAgeSeconds=700)
        payload["accounts"][0]["usage"]["fiveHour"]["pct"] = 100
        payload["accounts"].append(self.claude_payload(
            number=2,
            active=False,
            email="two@example.test",
            usageAgeSeconds=5,
        )["accounts"][0])

        payload["accounts"][0]["accessTokenDigest"] = hashlib.sha256(b"own-access").hexdigest()
        cache_key = "1"
        daemon_state = self.d.default_state()
        self.seed_claude_identity(daemon_state, home)
        clock = FakeSchedulerClock(200.0, 200.0, "linux-test-boot")
        self.d.direct_probe_budget(
            daemon_state, self.d._provider_key("claude", cache_key),
            200.0, {}, self.log, identity="org-one|one@example.test", clock=clock,
        )
        self.d.record_direct_probe(
            daemon_state, self.d._provider_key("claude", cache_key),
            200.0, {}, "success",
            (
                self.d.Window("fiveHour", 10.0, self.d.WindowKind.FIVE_HOUR),
                self.d.Window("sevenDay", 20.0, self.d.WindowKind.WEEKLY),
            ),
            identity="org-one|one@example.test", clock=clock,
        )
        clock.wall = clock.mono = 1000.0
        error = urllib.error.HTTPError("u", 429, "Too Many", {}, None)
        with patch.object(
            self.d, "run_command", return_value=(0, json.dumps(payload), "")
        ), patch.object(
            self.d, "_claude_token_email", side_effect=self.verified_claude_owner
        ), patch.object(
            self.d.urllib.request, "urlopen", side_effect=error
        ):
            snap = self.direct_claude_collect(
                payload,
                {"homes": [str(home)], "planGuard": False},
                daemon_state,
                1000.0,
                clock,
            )

        active = next(account for account in snap.accounts if account.account_id == "1")
        self.assertEqual(300.0, active.observed_at)
        self.assertEqual(100.0, active.windows[0].used_percent)
        self.assertIsNone(active.probe_error)
        result = self.d.evaluate(
            snap, self.d.PolicyState(), self.d.PolicyConfig(), 1000.0
        )
        switches = [
            decision for decision in result.decisions
            if isinstance(decision, self.d.SwitchDecision)
        ]
        self.assertEqual(
            [("2", "hard limit: window reached 100%")],
            [(decision.to_account_id, decision.reason) for decision in switches],
        )

    def test_expired_confirmed_limit_stays_actionable_until_newer_success(self):
        """A failed refresh cannot age away 100%; newer valid usage replaces it."""
        exhausted_payload = self.claude_payload(
            usageStatus="unavailable", usage=None,
        )
        exhausted_payload["accounts"].append(self.claude_payload(
            number=2,
            active=False,
            email="two@example.test",
            usageAgeSeconds=0,
        )["accounts"][0])
        cache_key = "1"
        exhausted = (
            self.d.Window(
                "fiveHour", 100.0, self.d.WindowKind.FIVE_HOUR, 4_070_908_800.0
            ),
            self.d.Window(
                "sevenDay", 20.0, self.d.WindowKind.WEEKLY, 4_071_513_600.0
            ),
        )
        daemon_state = self.d.default_state()
        clock = FakeSchedulerClock(1000.0, 1000.0, "linux-test-boot")
        self.d.record_direct_probe(
            daemon_state, self.d._provider_key("claude", cache_key),
            1000.0, {}, "success", exhausted,
            identity="org-one|one@example.test", clock=clock,
        )
        self.d.record_direct_probe(
            daemon_state, self.d._provider_key("claude", cache_key),
            1000.0, {}, "http-429",
            identity="org-one|one@example.test", clock=clock,
        )

        with patch.object(
            self.d, "run_command", return_value=(0, json.dumps(exhausted_payload), "")
        ):
            clock.wall = clock.mono = 2000.0
            exhausted_snapshot = self.direct_claude_collect(
                exhausted_payload,
                {"planGuard": False},
                daemon_state,
                2000.0,
                clock,
            )

        active = next(
            account for account in exhausted_snapshot.accounts
            if account.account_id == "1"
        )
        self.assertEqual(exhausted, active.windows)
        result = self.d.evaluate(
            exhausted_snapshot, self.d.PolicyState(), self.d.PolicyConfig(), 2000.0
        )
        self.assertEqual(
            ["2"],
            [
                decision.to_account_id for decision in result.decisions
                if isinstance(decision, self.d.SwitchDecision)
            ],
        )

        recovered_payload = self.claude_payload(usageAgeSeconds=0)
        recovered_payload["accounts"][0]["usage"]["fiveHour"]["pct"] = 10
        with patch.object(
            self.d, "run_command", return_value=(0, json.dumps(recovered_payload), "")
        ):
            recovered_snapshot = self.d.collect_claude(
                {"planGuard": False}, 2100.0, self.log
            )

        self.assertEqual(10.0, recovered_snapshot.accounts[0].windows[0].used_percent)
        self.assertEqual(2100.0, recovered_snapshot.accounts[0].observed_at)

    def test_expired_cswap_uses_newer_valid_direct_cache_without_refetch(self):
        """A newer direct observation restores policy input when cswap expires."""
        payload = self.claude_payload(usageAgeSeconds=1000)
        payload["accounts"][0]["usage"]["fiveHour"]["pct"] = 100
        cache_key = "1"
        cached = (
            self.d.Window("fiveHour", 25.0, self.d.WindowKind.FIVE_HOUR),
            self.d.Window("sevenDay", 30.0, self.d.WindowKind.WEEKLY),
        )
        daemon_state = self.d.default_state()
        clock = FakeSchedulerClock(850.0, 850.0, "linux-test-boot")
        self.d.record_direct_probe(
            daemon_state, self.d._provider_key("claude", cache_key),
            850.0, {}, "success", cached,
            identity="org-one|one@example.test", clock=clock,
        )
        clock.wall = clock.mono = 1000.0
        with patch.object(self.d.urllib.request, "urlopen") as probe:
            snap = self.direct_claude_collect(
                payload,
                {"planGuard": False},
                daemon_state,
                1000.0,
                clock,
            )

        probe.assert_not_called()
        active = snap.accounts[0]
        self.assertEqual(850.0, active.observed_at)
        self.assertEqual(cached, active.windows)

    def test_401_403_429_and_absent_direct_window_stay_unknown(self):
        home = Path(self.tempdir.name) / "claude-1"
        home.mkdir()
        (home / ".credentials.json").write_text(json.dumps({
            "claudeAiOauth": {"accessToken": "access"},
        }))
        os.chmod(home / ".credentials.json", 0o600)
        raw = self.claude_payload()["accounts"][0]
        raw["usageStatus"] = "error"
        payload = {"activeAccountNumber": 1, "accounts": [raw]}
        for status in (401, 403, 429):
            try:
                self.d.STATE_PATH.unlink()
            except FileNotFoundError:
                pass
            daemon_state = self.d.default_state()
            error = urllib.error.HTTPError("https://example.test", status, "bad", {}, io.BytesIO())
            with patch.object(self.d.urllib.request, "urlopen", side_effect=error):
                snapshot = self.direct_claude_collect(
                    payload, {"homes": [str(home)]},
                    daemon_state, 1000,
                )
            self.assertEqual((), snapshot.accounts[0].windows)
            self.assertEqual("usageStatus=identity-unverified", snapshot.accounts[0].error)
            expected = "HTTP %s" % status
            self.assertEqual(expected, snapshot.accounts[0].probe_error)
        daemon_state = self.d.default_state()
        with patch.object(self.d.urllib.request, "urlopen", return_value=Response({"limits": [{"kind": "weekly_all", "percent": 3}]})):
            snapshot = self.direct_claude_collect(
                payload, {"homes": [str(home)]},
                daemon_state, 1000,
            )
        self.assertEqual((), snapshot.accounts[0].windows)

    def test_duplicate_claude_identity_is_recorded_without_second_command(self):
        one = self.claude_payload()["accounts"][0]
        two = dict(one, number=2, email="two@example.test")
        state = self.d.default_state()
        _, command = self.claude_collect({"activeAccountNumber": 1, "accounts": [one, two]}, state=state)
        self.assertEqual(1, command.call_count)
        self.assertTrue(any(key.startswith("claude-org:org-one") for key in state["identityCollisions"]))


class CodexSourceTests(SubswitchdTestCase):
    def test_fold58_fix5_real_ten_tick_latched_homes_probe_at_ttl_cadence(self):
        """Five stale latches read once per 900s TTL, never once per tick."""
        now = 20_000.0
        homes = [self._tick_home("fold58-tick-%s" % index) for index in range(5)]
        state = self.d.default_state()
        for index, home in enumerate(homes):
            home_id = str(home)
            state["providers"]["codex"]["exhausted"][home_id] = {
                "observedAt": now - 1_000.0 - index,
                "reason": "usage-limit",
                "generation": 1,
            }
            state["codexGenerations"][home_id] = 1
            state["probeLedger"]["codex"][home_id] = {
                "source": "direct",
                "direct_reason": "success",
                "reason": "success",
                "observed_at": now - 900.0,
                "probe_allowed": False,
                "windows": [self.d.dataclasses.asdict(self.d.Window(
                    "weekly", 100.0, self.d.WindowKind.WEEKLY,
                ))],
            }

        calls_by_tick = []

        def limited_response(*_args, **_kwargs):
            return Response({"rate_limit": {
                "allowed": False,
                "primary_window": {
                    "used_percent": 100.0,
                    "limit_window_seconds": 604800,
                },
            }})

        with patch.object(
            self.d.urllib.request, "urlopen", side_effect=limited_response,
        ) as provider:
            for tick in range(10):
                tick_now = now + tick * 100.0
                self._real_codex_tick(
                    homes, state,
                    FakeSchedulerClock(tick_now, tick_now, "fold58-tick-%s" % tick),
                    provider,
                )
                calls_by_tick.append(provider.call_count - sum(calls_by_tick))

        print("FOLD58_CADENCE provider_calls_per_tick=%s" % calls_by_tick)
        self.assertEqual([5, 0, 0, 0, 0, 0, 0, 0, 0, 5], calls_by_tick)
        self.assertEqual(
            {str(home): 3 for home in homes}, state["codexGenerations"],
        )
        self.assertEqual(
            {str(home): 3 for home in homes},
            {
                home: latch["generation"]
                for home, latch in state["providers"]["codex"]["exhausted"].items()
            },
        )
        self.assertEqual(
            10, state["operationalCounters"]["codex_probe_latched_homes"],
        )

    def test_fold58_fix5_refresh_only_missing_token_stops_before_scheduler(self):
        """A local credential failure is not a scheduler-deferred probe."""
        home = self.codex_home("fold58-refresh-only", "fold58-refresh-only").resolve()
        (home / "auth.json").write_text(
            json.dumps({"tokens": {"refresh_token": "refresh-only"}}),
            encoding="utf-8",
        )
        os.chmod(home / "auth.json", 0o600)
        now = 10_000.0
        state = self.d.default_state()
        home_id = str(home)
        state["providers"]["codex"]["exhausted"][home_id] = {
            "observedAt": now - 1_000.0,
            "reason": "usage-limit",
            "generation": 1,
        }
        state["codexGenerations"][home_id] = 1
        state["probeLedger"]["codex"][home_id] = {
            "source": "direct",
            "direct_reason": "success",
            "reason": "success",
            "observed_at": now - 901.0,
            "probe_allowed": False,
            "windows": [self.d.dataclasses.asdict(self.d.Window(
                "weekly", 100.0, self.d.WindowKind.WEEKLY,
            ))],
        }
        config = {
            "codex": {"homes": [home_id], "planGuard": False},
            "probing": {"directMinIntervalSeconds": 900},
        }

        with patch.object(self.d, "provider_call", wraps=self.d.provider_call) as admission:
            self.d.collect_codex(
                config["codex"], state, now, self.log,
                runtime_config=config, phase_ready=False,
                clock=FakeSchedulerClock(now, now),
            )

        admission.assert_not_called()
        self.assertEqual(
            0, state["operationalCounters"]["codex_latched_home_deferred"],
        )
        self.assertNotIn(
            "Codex latched-home deferred home=%s" % home_id,
            self.log.path.read_text(encoding="utf-8")
            if self.log.path.exists() else "",
        )

    def test_latched_stale_home_is_probed_within_ttl_after_restart(self):
        """Reproduce the 17:55Z latch that never gathered clearing evidence."""
        home = self.codex_home("codex-live-five", "live-five").resolve()
        home_id = str(home)
        started_at = 1_788_544_500.0  # 2026-09-04T17:55:00Z
        stale_at = started_at - 901.0
        state = self.d.default_state()
        state["providers"]["codex"]["exhausted"] = {
            home_id: {
                "observedAt": 1_788_503_040.0,  # 06:24Z live latch
                "reason": "usage-limit",
                "resetAt": 1_788_982_188.0,
                "generation": 1,
            },
        }
        state["probeLedger"]["codex"][home_id] = {
            "source": "direct",
            "direct_reason": "success",
            "reason": "success",
            "observed_at": stale_at,
            "last_usage_probe_at": stale_at,
            "last_direct_probe_at": stale_at,
            "probe_allowed": False,
            "windows": [{
                "name": "weekly", "kind": "weekly",
                "used_percent": 100.0, "resets_at": 1_788_982_188.0,
            }],
            # Persisted by the pre-restart process. The observation TTL, not
            # this old reservation, decides when another read is due.
            "direct_until_wall": started_at + 3_600.0,
            "direct_boot_id": "prior-boot",
            "direct_process_clock_id": "prior-process",
            "direct_mono_at_write": 100.0,
            "direct_original_duration": 900.0,
            "call_outcomes": {"direct": {"reason": "success", "clock": {
                "wall": stale_at, "mono": 100.0,
                "boot_id": "prior-boot", "process_clock_id": "prior-process",
            }}},
        }
        self.config_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.d.STATE_PATH.write_text(json.dumps(state), encoding="utf-8")
        config = {
            "codex": {"homes": [home_id], "planGuard": False},
            "probing": {"directMinIntervalSeconds": 900},
        }
        clock = FakeSchedulerClock(
            started_at, 1_000.0, "restart-boot", "restart-process"
        )

        with patch.object(
            self.d.urllib.request, "urlopen",
            return_value=self._codex_usage_response(weekly=9.0),
        ) as usage:
            for _tick in range(10):
                self.d.collect_codex(
                    config["codex"], state, clock.wall, self.log,
                    runtime_config=config, phase_ready=False,
                    bootstrap_empty_cache=False, clock=clock,
                )
                clock.advance(60.0)

        self.assertEqual(1, usage.call_count)
        self.assertEqual(
            1,
            state["operationalCounters"]["codex_probe_latched_homes"],
        )
        self.assertIn(
            "Codex latched-home probe home=%s outcome=cleared" % home_id,
            self.log.path.read_text(encoding="utf-8"),
        )
        self.assertNotIn(
            "Codex latched-home deferred home=%s" % home_id,
            self.log.path.read_text(encoding="utf-8"),
        )

    def test_latched_stale_home_deferred_by_backoff_is_logged_once(self):
        home = self.codex_home("codex-latched-backoff", "latched-backoff").resolve()
        home_id = str(home)
        now = 10_000.0
        stale_at = now - 901.0
        state = self.d.default_state()
        state["providers"]["codex"]["exhausted"] = {
            home_id: {
                "observedAt": 1_000.0,
                "reason": "usage-limit",
                "resetAt": 50_000.0,
            },
        }
        state["probeLedger"]["codex"][home_id] = {
            "source": "direct",
            "direct_reason": "success",
            "reason": "http-429",
            "observed_at": stale_at,
            "last_usage_probe_at": stale_at,
            "last_direct_probe_at": stale_at,
            "last_call_clock": {
                "wall": stale_at,
                "mono": 99.0,
                "boot_id": "test-boot",
                "process_clock_id": "test-process",
            },
            "backoff_until_wall": now + 60.0,
            "backoff_boot_id": "test-boot",
            "backoff_process_clock_id": "test-process",
            "backoff_mono_at_write": 999.0,
            "backoff_original_duration": 61.0,
        }
        self.config_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.d.STATE_PATH.write_text(json.dumps(state), encoding="utf-8")
        config = {
            "codex": {"homes": [home_id], "planGuard": False},
            "probing": {"directMinIntervalSeconds": 900},
        }
        clock = FakeSchedulerClock(now, 1_000.0, "test-boot", "test-process")

        with patch.object(self.d, "_codex_direct_observation") as direct:
            self.d.collect_codex(
                config["codex"], state, now, self.log,
                runtime_config=config, phase_ready=False, clock=clock,
            )

        direct.assert_not_called()
        self.assertEqual(
            1, state["operationalCounters"]["codex_latched_home_deferred"]
        )
        deferred = [
            line for line in self.log.path.read_text(encoding="utf-8").splitlines()
            if "Codex latched-home deferred home=%s" % home_id in line
        ]
        self.assertEqual(1, len(deferred))
        self.assertTrue(deferred[0].endswith(
            "Codex latched-home deferred home=%s reason=backoff age=901.0s "
            "phase=True backoff=True interval=False episode=same" % home_id,
        ))

    def test_latched_home_due_at_ttl_boundary_is_deferred_once(self):
        home = self.codex_home("codex-latched-boundary", "latched-boundary").resolve()
        home_id = str(home)
        now = 10_000.0
        state = self.d.default_state()
        state["providers"]["codex"]["exhausted"] = {
            home_id: {"observedAt": 1_000.0, "reason": "usage-limit"},
        }
        state["probeLedger"]["codex"][home_id] = {
            "source": "direct", "direct_reason": "success", "reason": "http-429",
            "observed_at": now - 900.0,
            "last_call_clock": {
                "wall": now - 900.0, "mono": 99.0,
                "boot_id": "test-boot", "process_clock_id": "test-process",
            },
            "backoff_until_wall": now + 60.0,
            "backoff_boot_id": "test-boot",
            "backoff_process_clock_id": "test-process",
            "backoff_mono_at_write": 999.0,
            "backoff_original_duration": 61.0,
        }
        config = {
            "codex": {"homes": [home_id], "planGuard": False},
            "probing": {"directMinIntervalSeconds": 900},
        }
        clock = FakeSchedulerClock(now, 1_000.0, "test-boot", "test-process")

        with patch.object(self.d, "_codex_direct_observation") as direct:
            self.d.collect_codex(config["codex"], state, now, self.log,
                                 runtime_config=config, phase_ready=False, clock=clock)

        direct.assert_not_called()
        self.assertEqual(1, state["operationalCounters"]["codex_latched_home_deferred"])
        self.assertEqual(1, self.log.path.read_text(encoding="utf-8").count(
            "Codex latched-home deferred home=%s reason=backoff age=900.0s" % home_id,
        ))

    def test_latched_home_without_cache_is_deferred_with_unknown_age(self):
        home = self.codex_home("codex-latched-no-cache", "latched-no-cache").resolve()
        home_id = str(home)
        now = 10_000.0
        state = self.d.default_state()
        state["providers"]["codex"]["exhausted"] = {
            home_id: {"observedAt": 1_000.0, "reason": "usage-limit"},
        }
        state["probeLedger"]["codex"][home_id] = {
            "reason": "http-429",
            "last_call_clock": {
                "wall": now - 1.0, "mono": 999.0,
                "boot_id": "test-boot", "process_clock_id": "test-process",
            },
            "backoff_until_wall": now + 60.0,
            "backoff_boot_id": "test-boot",
            "backoff_process_clock_id": "test-process",
            "backoff_mono_at_write": 999.0,
            "backoff_original_duration": 61.0,
        }
        config = {
            "codex": {"homes": [home_id], "planGuard": False},
            "probing": {"directMinIntervalSeconds": 900},
        }
        clock = FakeSchedulerClock(now, 1_000.0, "test-boot", "test-process")

        with patch.object(self.d, "_codex_direct_observation") as direct:
            self.d.collect_codex(config["codex"], state, now, self.log,
                                 runtime_config=config, phase_ready=False, clock=clock)

        direct.assert_not_called()
        self.assertEqual(1, state["operationalCounters"]["codex_latched_home_deferred"])
        self.assertEqual(1, self.log.path.read_text(encoding="utf-8").count(
            "Codex latched-home deferred home=%s reason=backoff age=unknown" % home_id,
        ))

    def test_latched_home_final_admission_race_is_deferred_once(self):
        home = self.codex_home("codex-latched-race", "latched-race").resolve()
        home_id = str(home)
        now = 10_000.0
        state = self.d.default_state()
        state["providers"]["codex"]["exhausted"] = {
            home_id: {"observedAt": 1_000.0, "reason": "usage-limit", "generation": 1},
        }
        config = {
            "codex": {"homes": [home_id], "planGuard": False},
            "probing": {"directMinIntervalSeconds": 900},
        }
        clock = FakeSchedulerClock(now, 1_000.0, "test-boot", "test-process")

        with patch.object(
            self.d, "direct_probe_budget",
            return_value=self.d.ProbeBudgetDecision(True, "due"),
        ) as preview, patch.object(
            self.d, "_codex_direct_observation",
            return_value=(tuple(), None, self.d.ProviderCallResult(False, "interval", None)),
        ), patch.object(self.d, "record_direct_probe") as record:
            self.d.collect_codex(
                config["codex"], state, now, self.log,
                runtime_config=config, phase_ready=False, clock=clock,
            )

        preview.assert_called_once()
        record.assert_not_called()
        self.assertEqual(1, state["operationalCounters"]["codex_latched_home_deferred"])
        self.assertEqual(1, self.log.path.read_text(encoding="utf-8").count(
            "Codex latched-home deferred home=%s reason=interval age=unknown" % home_id,
        ))

    def test_latched_home_probe_logs_limited_and_unreadable_outcomes(self):
        started_at = 10_000.0
        responses = {
            "still-limited": Response({"rate_limit": {
                "allowed": False,
                "primary_window": {
                    "used_percent": 100.0,
                    "limit_window_seconds": 604800,
                },
            }}),
            "unreadable": Response({"rate_limit": {"allowed": True}}),
        }

        for expected, response in responses.items():
            with self.subTest(outcome=expected):
                home = self.codex_home(
                    "codex-%s" % expected, "account-%s" % expected
                ).resolve()
                home_id = str(home)
                state = self.d.default_state()
                state["providers"]["codex"]["exhausted"] = {
                    home_id: {
                        "observedAt": 1_000.0,
                        "reason": "usage-limit",
                        "resetAt": 50_000.0,
                    },
                }
                self.config_root.mkdir(
                    mode=0o700, parents=True, exist_ok=True
                )
                self.d.STATE_PATH.write_text(
                    json.dumps(state), encoding="utf-8"
                )
                config = {
                    "codex": {"homes": [home_id], "planGuard": False},
                    "probing": {"directMinIntervalSeconds": 900},
                }
                clock = FakeSchedulerClock(started_at, started_at)

                with patch.object(
                    self.d.urllib.request, "urlopen", return_value=response,
                ):
                    self.d.collect_codex(
                        config["codex"], state, started_at, self.log,
                        runtime_config=config, phase_ready=False, clock=clock,
                    )

                self.assertEqual(
                    1,
                    state["operationalCounters"][
                        "codex_probe_latched_homes"
                    ],
                )
                self.assertIn(
                    "Codex latched-home probe home=%s outcome=%s"
                    % (home_id, expected),
                    self.log.path.read_text(encoding="utf-8"),
                )

    def test_interval_deadline_cannot_outlive_successful_evidence_ttl(self):
        """Reproduce the 14:46Z interval-skip/stale-cache contradiction."""
        fixture = json.loads(
            (FIXTURE_DIR / "fold58-codex-live-state.json").read_text()
        )
        home = self.codex_home("codex-live-five", "live-five")
        home_id = str(home.resolve())
        state = self.d.default_state()
        state["probeLedger"]["codex"][home_id] = fixture["probeLedgerEntry"]
        self.config_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.d.STATE_PATH.write_text(json.dumps(state), encoding="utf-8")
        config = {
            "codex": {"homes": [home_id], "planGuard": False},
            "probing": {"directMinIntervalSeconds": 900},
        }
        clock = FakeSchedulerClock(
            fixture["now"], 1000.0, "live-test-boot", "new-process"
        )

        with patch.object(
            self.d.urllib.request, "urlopen",
            return_value=self._codex_usage_response(weekly=0.0),
        ) as usage:
            snapshot = self.d.collect_codex(
                config["codex"], state, fixture["now"], self.log,
                runtime_config=config, clock=clock,
            )

        usage.assert_called_once()
        account = snapshot.accounts[0]
        self.assertIsNone(account.error)
        self.assertEqual(0.0, account.windows[0].used_percent)
        self.assertEqual(fixture["now"], account.observed_at)

    def test_restart_five_minutes_after_probe_reuses_persisted_cached_usage(self):
        """A bootstrap candidate still loses to its persisted I15 deadline."""
        home = self.codex_home("codex-restart-cache", "restart-cache")
        config = {
            "codex": {"homes": [str(home)], "staleMaxSeconds": 900},
            "probing": {"directMinIntervalSeconds": 900},
        }
        windows = (self.d.Window("weekly", 10.0, self.d.WindowKind.WEEKLY),)
        first_clock = FakeSchedulerClock(1000.0, 1000.0, "first-boot")
        state = self.d.default_state()
        first = self.d.provider_call(
            state, self.d._provider_key("codex", str(home.resolve())), "direct",
            first_clock.wall, config, self.log, lambda: b"ok", clock=first_clock,
        )
        self.assertTrue(first.attempted)
        self.d.record_direct_probe(
            state, self.d._provider_key("codex", str(home.resolve())),
            first_clock.wall, config, "success", windows, True, clock=first_clock,
        )

        restarted = self.d.merge_state(self.d.load_json(self.d.STATE_PATH, {}))
        restart_clock = FakeSchedulerClock(1300.0, 10.0, "restart-boot")
        with patch.object(self.d, "_codex_direct_observation") as direct:
            snapshot = self.d.collect_codex(
                config["codex"], restarted, restart_clock.wall, self.log,
                runtime_config=config, phase_ready=False,
                bootstrap_empty_cache=True, clock=restart_clock,
            )

        direct.assert_not_called()
        account = snapshot.accounts[0]
        self.assertEqual(windows, account.windows)
        self.assertEqual(1000.0, account.observed_at)

    def test_three_restarts_in_three_minutes_probe_each_slot_at_most_once(self):
        """Fresh bootstrap candidates cannot bypass the durable per-slot I15 gate."""
        first = self.codex_home("codex-restart-one", "restart-one")
        second = self.codex_home("codex-restart-two", "restart-two")
        config = {
            "codex": {"homes": [str(first), str(second)], "staleMaxSeconds": 900},
            "probing": {"directMinIntervalSeconds": 900},
        }
        windows = (self.d.Window("weekly", 10.0, self.d.WindowKind.WEEKLY),)
        calls = []

        def direct_observation(
            home, call_state, call_now, runtime_config, call_log,
            force=False, phase_ready=True, with_result=False, clock=None, **kwargs
        ):
            result = self.d.provider_call(
                call_state, self.d._provider_key("codex", home), "direct",
                call_now, runtime_config, call_log, lambda: b"ok",
                force=force, phase_ready=phase_ready,
                identity=kwargs.get("cache_identity"), clock=clock,
            )
            calls.append(home)
            observation = (windows, True, result)
            return observation if with_result else observation[:2]

        state = self.d.default_state()
        with patch.object(self.d, "_codex_direct_observation", side_effect=direct_observation):
            for restart, wall in enumerate((1001.0, 1061.0, 1121.0), 1):
                state = self.d.merge_state(self.d.load_json(self.d.STATE_PATH, state))
                clock = FakeSchedulerClock(wall, 10.0, "restart-%s" % restart)
                self.d.collect_codex(
                    config["codex"], state, wall, self.log,
                    runtime_config=config, phase_ready=False,
                    bootstrap_empty_cache=True, clock=clock,
                )

        self.assertEqual(
            [str(first.resolve()), str(second.resolve())], calls,
        )

    def test_first_tick_bootstraps_each_cache_empty_codex_home_outside_probe_phase(self):
        first = self.codex_home("codex-bootstrap-one", "bootstrap-one")
        second = self.codex_home("codex-bootstrap-two", "bootstrap-two")
        self.config_root.mkdir(mode=0o700, parents=True)
        config = {
            "enforce": False,
            "notify": False,
            "pollSeconds": 60,
            "host": {"role": "mac"},
            "claude": {"enabled": False},
            "codex": {
                "enabled": True,
                "homes": [str(first), str(second)],
                "planGuard": False,
            },
        }
        state = self.d.default_state()
        clock = FakeSchedulerClock(1001.0, 1001.0)
        windows = (self.d.Window("weekly", 10.0, self.d.WindowKind.WEEKLY),)

        with patch.object(self.d, "_DAEMON_PROCESS_TICKED", False), patch.object(
            self.d, "scan_codex_panes", return_value=[]
        ), patch.object(
            self.d, "scan_walled_codex_processes", return_value=None
        ), patch.object(
            self.d, "_codex_direct_observation", return_value=(windows, True)
        ) as direct:
            self.d.tick(
                config, state, False, self.log, clock=clock,
                inventory_source=self.inventory_source,
            )
            clock.advance(60.0)
            self.d.tick(
                config, state, False, self.log, clock=clock,
                inventory_source=self.inventory_source,
            )

        self.assertEqual(2, direct.call_count)
        self.assertEqual(
            {str(first.resolve()), str(second.resolve())},
            {call.args[0] for call in direct.call_args_list},
        )

    def test_ledger_due_first_tick_probes_active_then_remaining_slots(self):
        first = self.codex_home("codex-stale-one", "stale-one")
        active = self.codex_home("codex-stale-active", "stale-active")
        self.config_root.mkdir(mode=0o700, parents=True)
        (self.config_root / "codex-current").write_text(str(active) + "\n")
        config = {
            "enforce": False,
            "notify": False,
            "pollSeconds": 60,
            "host": {"role": "mac"},
            "alerts": {"rawClaudeProcesses": False},
            "dailyProof": {"enabled": False},
            "claude": {"enabled": False},
            "codex": {
                "enabled": True,
                "homes": [str(first), str(active)],
                "planGuard": False,
                "staleMaxSeconds": 900,
            },
            "probing": {"directMinIntervalSeconds": 900},
        }
        state = self.d.default_state()
        stale_windows = (
            self.d.Window("weekly", 10.0, self.d.WindowKind.WEEKLY),
        )
        stale_clock = FakeSchedulerClock(0.0, 0.0, "bootstrap")
        self.d.record_direct_probe(
            state, self.d._provider_key("codex", str(first.resolve())),
            0.0, config, "success", stale_windows, clock=stale_clock,
        )
        clock = FakeSchedulerClock(1_001.0, 1_001.0, "bootstrap")

        def direct_observation(
            home, call_state, call_now, runtime_config, call_log,
            force=False, phase_ready=True, with_result=False, clock=None,
            **kwargs
        ):
            result = self.d.provider_call(
                call_state, self.d._provider_key("codex", home), "direct",
                call_now, runtime_config, call_log, lambda: b"ok",
                force=force, phase_ready=phase_ready,
                identity=kwargs.get("cache_identity"), clock=clock,
            )
            observation = (stale_windows, True, result)
            return observation if with_result else observation[:2]

        with patch.object(self.d, "_DAEMON_PROCESS_TICKED", False), patch.object(
            self.d, "scan_codex_panes", return_value=[]
        ), patch.object(
            self.d, "scan_walled_codex_processes", return_value=None
        ), patch.object(
            self.d, "_codex_direct_observation", side_effect=direct_observation
        ) as direct:
            self.d.tick(
                config, state, False, self.log, clock=clock,
                inventory_source=self.inventory_source,
            )

        self.assertEqual(
            [str(active.resolve()), str(first.resolve())],
            [call.args[0] for call in direct.call_args_list],
        )

        clock.advance(60.0)
        with patch.object(
            self.d, "_codex_direct_observation", return_value=(stale_windows, True)
        ) as direct:
            self.d.collect_codex(
                config["codex"], state, clock.wall, self.log,
                runtime_config=config, phase_ready=True, clock=clock,
            )
        direct.assert_not_called()

    def test_first_tick_bootstrap_is_consumed_when_collection_raises(self):
        """A collection failure cannot replay the one-time bootstrap bypass."""

        config = {
            "enforce": False, "notify": False,
            "alerts": {"rawClaudeProcesses": False},
            "dailyProof": {"enabled": False},
            "claude": {"enabled": False},
            "codex": {"enabled": True, "homes": []},
        }
        state = self.d.default_state()
        snapshot = self.d.ProviderSnapshot("codex", None, ())
        clock = FakeSchedulerClock(1000.0, 10.0)
        with patch.object(self.d, "_DAEMON_PROCESS_TICKED", False), \
             patch.object(self.d, "scan_codex_panes", return_value=[]), \
             patch.object(self.d, "guard_codex_identities", return_value={}), \
             patch.object(
                 self.d, "collect_codex", side_effect=[RuntimeError("boom"), snapshot]
             ) as collect, \
             patch.object(self.d, "scan_walled_codex_processes"):
            with self.assertRaisesRegex(RuntimeError, "boom"):
                self.d.tick(
                    config, state, False, self.log, clock=clock,
                    inventory_source=self.inventory_source,
                )
            self.d.tick(
                config, state, False, self.log, clock=clock,
                inventory_source=self.inventory_source,
            )

        self.assertEqual(
            [True, False],
            [call.kwargs["bootstrap_empty_cache"] for call in collect.call_args_list],
        )

    def test_codex_pane_rejects_unanchored_limit_text_inside_capture(self):
        state = self.d.default_state()
        capture = "previous output\nYou've hit your usage limit\nstatus line\n"
        commands = [
            (0, "%1\tcodex\t77\t10\n", ""),
            (0, capture, ""),
        ]
        with patch.object(self.d, "run_command", side_effect=commands), patch.object(
            self.d, "pane_codex_session", return_value="session-one"
        ), patch.object(self.d, "_pane_codex_home", return_value="/tmp/codex-one"):
            hits = self.d.scan_codex_panes(state, 1000.0, self.log)

        self.assertEqual([], hits)

    def test_successful_codex_direct_usage_is_timestamped_as_an_authenticated_probe(self):
        home = self.codex_home()
        state = self.d.default_state()
        windows = (self.d.Window("weekly", 10.0, self.d.WindowKind.WEEKLY),)
        with patch.object(
            self.d, "_codex_direct_observation", return_value=(windows, True)
        ):
            snapshot = self.d.collect_codex(
                {"homes": [str(home)], "planGuard": False}, state, 1000.0, self.log,
            )

        observed_at = state["probeLedger"]["codex"][str(home.resolve())]["observed_at"]
        self.assertEqual(observed_at, snapshot.accounts[0].probe_succeeded_at)
        self.assertIs(True, snapshot.accounts[0].probe_allowed)

    def test_token_rotation_for_same_codex_identity_keeps_usage_observation(self):
        home = self.codex_home("codex-rotated", "same-account")
        state = self.d.default_state()
        windows = (self.d.Window("weekly", 10.0, self.d.WindowKind.WEEKLY),)
        config = {"homes": [str(home)], "planGuard": False}
        response = {"rate_limit": {"allowed": True, "primary_window": {
            "used_percent": 10.0, "limit_window_seconds": 604800,
        }}}
        with patch.object(
            self.d.urllib.request, "urlopen", return_value=Response(response)
        ) as direct:
            first = self.d.collect_codex(config, state, 1000.0, self.log)
            auth = json.loads((home / "auth.json").read_text())
            auth["tokens"]["access_token"] = "rotated-same-account-token"
            (home / "auth.json").write_text(json.dumps(auth, indent=2))
            os.chmod(home / "auth.json", 0o600)
            self.d._CODEX_AUTH_EPISODE.clear()
            second = self.d.collect_codex(config, state, 1001.0, self.log)

        self.assertEqual(windows, first.accounts[0].windows)
        self.assertEqual(windows, second.accounts[0].windows)
        self.assertEqual(1, direct.call_count, "token bytes are not account identity")
        ledger = state["probeLedger"]["codex"][str(home.resolve())]
        self.assertEqual("direct", ledger["source"])
        self.assertEqual(
            second.accounts[0].probe_succeeded_at, ledger["observed_at"]
        )
        self.assertGreater(ledger["observed_at"], 1000.0)
        self.assertIn("direct_until_wall", ledger)

    def test_direct_observation_preserves_explicit_allowed_evidence(self):
        home = self.codex_home()
        payload = {
            "rate_limit": {
                "allowed": True,
                "primary_window": {
                    "used_percent": 37,
                    "limit_window_seconds": 604800,
                },
            }
        }
        with patch.object(self.d.urllib.request, "urlopen", return_value=Response(payload)):
            _windows, allowed = self.d._codex_direct_observation(str(home))
        self.assertIs(True, allowed)

    def test_codex_wrapped_direct_401_latches_and_fails_over_on_tick_three(self):
        home = self.codex_home("codex-active", "acct-active")
        peer = self.codex_home("codex-peer", "acct-peer")
        runtime_state = self.d.default_state()
        policy_state = self.d.PolicyState()
        direct_401 = urllib.error.HTTPError("u", 401, "Unauthorized", {}, None)
        healthy = (self.d.Window("weekly", 10.0, self.d.WindowKind.WEEKLY),)

        def direct_observation(selected_home, *args, **kwargs):
            del args, kwargs
            if selected_home == str(home.resolve()):
                raise direct_401
            return healthy, True

        switches = []
        with patch.object(
            self.d, "_codex_direct_observation", side_effect=direct_observation
        ):
            for tick in range(3):
                now = 1000.0 + tick * 60
                snapshot = self.d.collect_codex(
                    {"homes": [str(home), str(peer)], "planGuard": False},
                    runtime_state,
                    now,
                    self.log,
                )
                active = next(
                    account for account in snapshot.accounts
                    if account.account_id == str(home.resolve())
                )
                self.assertEqual("auth:http_status=401", active.probe_error)
                result = self.d.evaluate(
                    snapshot, policy_state, self.d.PolicyConfig(), now
                )
                switches.extend(
                    decision for decision in result.decisions
                    if isinstance(decision, self.d.SwitchDecision)
                )
                policy_state = result.next_state

        self.assertIn(
            str(home.resolve()),
            policy_state.auth_dead_accounts["codex"],
        )
        self.assertEqual(
            [str(peer.resolve())],
            [decision.to_account_id for decision in switches],
        )

    def test_codex_401_with_refresh_token_runs_one_refresh_without_incident(self):
        home = self._tick_home("codex-refreshable")
        state = self.d.default_state()
        self.d.STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        self.d.STATE_PATH.write_text(json.dumps(state), encoding="utf-8")
        failed = self.d.ProviderSnapshot("codex", str(home), (
            self.d.AccountSnapshot(
                str(home), (), None, "auth:http_status=401",
                probe_error="auth:http_status=401",
            ),
        ))

        def refresh(*_args, **_kwargs):
            path = home / "auth.json"
            auth = json.loads(path.read_text(encoding="utf-8"))
            auth["tokens"]["access_token"] = "renewed-access-token"
            path.write_text(json.dumps(auth), encoding="utf-8")
            return 0, "", ""

        with patch.object(self.d, "run_command", side_effect=refresh) as runner:
            refreshed = self.d.refresh_codex_401_accounts(
                failed, state, 1000.0, self.log,
            )

        self.assertEqual("codex-refresh-pending", refreshed.accounts[0].error)
        self.assertEqual(1, runner.call_count)
        self.d.scan_dead_codex_auth(
            {"homes": [str(home)]}, state, refreshed, 1000.0, self.log, True,
        )
        self.assertNotIn(
            self.d.incident_id("codex", str(home), "auth-dead"),
            state["incidents"],
        )

    def test_codex_401_with_invalid_refresh_opens_one_incident(self):
        home = self._tick_home("codex-invalid-refresh")
        state = self.d.default_state()
        self.d.STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        self.d.STATE_PATH.write_text(json.dumps(state), encoding="utf-8")
        failed = self.d.ProviderSnapshot("codex", str(home), (
            self.d.AccountSnapshot(
                str(home), (), None, "auth:http_status=401",
                probe_error="auth:http_status=401",
            ),
        ))

        with patch.object(self.d, "run_command", return_value=(1, "", "invalid_grant")) as runner:
            refreshed = self.d.refresh_codex_401_accounts(
                failed, state, 1000.0, self.log,
            )

        self.assertEqual("auth-401", refreshed.accounts[0].error)
        self.assertEqual(1, runner.call_count)
        self.d.scan_dead_codex_auth(
            {"homes": [str(home)]}, state, refreshed, 1000.0, self.log, True,
        )
        self.d.scan_dead_codex_auth(
            {"homes": [str(home)]}, state, refreshed, 1060.0, self.log, True,
        )
        incidents = [
            incident for incident in state["incidents"].values()
            if incident.get("provider") == "codex"
            and incident.get("subject") == str(home)
            and incident.get("kind") == "auth-dead"
        ]
        self.assertEqual(1, len(incidents))

    def test_tick_failure_record_includes_six_frame_traceback_and_type_counter(self):
        state = self.d.default_state()
        try:
            raise IndexError("empty candidates")
        except IndexError as error:
            self.d.record_tick_failure(state, error, 1, self.log)

        self.assertEqual(
            {"IndexError": 1}, state["operationalCounters"]["tick_failures"],
        )
        line = (self.config_root / "test.log").read_text(encoding="utf-8")
        self.assertIn("IndexError: empty candidates", line)
        self.assertIn("traceback=", line)

    def test_direct_collectors_reject_symlinked_credentials(self):
        claude = Path(self.tempdir.name) / "claude"
        claude.mkdir()
        real_claude = Path(self.tempdir.name) / "claude-real.json"
        real_claude.write_text(json.dumps({"accessToken": "secret"}))
        os.chmod(real_claude, 0o600)
        (claude / ".credentials.json").symlink_to(real_claude)
        self.assertIsNone(self.d._claude_home_access_token({"homes": [str(claude)]}, "1", 0))

        codex = self.codex_home()
        real_codex = codex / "auth.real"
        (codex / "auth.json").rename(real_codex)
        (codex / "auth.json").symlink_to(real_codex)
        with patch.object(self.d.urllib.request, "urlopen") as request:
            self.assertEqual((), self.d._codex_direct_windows(str(codex)))
        request.assert_not_called()

    def test_allowed_false_is_universally_blocked(self):
        home = self.codex_home()
        payload = {"rate_limit": {"allowed": False}}
        with patch.object(self.d.urllib.request, "urlopen", return_value=Response(payload)):
            windows = self.d._codex_direct_windows(str(home))
        self.assertEqual([("blocked", 100.0, "weekly")], [(w.name, w.used_percent, w.kind.value) for w in windows])

    def test_shapes_require_weekly_window_and_classify_by_duration(self):
        home = self.codex_home()
        valid = {"rate_limit": {"primary_window": {"used_percent": 9, "limit_window_seconds": 604800, "reset_at": 12}, "secondary_window": {"used_percent": 4, "limit_window_seconds": 3600}}}
        with patch.object(self.d.urllib.request, "urlopen", return_value=Response(valid)):
            windows = self.d._codex_direct_windows(str(home))
        self.assertEqual(["weekly", "fiveHour"], [window.name for window in windows])
        with patch.object(self.d.urllib.request, "urlopen", return_value=Response({"rate_limit": {"secondary_window": {"used_percent": 4}}})):
            self.assertEqual((), self.d._codex_direct_windows(str(home)))

    def test_duplicate_codex_identity_is_excluded(self):
        one = self.codex_home("one", "same")
        two = self.codex_home("two", "same")
        state = self.d.default_state()
        excluded = self.d.guard_codex_identities({"homes": [str(one), str(two)]}, state, 1000, self.log, False)
        self.assertEqual(1, len(excluded))

    def test_collectors_never_invoke_keychain_or_retired_provider(self):
        home = self.codex_home()
        with patch.object(self.d, "run_command", return_value=(0, json.dumps(self.claude_payload()), "")) as command:
            self.d.collect_claude({"directFallback": False}, 1000, self.log)
        arguments = command.call_args.args[0]
        if self.d.sys.platform.startswith("linux"):
            self.assertEqual("roster", arguments[2])
            self.assertEqual("--json", arguments[3])
        else:
            self.assertEqual("-c", arguments[1])
            self.assertIn("fetch=set()", arguments[2])
        with patch.object(self.d, "run_command") as command, \
             patch.object(self.d, "_codex_direct_observation", return_value=((), None)):
            self.d.collect_codex({"homes": [str(home)]}, self.d.default_state(), 1000, self.log)
        command.assert_not_called()


class Fold17ProbeLedgerTests(SubswitchdTestCase):
    def test_codex_success_preserves_request_start_across_response_delay(self):
        state = self.d.default_state()
        config = {"probing": {"directMinIntervalSeconds": 900}}
        clock = FakeSchedulerClock(1000.0)
        key = self.d._provider_key("codex", "/home/codex")
        admitted = self.d.direct_probe_budget(
            state, key, 1000.0, config, self.log, clock=clock,
        )
        self.assertTrue(admitted.allowed)

        clock.advance(2.0)
        self.d.record_direct_probe(
            state,
            key,
            1000.0,
            config,
            "success",
            (self.d.Window("weekly", 0.0, self.d.WindowKind.WEEKLY),),
            probe_allowed=True,
            clock=clock,
        )

        entry = state["probeLedger"]["codex"]["/home/codex"]
        self.assertEqual(1000.0, entry["direct_observation_started_at"])
        self.assertEqual(1002.0, entry["observed_at"])

    def test_codex_direct_admission_captures_latch_generation(self):
        state = self.d.default_state()
        home = "/home/fixture"
        state["providers"]["codex"]["exhausted"] = {
            home: {"observedAt": 900.0, "reason": "usage-limit", "generation": 1},
        }
        key = self.d._provider_key("codex", home)
        clock = FakeSchedulerClock(1000.0)

        self.assertTrue(self.d.direct_probe_budget(
            state, key, 1000.0, {}, self.log, clock=clock,
        ).allowed)
        entry = state["probeLedger"]["codex"][home]
        self.assertEqual(1, entry["direct_admission_generation"])

    def test_codex_same_tick_snapshot_uses_response_clock(self):
        home = self.codex_home("codex-response-clock", "response-clock")
        state = self.d.default_state()
        clock = FakeSchedulerClock(1000.0)
        windows = (self.d.Window("weekly", 10.0, self.d.WindowKind.WEEKLY),)

        def delayed_response(*_args, **_kwargs):
            clock.advance(2.0)
            return windows, True

        with patch.object(
            self.d, "_codex_direct_observation", side_effect=delayed_response
        ):
            snapshot = self.d.collect_codex(
                {"homes": [str(home)], "planGuard": False}, state, 1000.0,
                self.log, clock=clock,
            )

        ledger = state["probeLedger"]["codex"][str(home.resolve())]
        account = snapshot.accounts[0]
        self.assertEqual(1002.0, ledger["observed_at"])
        self.assertEqual(ledger["observed_at"], account.observed_at)
        self.assertEqual(ledger["observed_at"], account.probe_succeeded_at)
        self.assertTrue(account.credential_usable)

    def test_identity_change_invalidates_cache_and_makes_physical_slot_due(self):
        state = self.d.default_state()
        config = {"probing": {"directMinIntervalSeconds": 900}}
        clock = FakeSchedulerClock(1000.0)
        calls = []
        key = self.d._provider_key("codex", "/home/codex")
        windows = (self.d.Window("weekly", 20.0, self.d.WindowKind.WEEKLY),)
        first = self.d.provider_call(
            state, key, "direct", 1000.0, config, self.log,
            lambda: calls.append("token-a") or b"first",
            identity="acct-a|a@example.com", clock=clock,
        )
        self.assertTrue(first.attempted)
        self.d.record_direct_probe(
            state, key, 1000.0, config, "success", windows,
            identity="acct-a|a@example.com", clock=clock,
        )
        clock.advance(1.0)
        changed = self.d.provider_call(
            state, key, "direct", 1001.0, config, self.log,
            lambda: calls.append("token-b") or b"second",
            identity="acct-b|b@example.com", clock=clock,
        )
        self.assertTrue(changed.attempted)
        self.assertEqual(["token-a", "token-b"], calls)
        self.assertNotIn("windows", state["probeLedger"]["codex"]["/home/codex"])

    def test_restart_uses_fresh_persisted_claude_observation_without_usage_call(self):
        now = 10_020.0
        payload = {
            "activeAccountNumber": 1,
            "accounts": [{
                "number": 1, "email": "one@example.test",
                "usageStatus": "ok", "usageAgeSeconds": 16_200,
                "usage": {
                    "fiveHour": {"pct": 10.0},
                    "sevenDay": {"pct": 89.0},
                },
            }],
        }
        state = self.d.default_state()
        state["claudeTelemetry"] = {"at": now - 60.0, "payload": payload}
        observed = (
            self.d.Window(
                "fiveHour", 10.0, self.d.WindowKind.FIVE_HOUR, 4_070_908_800.0
            ),
            self.d.Window(
                "sevenDay", 89.0, self.d.WindowKind.WEEKLY, 4_071_513_600.0
            ),
        )
        probe_clock = FakeSchedulerClock(now - 60.0, 100.0, "before-restart")
        self.d.direct_probe_budget(
            state, self.d._provider_key("claude", "1"), now - 60.0,
            {"probing": {"directMinIntervalSeconds": 900}}, self.log,
            identity="one@example.test", clock=probe_clock,
        )
        self.d.record_direct_probe(
            state, self.d._provider_key("claude", "1"), now - 60.0,
            {"probing": {"directMinIntervalSeconds": 900}}, "success", observed,
            identity="one@example.test", clock=probe_clock,
        )
        restored = self.d.merge_state(self.d.load_json(self.d.STATE_PATH, {}))
        calls = []
        summary = self._real_claude_tick(
            payload, restored, FakeSchedulerClock(now, 10.0, "after-restart"),
            lambda *_a, **_k: calls.append("usage") or self._claude_usage_response(89.0),
        )
        self.assertEqual([], calls)
        self.assertEqual(
            ["active account is below all thresholds"],
            [decision["reason"] for decision in summary["decisions"]],
        )
        account = restored["snapshots"]["claude"]["accounts"][0]
        self.assertEqual(89.0, account["windows"][1]["used_percent"])
        self.assertIsNone(account["probe_error"])
        self.assertTrue(account["valid_observation"])
        self.assertEqual("direct", restored["probeLedger"]["claude"]["1"]["source"])

    def test_recent_claude_ledger_without_observation_reprobes_active_on_tick_one(self):
        now = 10_020.0
        payload = {
            "activeAccountNumber": 2,
            "accounts": [
                {"number": 1, "email": "one@example.test", "usageStatus": "unavailable"},
                {"number": 2, "email": "two@example.test", "usageStatus": "unavailable"},
            ],
        }
        state = self.d.default_state()
        state["probeLedger"]["claude"]["2"] = {
            "reason": "reserved", "last_direct_probe_at": now - 120.0,
            "direct_until_wall": now + 780.0,
            "direct_boot_id": "before-restart",
            "direct_process_clock_id": "another-daemon-process",
            "direct_mono_at_write": 100.0,
            "direct_original_duration": 900.0,
        }
        calls = []
        self._real_claude_tick(
            payload, state, FakeSchedulerClock(now, 10.0, "after-restart"),
            lambda request, **_k: calls.append(request.get_header("Authorization"))
            or self._claude_usage_response(),
        )
        self.assertEqual("Bearer token-2", calls[0])
        self.assertEqual("direct", state["probeLedger"]["claude"]["2"]["source"])

    def test_three_claude_restarts_probe_once_per_slot_and_keep_usage_known(self):
        payload = {
            "activeAccountNumber": 2,
            "accounts": [
                {"number": 1, "email": "one@example.test", "usageStatus": "unavailable"},
                {"number": 2, "email": "two@example.test", "usageStatus": "unavailable"},
            ],
        }
        state = self.d.default_state()
        calls, reasons = [], []
        for restart, now in enumerate((10_020.0, 10_080.0, 10_140.0)):
            summary = self._real_claude_tick(
                payload, state, FakeSchedulerClock(now, 10.0, "restart-%s" % restart),
                lambda request, **_k: calls.append(request.get_header("Authorization"))
                or self._claude_usage_response(),
            )
            reasons.extend(decision["reason"] for decision in summary["decisions"])
            state = self.d.merge_state(self.d.load_json(self.d.STATE_PATH, {}))
        self.assertLessEqual(len(calls), 2, calls)
        self.assertEqual(3, reasons.count("active account is below all thresholds"), reasons)
        self.assertFalse(any("usage unknown" in reason for reason in reasons), reasons)
        self.assertTrue(all(
            entry["source"] == "direct"
            for entry in state["probeLedger"]["claude"].values()
        ))

    def test_transport_failure_flag_survives_the_required_next_tick_retry(self):
        self.d._CLAUDE_UNREACHABLE.clear()
        self.addCleanup(self.d._CLAUDE_UNREACHABLE.clear)
        home = Path(self.tempdir.name) / "claude-1"
        home.mkdir()
        (home / ".credentials.json").write_text(json.dumps({
            "claudeAiOauth": {"accessToken": "token-1"},
        }))
        os.chmod(home / ".credentials.json", 0o600)
        payload = {
            "activeAccountNumber": 1,
            "accounts": [{"number": 1, "email": "one@example.test", "usageStatus": "unavailable"}],
        }
        state = self.d.default_state()
        error = urllib.error.URLError(OSError(8, "name lookup failed"))
        with patch.object(
            self.d, "_claude_token_email", side_effect=self.verified_claude_owner
        ), patch.object(
            self.d.urllib.request, "urlopen", side_effect=error
        ) as transport:
            self.direct_claude_collect(payload, {"homes": [str(home)], "planGuard": False}, state, 1000.0)
            self.direct_claude_collect(payload, {"homes": [str(home)], "planGuard": False}, state, 1060.0)
        self.assertEqual(2, transport.call_count)
        self.assertEqual(1060.0, self.d._CLAUDE_UNREACHABLE["1"]["at"])

    def test_codex_failed_probe_retries_on_exponential_backoff(self):
        home = self.codex_home("codex-failed", "failed")
        state = self.d.default_state()
        with patch.object(
            self.d, "_codex_direct_observation", return_value=(tuple(), None)
        ) as direct:
            for now in (100.0, 200.0, 300.0, 400.0, 500.0, 600.0):
                snapshot = self.d.collect_codex(
                    self.codex_config([home]), state, now, self.log,
                    runtime_config={"probing": {"directMinIntervalSeconds": 900}},
                    phase_ready=True, clock=FakeSchedulerClock(now, now),
                )
                self.assertEqual((), snapshot.accounts[0].windows)
        self.assertEqual(3, direct.call_count)
        self.assertEqual(3, state["probeCounters"]["probes_skipped_budget"])

    def test_restart_uses_fresh_persisted_codex_observation_for_threshold_policy(self):
        now = 1980.0
        home = self._tick_home("codex-active")
        state = self.d.default_state()
        identity = "acct-codex-active|codex-active@example.test"
        clock = FakeSchedulerClock(now - 60.0, 100.0, "before-restart")
        runtime = {"probing": {"directMinIntervalSeconds": 900}}
        self.d.direct_probe_budget(
            state, self.d._provider_key("codex", str(home)), now - 60.0,
            runtime, self.log, identity=identity, clock=clock,
        )
        self.d.record_direct_probe(
            state, self.d._provider_key("codex", str(home)), now - 60.0,
            runtime, "success",
            (self.d.Window("weekly", 89.0, self.d.WindowKind.WEEKLY),), True,
            identity=identity, clock=clock,
        )
        restored = self.d.merge_state(self.d.load_json(self.d.STATE_PATH, {}))
        calls = []
        summary = self._real_codex_tick(
            [home], restored, FakeSchedulerClock(now, 10.0, "after-restart"),
            lambda *_a, **_k: calls.append("usage") or self._codex_usage_response(),
        )
        self.assertEqual([], calls)
        self.assertEqual(
            ["active account is below all thresholds"],
            [decision["reason"] for decision in summary["decisions"]],
        )
        account = restored["snapshots"]["codex"]["accounts"][0]
        self.assertEqual(89.0, account["windows"][0]["used_percent"])
        self.assertIsNone(account["probe_error"])
        self.assertEqual("direct", restored["probeLedger"]["codex"][str(home)]["source"])

    def test_recent_codex_ledger_without_matching_observation_reprobes_on_tick_one(self):
        now = 1980.0
        homes = [self._tick_home("codex-%s" % index) for index in (1, 2)]
        cached_window = self.d.dataclasses.asdict(
            self.d.Window("weekly", 10.0, self.d.WindowKind.WEEKLY)
        )
        for cache_kind in ("stale", "empty"):
            with self.subTest(cache_kind=cache_kind):
                state = self.d.default_state()
                for home in homes:
                    entry = {
                        "reason": "reserved",
                        "last_direct_probe_at": now - 300.0,
                        "direct_until_wall": now + 600.0,
                        "direct_boot_id": "before-restart",
                        "direct_process_clock_id": "another-daemon-process",
                        "direct_mono_at_write": 100.0,
                        "direct_original_duration": 900.0,
                    }
                    if cache_kind == "stale":
                        entry.update({
                            "observed_at": now - 901.0,
                            "windows": [cached_window],
                        })
                    state["probeLedger"]["codex"][str(home)] = entry
                calls = []
                self._real_codex_tick(
                    homes, state,
                    FakeSchedulerClock(now, 10.0, "after-restart"),
                    lambda request, **_k: calls.append(request.full_url)
                    or self._codex_usage_response(),
                )
                self.assertEqual(2, len(calls), calls)
                self.assertTrue(all(
                    state["probeLedger"]["codex"][str(home)]["source"] == "direct"
                    for home in homes
                ))

    def test_three_codex_restarts_probe_once_per_slot_and_keep_usage_known(self):
        homes = [self._tick_home("codex-%s" % index) for index in (1, 2)]
        state = self.d.default_state()
        calls, reasons = [], []
        for restart, now in enumerate((1980.0, 2040.0, 2100.0)):
            summary = self._real_codex_tick(
                homes, state, FakeSchedulerClock(now, 10.0, "restart-%s" % restart),
                lambda request, **_k: calls.append(
                    dict(request.header_items())["Chatgpt-account-id"]
                ) or self._codex_usage_response(),
            )
            reasons.extend(decision["reason"] for decision in summary["decisions"])
            state = self.d.merge_state(self.d.load_json(self.d.STATE_PATH, {}))
        for account_id in ("acct-codex-1", "acct-codex-2"):
            self.assertLessEqual(calls.count(account_id), 1, calls)
        self.assertEqual(3, reasons.count("active account is below all thresholds"), reasons)
        self.assertFalse(any("usage unknown" in reason for reason in reasons), reasons)
        self.assertTrue(all(
            entry["source"] == "direct"
            for entry in state["probeLedger"]["codex"].values()
        ))


class LinuxRuntimeTests(SubswitchdTestCase):
    def test_whole_tick_uses_only_injected_process_inventory(self):
        """A walled, landed Claude shadow evaluation stays within the fixture."""

        first, second = (Path(self.tempdir.name) / name for name in ("one", "two"))
        first.mkdir(); second.mkdir()
        session_id = "123e4567-e89b-12d3-a456-426614174000"
        transcript = first / "projects" / "work" / (session_id + ".jsonl")
        transcript.parent.mkdir(parents=True); transcript.write_text("{}\n")
        now = 1000.0
        config = {
            "enforce": True, "notify": False,
            "alerts": {"rawClaudeProcesses": True},
            "dailyProof": {"enabled": False},
            "claude": {
                "enabled": True, "directFallback": False,
                "identityGuard": False, "homes": [str(first), str(second)],
            },
            "codex": {"enabled": False, "homes": [], "planGuard": False},
        }
        claude = self.d.ProviderSnapshot("claude", "1", (
            self.d.AccountSnapshot(
                "1", (self.d.Window("fiveHour", 100, self.d.WindowKind.FIVE_HOUR),),
                now, None, probe_succeeded_at=now, probe_allowed=True,
            ),
            self.d.AccountSnapshot(
                "2", (self.d.Window("fiveHour", 10, self.d.WindowKind.FIVE_HOUR),),
                now, None, probe_succeeded_at=now, probe_allowed=True,
            ),
        ))
        inventory = {
            "77": {
                "parent": "1", "argv": ["claude", "--resume", session_id],
                "environment": ["CLAUDE_CONFIG_DIR=%s" % first],
                "cwd": "/work", "open_paths": [str(transcript)],
            },
        }

        def command(arguments, **_kwargs):
            if arguments[:2] == ["tmux", "capture-pane"]:
                return 0, (
                    "You've hit your usage limit · resets 4:30pm (Europe/Berlin)\n"
                    "/usage-credits to finish what you're working on.\n❯\n"
                ), ""
            if arguments[:2] == ["tmux", "list-panes"]:
                return 0, "%c\t77\tclaude\t100\tforge\tmain\t/work\t@1\tforge-shell forge\n", ""
            if arguments[:2] == ["tmux", "new-window"]:
                return 0, "@new\t%new\n", ""
            if arguments[:2] == ["tmux", "kill-window"]:
                return 0, "", ""
            if arguments and "forge-registry-update" in str(arguments[0]):
                return 0, "", ""
            self.fail("unexpected process command: %r" % (arguments,))

        # tests.network_guard_bootstrap arms the /proc and ps guard for this
        # process. The real pane scan, UUID revalidation, duplicate protection,
        # walled-process scan, and hygiene all consume this fixture. The static
        # fixture keeps the old UUID live after kill-window, so the destructive
        # path safely refuses the respawn rather than inventing host state.
        with patch.object(self.d, "run_command", side_effect=command), \
             patch.object(self.d, "collect_claude", return_value=claude), \
             patch.object(self.d, "execute_switch", return_value=True), \
             patch.object(self.d, "resume_claude_panes") as legacy_live_resume:
            state = self.d.default_state()
            self.d.tick(
                config, state, False, self.log,
                clock=FakeSchedulerClock(now, mono=1.0),
                inventory_source=lambda: inventory,
            )
        legacy_live_resume.assert_not_called()
        self.assertIn(
            "one-decision enforce pane=%c decision=stay reason=no-target",
            self.log.path.read_text(encoding="utf-8"),
        )

    def test_first_jsonl_event_timestamp_replaces_file_birthtime(self):
        rollout = Path(self.tempdir.name) / "rollout.jsonl"
        rollout.write_text('{"timestamp":"2026-08-27T12:00:00Z"}\n{"timestamp":"2026-08-27T12:01:00Z"}\n')
        self.assertEqual(1787832000.0, self.d.first_jsonl_event_timestamp(rollout))
        rollout.write_text('not json\n')
        self.assertIsNone(self.d.first_jsonl_event_timestamp(rollout))

    def test_pane_home_reads_proc_comm_and_environ(self):
        real_text, real_bytes = Path.read_text, Path.read_bytes
        def fake_text(path, *args, **kwargs):
            if str(path) == "/proc/77/comm":
                return "codex\n"
            return real_text(path, *args, **kwargs)
        def fake_bytes(path, *args, **kwargs):
            if str(path) == "/proc/77/environ":
                return b"LANG=C\x00CODEX_HOME=/tmp/codex-home\x00"
            return real_bytes(path, *args, **kwargs)
        with patch.object(self.d, "_pane_process_tree", return_value=["77"]), \
             patch.object(Path, "read_text", fake_text), patch.object(Path, "read_bytes", fake_bytes):
            self.assertEqual(
                str(Path("/tmp/codex-home").resolve()),
                self.d._pane_codex_home("1"),
            )


class CodexExhaustionLatchTests(SubswitchdTestCase):
    def account(
        self, home, used, now, allowed=None, succeeded=None, reset=None,
        started=None, generation=0,
    ):
        return self.d.AccountSnapshot(
            home,
            (self.d.Window("weekly", used, self.d.WindowKind.WEEKLY, reset),),
            now,
            probe_succeeded_at=succeeded,
            probe_started_at=succeeded if started is None else started,
            probe_generation=generation,
            probe_allowed=allowed,
        )

    def test_latch_round_trips_through_runtime_state(self):
        state = self.d.default_state()
        latch = {
            "/h/a": {
                "observedAt": 100.0,
                "resetAt": 200.0,
                "reason": "usage-limit",
            }
        }
        state["providers"]["codex"]["exhausted"] = latch
        merged = self.d.merge_state(json.loads(json.dumps(state)))
        self.assertEqual(
            latch,
            self.d.policy_state(merged["providers"]["codex"]).exhausted,
        )

    def test_legacy_nested_state_merges_defaults_before_first_tick(self):
        """Pre-Inc-2 and pre-Inc-4 files both survive their first new tick."""
        legacy_files = {
            "pre-inc-2": {
                "probeCounters": {"probes_direct": 7},
                "claudePanes": {"%9": {"messageFingerprint": "wall"}},
                "providers": {"claude": {"unknown_active_ticks": {"claude": 2}}},
            },
            "pre-inc-4": {
                "incidents": {"claude:slot:account-unusable": {"status": "open"}},
                "dailyProof": {"delivered": {"claude": ["2026-09-01"]}},
                "wallCounters": {"claude": {"detected": 1}},
            },
        }
        config = {
            "enforce": False, "notify": False,
            "dailyProof": {"enabled": False},
            "claude": {"enabled": False},
            "codex": {"enabled": False},
        }
        for label, legacy in legacy_files.items():
            with self.subTest(label=label), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                state_path = root / "state.json"
                state_path.write_text(json.dumps(legacy), encoding="utf-8")
                merged = self.d.merge_state(json.loads(state_path.read_text()))
                with patch.multiple(
                    self.d,
                    **self.d.subswitch_paths(root),
                ):
                    self.d.tick(
                        config, merged, False, self.log,
                        clock=FakeSchedulerClock(1_785_000_000.0, mono=1.0),
                        inventory_source=self.inventory_source,
                    )

                restored = self.d.merge_state(json.loads(state_path.read_text()))
                self.assertEqual(
                    set(self.d.default_state()["probeCounters"]),
                    set(restored["probeCounters"]),
                )
                for provider in ("claude", "codex"):
                    self.assertEqual(
                        {"detected", "resolved"},
                        set(restored["wallCounters"][provider]),
                    )
                self.assertIn("incidents", restored)
                self.assertEqual(
                    {"sent", "delivered", "highWater"},
                    set(restored["dailyProof"]),
                )
                self.assertIn("claudePanes", restored)

        pre_inc_2 = self.d.merge_state(legacy_files["pre-inc-2"])
        self.assertEqual(7, pre_inc_2["probeCounters"]["probes_direct"])
        self.assertEqual(0, pre_inc_2["probeCounters"]["probes_switch"])
        self.assertEqual("wall", pre_inc_2["claudePanes"]["%9"]["messageFingerprint"])
        pre_inc_4 = self.d.merge_state(legacy_files["pre-inc-4"])
        self.assertEqual(1, pre_inc_4["wallCounters"]["claude"]["detected"])
        self.assertEqual(0, pre_inc_4["wallCounters"]["claude"]["resolved"])
        self.assertEqual({"claude": ["2026-09-01"]}, pre_inc_4["dailyProof"]["delivered"])
        self.assertEqual({}, pre_inc_4["dailyProof"]["highWater"])

    def test_allowed_false_and_universal_100_latch(self):
        now = 1000.0
        for allowed in (False, None):
            with self.subTest(allowed=allowed):
                active = self.account(
                    "/h/a", 100.0, now, allowed=allowed, succeeded=now, reset=1200.0
                )
                target = self.account(
                    "/h/b", 10.0, now, allowed=True, succeeded=now
                )
                result = self.d.evaluate(
                    self.d.ProviderSnapshot("codex", "/h/a", (active, target)),
                    self.d.PolicyState(),
                    self.d.PolicyConfig(),
                    now,
                )
                self.assertEqual(
                    {
                    "observedAt": now,
                    "resetAt": 1200.0,
                    "reason": "usage-limit",
                    "generation": 1,
                    },
                    result.next_state.exhausted["/h/a"],
                )

    def test_banner_latches_and_uses_single_fresh_selector(self):
        now = 1000.0
        active = self.account("/h/a", 10.0, now, allowed=True, succeeded=now)
        stale = self.account(
            "/h/b", 100.0, now - 1201.0, allowed=True,
            succeeded=now - 1201.0, reset=now - 60.0,
        )
        fresh = self.account("/h/c", 20.0, now, allowed=True, succeeded=now)
        snapshot = self.d.ProviderSnapshot(
            "codex", "/h/a", (active, stale, fresh), hard_limit_observed=True
        )
        result = self.d.evaluate(
            snapshot, self.d.PolicyState(), self.d.PolicyConfig(), now
        )
        switches = [
            decision for decision in result.decisions
            if isinstance(decision, self.d.SwitchDecision)
        ]
        self.assertEqual(["/h/c"], [decision.to_account_id for decision in switches])
        self.assertIn("/h/a", result.next_state.exhausted)
        self.assertEqual(
            "/h/c",
            self.d.healthy_codex_target(
                snapshot, result, self.d.PolicyConfig(), now, preferred="/h/b"
            ),
        )

    def test_confirmed_banner_latches_absent_active_home(self):
        result = self.d.evaluate(
            self.d.ProviderSnapshot(
                "codex", "/h/absent", tuple(), hard_limit_observed=True
            ),
            self.d.PolicyState(),
            self.d.PolicyConfig(),
            1000.0,
        )

        self.assertEqual(
            "usage-limit",
            result.next_state.exhausted["/h/absent"]["reason"],
        )

    def test_probe_failures_never_latch_or_rotate(self):
        now = 1000.0
        target = self.account("/h/b", 10.0, now, allowed=True, succeeded=now)
        for error in (
            "HTTP 429",
            "transport: timeout",
            "transport: DNS",
            "invalid JSON",
            "malformed response",
        ):
            with self.subTest(error=error):
                unknown = self.d.AccountSnapshot(
                    "/h/a", tuple(), None, error, probe_error=error
                )
                result = self.d.evaluate(
                    self.d.ProviderSnapshot("codex", "/h/a", (unknown, target)),
                    self.d.PolicyState(),
                    self.d.PolicyConfig(),
                    now,
                )
                self.assertEqual({}, result.next_state.exhausted)
                self.assertFalse(
                    any(
                        isinstance(decision, self.d.SwitchDecision)
                        for decision in result.decisions
                    )
                )

    def test_proven_codex_wall_uses_fresh_serviceable_pressure_fallback(self):
        """Supersedes the 95%-equals-exhausted assumption for a proven wall.

        The proactive threshold remains strict for ordinary routing. A fresh,
        provider-allowed 99% peer is nevertheless safer than a confirmed 100%
        source and may be used only by the real-limit fallback.
        """
        now = 1000.0
        active = self.account(
            "/h/a", 100.0, now, allowed=True, succeeded=now, reset=now + 600.0
        )
        unhealthy = self.account(
            "/h/b", 99.0, now, allowed=True, succeeded=now, reset=now + 600.0
        )

        result = self.d.evaluate(
            self.d.ProviderSnapshot("codex", "/h/a", (active, unhealthy)),
            self.d.PolicyState(),
            self.d.PolicyConfig(),
            now,
        )

        switches = [
            decision for decision in result.decisions
            if isinstance(decision, self.d.SwitchDecision)
        ]
        self.assertEqual(["/h/b"], [decision.to_account_id for decision in switches])

    def test_codex_status_separates_pressure_from_wall_fallback(self):
        now = 1000.0
        hi = self.account("/h/hi", 100.0, now, allowed=True, succeeded=now,
                          reset=now + 600.0)
        gus = self.account("/h/gus", 95.0, now, allowed=True, succeeded=now,
                           reset=now + 3600.0)
        config = {"homes": ["/h/hi", "/h/gus"],
                  "thresholds": {"weekly": 95.0}}
        reasons = self.d._codex_home_admissibility_reasons(
            config, self.d.default_state(),
            self.d.ProviderSnapshot("codex", "/h/hi", (hi, gus)), now,
        )
        self.assertEqual({"/h/hi": "100%", "/h/gus": "admissible-fallback"}, reasons)

        reasons = self.d._codex_home_admissibility_reasons(
            config, self.d.default_state(),
            self.d.ProviderSnapshot("codex", "/h/gus", (gus,)), now,
        )
        self.assertEqual({"/h/hi": "missing-observation", "/h/gus": "pressure"}, reasons)

    def test_selector_requires_explicit_allowed_true(self):
        now = 1000.0
        active = self.account("/h/a", 100.0, now, allowed=False, succeeded=now)
        unconfirmed = self.account(
            "/h/b", 10.0, now, allowed=None, succeeded=now
        )

        result = self.d.evaluate(
            self.d.ProviderSnapshot(
                "codex", "/h/a", (active, unconfirmed), hard_limit_observed=True
            ),
            self.d.PolicyState(),
            self.d.PolicyConfig(),
            now,
        )

        self.assertFalse(
            any(
                isinstance(decision, self.d.SwitchDecision)
                for decision in result.decisions
            )
        )

    def test_latch_clears_on_strictly_newer_fresh_headroom_before_reset(self):
        latch = {
            "/h/a": {
                "observedAt": 1000.0,
                "resetAt": 2000.0,
                "reason": "usage-limit",
                "generation": 1,
            }
        }
        target = self.account("/h/b", 10.0, 1200.0, True, 1200.0)
        for probe_at, cleared in (
            (1000.0, False),
            (1001.0, True),
            (1099.0, True),
            (1100.0, True),
            (1101.0, True),
        ):
            with self.subTest(probe_at=probe_at):
                active = self.account(
                    "/h/a", 0.0, probe_at, True, probe_at, reset=3000.0,
                    generation=0 if probe_at <= 1000.0 else 1,
                )
                result = self.d.evaluate(
                    self.d.ProviderSnapshot("codex", "/h/a", (active, target)),
                    self.d.PolicyState(exhausted=latch),
                    self.d.PolicyConfig(),
                    1200.0,
                )
                self.assertEqual(cleared, "/h/a" not in result.next_state.exhausted)

    def test_latch_orders_recovery_by_request_start_not_response_completion(self):
        latch = {
            "/h/a": {
                "observedAt": 1001.0,
                "resetAt": 5000.0,
                "reason": "usage-limit",
                "generation": 1,
            }
        }
        before_latch = self.account(
            "/h/a", 0.0, 1002.0, True, 1002.0, reset=5000.0,
            started=1000.0, generation=0,
        )
        after_latch = self.account(
            "/h/a", 0.0, 1002.0, True, 1002.0, reset=5000.0,
            started=1001.5, generation=1,
        )

        retained = self.d.evaluate(
            self.d.ProviderSnapshot("codex", "/h/b", (before_latch,)),
            self.d.PolicyState(exhausted=latch),
            self.d.PolicyConfig(),
            1002.0,
        )
        malformed_expiry_retained = self.d.evaluate(
            self.d.ProviderSnapshot("codex", "/h/b", (before_latch,)),
            self.d.PolicyState(exhausted={
                "/h/a": {**latch["/h/a"], "resetAt": 999.0},
            }),
            self.d.PolicyConfig(),
            1002.0,
        )
        cleared = self.d.evaluate(
            self.d.ProviderSnapshot("codex", "/h/b", (after_latch,)),
            self.d.PolicyState(exhausted=latch),
            self.d.PolicyConfig(),
            1002.0,
        )

        self.assertIn("/h/a", retained.next_state.exhausted)
        self.assertIn("/h/a", malformed_expiry_retained.next_state.exhausted)
        self.assertNotIn("/h/a", cleared.next_state.exhausted)

    def test_wall_rollback_cannot_clear_later_latch(self):
        latch = {
            "/h/a": {
                "observedAt": 900.0,
                "resetAt": 5000.0,
                "reason": "usage-limit",
                "generation": 1,
            }
        }
        pre_latch_response = self.account(
            "/h/a", 0.0, 902.0, True, 902.0, reset=5000.0,
            started=1000.0, generation=0,
        )

        result = self.d.evaluate(
            self.d.ProviderSnapshot("codex", "/h/b", (pre_latch_response,)),
            self.d.PolicyState(exhausted=latch),
            self.d.PolicyConfig(),
            902.0,
        )

        self.assertIn("/h/a", result.next_state.exhausted)

    def test_cleared_latch_reuses_high_water_and_rejects_old_completion(self):
        home = "/h/generation-reuse"
        state = self.d.default_state()
        state["providers"]["codex"]["exhausted"] = {
            home: {"observedAt": 100.0, "reason": "usage-limit", "generation": 5},
        }
        self.d.apply_result_state(state, "codex", self.d.PolicyState())

        limited = self.account(home, 100.0, 200.0, False, 200.0, reset=5000.0)
        relatched = self.d.evaluate(
            self.d.ProviderSnapshot("codex", home, (limited,)),
            self.d.policy_state(state["providers"]["codex"]),
            self.d.PolicyConfig(), 200.0,
        )
        self.d.apply_result_state(state, "codex", relatched.next_state)

        self.assertEqual(6, state["codexGenerations"][home])
        self.assertEqual(6, state["providers"]["codex"]["exhausted"][home]["generation"])
        self.assertTrue(self.d.direct_probe_budget(
            state, self.d._provider_key("codex", home), 201.0, {}, self.log,
            clock=FakeSchedulerClock(201.0),
        ).allowed)
        self.assertEqual(
            6, state["probeLedger"]["codex"][home]["direct_admission_generation"],
        )
        old_completion = self.account(
            home, 0.0, 201.0, True, 201.0, reset=5000.0, generation=5,
        )
        retained = self.d.evaluate(
            self.d.ProviderSnapshot("codex", home, (old_completion,)),
            self.d.policy_state(state["providers"]["codex"]),
            self.d.PolicyConfig(), 201.0,
        )
        self.assertIn(home, retained.next_state.exhausted)

    def test_clock_rollback_relatch_advances_generation_and_rejects_old_completion(self):
        home = "/h/generation-rollback"
        state = self.d.default_state()
        state["providers"]["codex"]["exhausted"] = {
            home: {"observedAt": 1000.0, "reason": "usage-limit", "generation": 3},
        }
        limited_after_rollback = self.account(
            home, 100.0, 900.0, False, 900.0, reset=5000.0,
            generation=3,
        )
        relatched = self.d.evaluate(
            self.d.ProviderSnapshot("codex", home, (limited_after_rollback,)),
            self.d.policy_state(state["providers"]["codex"]),
            self.d.PolicyConfig(), 900.0,
        )
        self.d.apply_result_state(state, "codex", relatched.next_state)

        self.assertEqual(4, state["codexGenerations"][home])
        self.assertEqual(4, state["providers"]["codex"]["exhausted"][home]["generation"])
        old_completion = self.account(
            home, 0.0, 901.0, True, 901.0, reset=5000.0, generation=3,
        )
        retained = self.d.evaluate(
            self.d.ProviderSnapshot("codex", home, (old_completion,)),
            self.d.policy_state(state["providers"]["codex"]),
            self.d.PolicyConfig(), 901.0,
        )
        self.assertIn(home, retained.next_state.exhausted)

    def test_codex_generation_high_water_survives_restart_and_concurrent_merge(self):
        home = "/h/generation-merge"
        state = self.d.default_state()
        state["codexGenerations"][home] = 7
        restarted = self.d.merge_state(json.loads(json.dumps(state)))
        self.assertEqual(7, restarted["codexGenerations"][home])

        concurrent = self.d.default_state()
        concurrent["codexGenerations"][home] = 8
        self.d.merge_control_owned_state(restarted, concurrent)
        self.assertEqual(8, restarted["codexGenerations"][home])

    def test_usage_limit_latch_expiry_unblocks_policy_but_keeps_tombstone(self):
        latch = {
            "/h/a": {
                "observedAt": 900.0,
                "resetAt": 1000.0,
                "reason": "usage-limit",
            }
        }
        unknown = self.d.AccountSnapshot(
            "/h/a", tuple(), None, "usage unavailable"
        )

        result = self.d.evaluate(
            self.d.ProviderSnapshot("codex", "/h/a", (unknown,)),
            self.d.PolicyState(exhausted=latch),
            self.d.PolicyConfig(),
            1000.0,
        )

        self.assertEqual(latch, result.next_state.exhausted)
        self.assertFalse(self.d.codex_exhaustion_latch_active(
            result.next_state.exhausted["/h/a"],
            unknown,
            self.d.PolicyConfig(),
            1000.0,
        ))

    def test_live_legacy_latch_shape_rejects_pre_migration_headroom(self):
        fixture = json.loads(
            (FIXTURE_DIR / "fold58-codex-live-state.json").read_text()
        )
        home = fixture["home"]
        now = fixture["now"]
        account = self.account(
            home, 0.0, now, True, now, reset=5000.0, generation=0,
        )
        snapshot = self.d.ProviderSnapshot("codex", home, (account,))
        result = self.d.evaluate(
            snapshot,
            self.d.PolicyState(exhausted={home: fixture["exhaustedLatch"]}),
            self.d.PolicyConfig(),
            now,
        )

        self.assertEqual(
            {"source": "id_token", "fresh": False},
            fixture["expiredPlanFields"],
        )
        self.assertIn(home, result.next_state.exhausted)
        self.assertFalse(self.d.codex_home_is_fresh_healthy(
            snapshot, result.accounts[0], result.next_state,
            self.d.PolicyConfig(), now,
        ))
        self.assertFalse(self.d.codex_home_is_fresh_healthy(
            snapshot, result.accounts[0],
            self.d.PolicyState(exhausted={home: fixture["exhaustedLatch"]}),
            self.d.PolicyConfig(), now,
        ))

    def test_legacy_generationless_latch_rejects_pre_latch_evidence_then_migrates(self):
        fixture = json.loads(
            (FIXTURE_DIR / "fold58-codex-live-state.json").read_text()
        )
        home = fixture["home"]
        now = fixture["now"]
        legacy_latch = fixture["exhaustedLatch"]
        pre_latch = self.account(
            home, 0.0, now, True, now, reset=5000.0, generation=0,
        )
        initial = self.d.evaluate(
            self.d.ProviderSnapshot("codex", home, (pre_latch,)),
            self.d.PolicyState(exhausted={home: legacy_latch}),
            self.d.PolicyConfig(), now,
        )

        self.assertIn(home, initial.next_state.exhausted)
        state = self.d.default_state()
        state["probeLedger"]["codex"][home] = dict(fixture["probeLedgerEntry"])
        self.d.apply_result_state(state, "codex", initial.next_state)
        self.d.atomic_write(
            self.config_root / "state.json", json.dumps(state, sort_keys=True),
        )
        persisted = json.loads((self.config_root / "state.json").read_text())
        self.assertEqual(1, persisted["providers"]["codex"]["exhausted"][home]["generation"])
        self.assertEqual(
            1, persisted["probeLedger"]["codex"][home]["direct_admission_generation"],
        )
        self.assertNotIn("observed_at", persisted["probeLedger"]["codex"][home])

        admitted = self.d.direct_probe_budget(
            persisted, self.d._provider_key("codex", home), now + 1.0,
            {}, self.log, clock=FakeSchedulerClock(now + 1.0),
        )
        self.assertTrue(admitted.allowed)
        generation = persisted["probeLedger"]["codex"][home]["direct_admission_generation"]
        self.assertEqual(1, generation)
        recovered = self.d.evaluate(
            self.d.ProviderSnapshot(
                "codex", home,
                (self.account(home, 0.0, now + 2.0, True, now + 2.0,
                              reset=5000.0, generation=generation),),
            ),
            self.d.policy_state(persisted["providers"]["codex"]),
            self.d.PolicyConfig(), now + 2.0,
        )
        self.assertNotIn(home, recovered.next_state.exhausted)

    def test_live_legacy_exhausted_cache_migration_replays_without_generation(self):
        """A five-home legacy cache cannot manufacture a latch generation."""
        fixture = json.loads(
            (FIXTURE_DIR / "fold58-codex-live-five-legacy-exhausted.json").read_text()
        )
        homes = [
            self._tick_home("fold58-live-legacy-%d" % index)
            for index in range(len(fixture["homes"]))
        ]
        home_ids = [str(home) for home in homes]
        now = fixture["now"]
        clock = FakeSchedulerClock(now, 10_000.0, "legacy-boot", "legacy-process")
        state = self.d.default_state()
        state["providers"]["codex"]["exhausted"] = {
            home: dict(fixture["exhaustedLatch"])
            for home in home_ids
        }
        state["probeLedger"]["codex"] = {
            home: dict(fixture["probeLedgerEntry"])
            for home in home_ids
        }
        runtime_config = {"probing": {"directMinIntervalSeconds": 900}}
        policy = self.d.PolicyConfig(
            stale_max_seconds=900.0, require_five_hour=False,
        )

        with tempfile.TemporaryDirectory(
            prefix="legacy-exhausted-cycle-"
        ) as directory:
            root = Path(directory)
            config_path = root / "config.json"
            state_path = root / "state.json"
            log_path = root / "subswitchd.log"
            config_path.write_text("{}\n", encoding="utf-8")
            provider_calls = []

            def provider_response(request, *_args, **_kwargs):
                provider_calls.append(request.full_url)
                return Response({"rate_limit": {
                    "allowed": False,
                    "primary_window": {
                        "used_percent": 100.0,
                        "limit_window_seconds": 604800,
                        "reset_at": clock.wall + 3_600.0,
                    },
                }})

            with patch.dict(os.environ, {
                "SUBSWITCH_CONFIG_HOME": str(root),
                "SUBSWITCH_NETWORK_GUARD": "1",
            }), patch.multiple(
                self.d,
                **self.d.subswitch_paths(root),
            ), patch.object(
                self.d.urllib.request, "urlopen", side_effect=provider_response,
            ):
                log = self.d.Log(log_path)
                self.d.atomic_write(state_path, json.dumps(state, sort_keys=True))
                generations = []
                for tick in range(3):
                    snapshot = self.d.collect_codex(
                        {"homes": home_ids, "planGuard": False}, state, clock.wall,
                        log, runtime_config=runtime_config, phase_ready=False,
                        clock=clock,
                    )
                    result = self.d.evaluate(
                        snapshot,
                        self.d.policy_state(state["providers"]["codex"]),
                        policy, clock.wall,
                    )
                    self.d.apply_result_state(state, "codex", result.next_state)
                    self.d.atomic_write(state_path, json.dumps(state, sort_keys=True))
                    generations.append(self.d._codex_generation_high_water(
                        state, home_ids[0],
                    ))
                    self.assertEqual(set(home_ids), set(
                        state["providers"]["codex"]["exhausted"],
                    ))
                    if tick < 2:
                        clock.advance(60.0)

                self.assertEqual([1, 1, 1], generations)
                self.assertEqual([], provider_calls)
                clock.advance(780.0)
                post_ttl = self.d.collect_codex(
                    {"homes": [home_ids[0]], "planGuard": False}, state,
                    clock.wall, log, runtime_config=runtime_config,
                    phase_ready=False, clock=clock,
                )
                result = self.d.evaluate(
                    post_ttl,
                    self.d.policy_state(state["providers"]["codex"]),
                    policy, clock.wall,
                )
                self.d.apply_result_state(state, "codex", result.next_state)

        self.assertEqual(1, len(provider_calls))
        self.assertEqual(2, self.d._codex_generation_high_water(state, home_ids[0]))
        self.assertEqual(1, self.d._codex_generation_high_water(state, home_ids[1]))
        self.assertEqual(set(home_ids), set(
            state["providers"]["codex"]["exhausted"],
        ))
        print("LEGACY_EXHAUSTED_CACHE %s" % json.dumps({
            "first_post_ttl_generation": 2,
            "latch_generations": generations,
            "no_clearance": True,
            "provider_calls_before_ttl": 0,
            "provider_calls_total": len(provider_calls),
        }, sort_keys=True))


class CodexUnknownHomeIsolationTests(SubswitchdTestCase):
    def test_subswitch_paths_redirects_every_module_path_together(self):
        root = (Path(self.tempdir.name) / "isolated-root").resolve()
        self.assertEqual(
            {
                "CONFIG_ROOT": root,
                "CONFIG_PATH": root / "config.json",
                "STATE_PATH": root / "state.json",
                "DAEMON_LOCK_PATH": root / "daemon.lock",
                "CONTROL_LOCK_PATH": root / "control.lock",
                "LOG_PATH": root / "logs" / "subswitchd.log",
            },
            self.d.subswitch_paths(root),
        )

    def test_unknown_codex_home_state_is_pruned_once_across_all_stores(self):
        known = (Path(self.tempdir.name) / "known").resolve()
        unknown = (Path(self.tempdir.name) / "ss-integ-unknown").resolve()
        ledger_only = (Path(self.tempdir.name) / "ss-integ-ledger-only").resolve()
        state = self.d.default_state()
        state["providers"]["codex"]["exhausted"] = {
            str(known): {"reason": "provider-wall"},
            str(unknown): {"reason": "provider-wall"},
        }
        state["probeLedger"]["codex"] = {
            str(known): {"reason": "success"},
            str(unknown): {"reason": "success"},
            str(ledger_only): {"reason": "success"},
        }
        state["codexGenerations"] = {str(known): 3, str(unknown): 9}

        self.d._prune_unknown_codex_home_state(
            {"codex": {"homes": [str(known)]}}, state, self.log,
        )

        for store in (
            state["providers"]["codex"]["exhausted"],
            state["probeLedger"]["codex"],
            state["codexGenerations"],
        ):
            self.assertIn(str(known), store)
            self.assertNotIn(str(unknown), store)
            self.assertNotIn(str(ledger_only), store)
        self.assertEqual(
            2, state["operationalCounters"]["codex_pruned_unknown_homes"]
        )
        self.assertEqual(
            1,
            self.log.path.read_text(encoding="utf-8").count(str(unknown)),
        )
        self.assertEqual(
            1,
            self.log.path.read_text(encoding="utf-8").count(str(ledger_only)),
        )

    def test_glob_configured_home_without_auth_is_not_pruned(self):
        root = (Path(self.tempdir.name) / "fleet").resolve()
        root.mkdir()
        configured = (root / "codex-retained").resolve()
        configured.mkdir()
        outside = (Path(self.tempdir.name) / "outside-home").resolve()
        state = self.d.default_state()
        state["providers"]["codex"]["exhausted"] = {
            str(configured): {"reason": "provider-wall"},
            str(outside): {"reason": "provider-wall"},
        }

        self.d._prune_unknown_codex_home_state(
            {"codex": {"homeGlob": str(root / "codex-*")}}, state, self.log,
        )

        exhausted = state["providers"]["codex"]["exhausted"]
        self.assertIn(str(configured), exhausted)
        self.assertNotIn(str(outside), exhausted)

    def test_tick_prunes_after_control_merge_and_before_codex_policy(self):
        source = inspect.getsource(self.d._tick_post_acquisition)
        merged = source.index("merge_control_owned_state(state, persisted)")
        pruned = source.index("_prune_unknown_codex_home_state(")
        codex = source.index('if "codex" in snapshots:')
        self.assertLess(merged, pruned)
        self.assertLess(pruned, codex)

    def test_unknown_codex_probe_slot_is_rejected_without_state_mutation(self):
        known = (Path(self.tempdir.name) / "known").resolve()
        unknown = (Path(self.tempdir.name) / "ss-integ-unknown").resolve()
        self.config_root.mkdir(parents=True, exist_ok=True)
        self.d.CONFIG_PATH.write_text(json.dumps({
            "codex": {"homes": [str(known)]},
        }), encoding="utf-8")
        self.d.STATE_PATH.write_text('{"sentinel":"unchanged"}\n', encoding="utf-8")
        before = self.d.STATE_PATH.read_bytes()

        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            admitted = self.d.control_probe_admit("codex", str(unknown), "usage")
            recorded = self.d.control_probe_record(
                "codex", str(unknown), "usage", "ok",
            )

        self.assertEqual((75, 75), (admitted, recorded))
        self.assertEqual(before, self.d.STATE_PATH.read_bytes())
        rows = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(["unknown-home", "unknown-home"], [
            row["reason"] for row in rows
        ])

    def test_precreate_failure_releases_and_terminalizes_in_one_write(self):
        state = self.d.default_state()
        reservation = {
            "attemptId": "atomic-attempt",
            "fingerprint": "atomic-fingerprint",
            "originalPaneId": "%old",
            "reservedAt": 1000.0,
            "sessionId": "session-id",
            "status": "reserved",
        }
        state["claudePanes"]["%old"] = {
            "resumeAttemptFingerprint": "atomic-fingerprint",
            "resumeAttempts": {
                "session-id": {
                    "lastAttemptAt": 1000.0,
                    "timestamps": [1000.0],
                },
            },
        }
        state["claudeReplacementReservations"] = {
            "atomic-attempt": reservation,
        }
        self.config_root.mkdir(parents=True, exist_ok=True)
        self.d.STATE_PATH.write_text(json.dumps(state), encoding="utf-8")

        with patch.object(
            self.d, "atomic_write", wraps=self.d.atomic_write,
        ) as write:
            self.d._release_failed_precreate_claim(reservation, state)

        self.assertEqual(1, write.call_count)
        persisted = self.d.merge_state(self.d.load_json(self.d.STATE_PATH, {}))
        self.assertEqual(
            "reservation-failed",
            persisted["claudeReplacementReservations"]["atomic-attempt"]["status"],
        )
        pane = persisted["claudePanes"]["%old"]
        self.assertNotIn("resumeAttemptFingerprint", pane)
        self.assertNotIn("session-id", pane["resumeAttempts"])


class CodexControlTests(SubswitchdTestCase):
    def test_control_retains_fresh_source_wall_when_filtering_exhausted_home(self):
        d = self.daemon
        now = 1000.0
        config = {"weeklyThreshold": 95}
        source = d.AccountSnapshot("source", (d.Window("weekly", 100, d.WindowKind.WEEKLY, now+3600),), now,
            probe_allowed=True, probe_succeeded_at=now, probe_started_at=now)
        peer = d.AccountSnapshot("peer", (d.Window("weekly", 95, d.WindowKind.WEEKLY, now+3600),), now,
            probe_allowed=True, probe_succeeded_at=now, probe_started_at=now)
        snapshot = d.ProviderSnapshot("codex", "source", (source, peer))
        def eligibility(home, *_args, **_kwargs):
            return "exhausted" if home == "source" else None
        with patch.object(d, "_persisted_codex_snapshot", return_value=snapshot), \
             patch.object(d, "_codex_home_ineligibility", side_effect=eligibility):
            self.assertEqual("peer", d._codex_control_target("source", config, d.default_state(),
                ["source", "peer"], {}, now))
        with patch.object(d, "_persisted_codex_snapshot", return_value=snapshot), \
             patch.object(d, "_codex_home_ineligibility", return_value="desktop-app-home"):
            self.assertIsNone(d._codex_control_target("source", config, d.default_state(),
                ["source", "peer"], {}, now))

    def home(self, name, account_id):
        home = (Path(self.tempdir.name) / name).resolve()
        home.mkdir(mode=0o700)
        auth = home / "auth.json"
        auth.write_text(
            json.dumps(
                {"tokens": {"account_id": account_id, "access_token": "token"}}
            ),
            encoding="utf-8",
        )
        os.chmod(auth, 0o600)
        return home

    def write_fixture(
        self,
        homes,
        active,
        usages=None,
        exhausted=None,
        observation_ages=None,
        reset_offsets=None,
        probe_generations=None,
    ):
        self.config_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        config = {
            "enforce": True,
            "notify": False,
            "claude": {"enabled": False},
            "codex": {
                "enabled": True,
                "homes": [str(home) for home in homes],
                "planGuard": False,
                "harvest": {"enabled": False},
            },
        }
        (self.config_root / "config.json").write_text(json.dumps(config))
        state = self.d.default_state()
        if exhausted:
            state["providers"]["codex"]["exhausted"] = exhausted
        now = time.time()
        accounts = []
        for home in homes:
            observed_at = now - (observation_ages or {}).get(str(home), 0.0)
            reset_at = now + (reset_offsets or {}).get(str(home), 2000.0)
            accounts.append(
                self.d.AccountSnapshot(
                    str(home),
                    (
                        self.d.Window(
                            "weekly",
                            (usages or {}).get(str(home), 10.0),
                            self.d.WindowKind.WEEKLY,
                            reset_at,
                        ),
                    ),
                    observed_at,
                    probe_succeeded_at=observed_at,
                    probe_started_at=observed_at,
                    probe_generation=(probe_generations or {}).get(str(home), 0),
                    probe_allowed=True,
                )
            )
        snapshot = self.d.ProviderSnapshot("codex", str(active), tuple(accounts))
        state["snapshots"]["codex"] = self.d.snapshot_json(snapshot)
        self.d.atomic_write(
            self.config_root / "state.json",
            json.dumps(state, indent=2, sort_keys=True) + "\n",
        )
        self.d.atomic_write(self.config_root / "codex-current", str(active) + "\n")
        return state

    def run_main(self, *arguments):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = self.d.main(list(arguments))
        return code, stdout.getvalue(), stderr.getvalue()

    def test_codex_home_exact_success_and_refusal_output(self):
        home = self.home("codex-a", "acct-a")
        self.write_fixture([home], home)
        self.assertEqual((0, str(home) + "\n"), self.run_main("codex-home")[:2])

        (self.config_root / "codex-current").write_text("relative/home\n")
        self.assertEqual(
            (1, '{"status":"refused","reason":"invalid-active-home"}\n'),
            self.run_main("codex-home")[:2],
        )

    def test_codex_home_keeps_current_home_when_usage_is_unknown(self):
        home = self.home("codex-unknown", "acct-unknown")
        state = self.write_fixture([home], home)
        state["snapshots"]["codex"] = self.d.snapshot_json(
            self.d.ProviderSnapshot(
                "codex", str(home),
                (self.d.AccountSnapshot(str(home), tuple(), None, "usage unknown"),),
            )
        )
        self.d.atomic_write(
            self.config_root / "state.json",
            json.dumps(state, indent=2, sort_keys=True) + "\n",
        )

        self.assertEqual((0, str(home) + "\n"), self.run_main("codex-home")[:2])

    def test_codex_home_check_reports_exhausted_with_reset(self):
        home = self.home("codex-exhausted", "acct-exhausted")
        reset_at = time.time() + 3600.0
        self.write_fixture(
            [home], home,
            exhausted={str(home): {
                "observedAt": time.time(),
                "reason": "usage-limit",
                "resetAt": reset_at,
                "generation": 1,
            }},
            observation_ages={str(home): 60.0},
        )

        code, stdout, stderr = self.run_main("codex-home", "--check", str(home))

        self.assertEqual(0, code)
        self.assertEqual("", stderr)
        self.assertEqual({
            "admissible": False,
            "reason": "exhausted",
            "resetAt": reset_at,
        }, json.loads(stdout))

    def test_codex_home_check_admits_fresh_headroom_newer_than_latch(self):
        home = self.home("codex-recovered", "acct-recovered")
        now = time.time()
        self.write_fixture(
            [home], home,
            exhausted={str(home): {
                "observedAt": now - 60.0,
                "reason": "usage-limit",
                "resetAt": now + 3600.0,
                "generation": 1,
            }},
            usages={str(home): 0.0},
            probe_generations={str(home): 1},
        )

        code, stdout, stderr = self.run_main("codex-home", "--check", str(home))

        self.assertEqual(0, code)
        self.assertEqual("", stderr)
        self.assertEqual({
            "admissible": True, "reason": "ok", "resetAt": None,
        }, json.loads(stdout))

    def test_codex_home_check_rejects_legacy_latch_with_pre_latch_evidence(self):
        home = self.home("codex-legacy-latch", "acct-legacy-latch")
        now = time.time()
        self.write_fixture(
            [home], home,
            exhausted={str(home): {
                "observedAt": now - 60.0,
                "reason": "usage-limit",
                "resetAt": now + 3600.0,
            }},
            usages={str(home): 0.0},
        )

        code, stdout, stderr = self.run_main("codex-home", "--check", str(home))

        self.assertEqual(0, code)
        self.assertEqual("", stderr)
        self.assertEqual({
            "admissible": False, "reason": "exhausted", "resetAt": unittest.mock.ANY,
        }, json.loads(stdout))

    def test_codex_home_check_expired_latch_requires_post_reset_allowed_probe(self):
        home = self.home("codex-expired-unproven", "acct-expired-unproven")
        now = time.time()
        state = self.write_fixture(
            [home], home,
            exhausted={str(home): {
                "observedAt": now - 120.0,
                "reason": "usage-limit",
                "resetAt": now - 60.0,
                "generation": 1,
            }},
            probe_generations={str(home): 1},
        )
        account = state["snapshots"]["codex"]["accounts"][0]
        account["observed_at"] = now - 90.0
        account["probe_succeeded_at"] = now - 90.0
        account["probe_started_at"] = now - 121.0
        account["probe_error"] = "HTTP 429"
        self.d.atomic_write(
            self.config_root / "state.json",
            json.dumps(state, indent=2, sort_keys=True) + "\n",
        )
        state = json.loads((self.config_root / "state.json").read_text())
        config = json.loads((self.config_root / "config.json").read_text())
        snapshot = self.d._persisted_codex_snapshot(state, str(home))

        code, stdout, stderr = self.run_main("codex-home", "--check", str(home))

        self.assertTrue(self.d._codex_control_home_is_positively_unusable(
            str(home), state, snapshot, config, now,
        ))
        self.assertEqual(0, code)
        self.assertEqual("", stderr)
        self.assertEqual({
            "admissible": False, "reason": "exhausted", "resetAt": now - 60.0,
        }, json.loads(stdout))

    def test_codex_home_check_admits_post_expiry_allowed_probe(self):
        home = self.home("codex-expired-recovered", "acct-expired-recovered")
        now = time.time()
        state = self.write_fixture(
            [home], home,
            exhausted={str(home): {
                "observedAt": now - 120.0,
                "reason": "usage-limit",
                "resetAt": now - 60.0,
                "generation": 1,
            }},
            probe_generations={str(home): 1},
        )
        account = state["snapshots"]["codex"]["accounts"][0]
        account["probe_started_at"] = now - 30.0
        self.d.atomic_write(
            self.config_root / "state.json",
            json.dumps(state, indent=2, sort_keys=True) + "\n",
        )
        state = json.loads((self.config_root / "state.json").read_text())
        config = json.loads((self.config_root / "config.json").read_text())
        snapshot = self.d._persisted_codex_snapshot(state, str(home))

        code, stdout, stderr = self.run_main("codex-home", "--check", str(home))

        self.assertFalse(self.d._codex_control_home_is_positively_unusable(
            str(home), state, snapshot, config, now,
        ))
        self.assertEqual(0, code)
        self.assertEqual("", stderr)
        self.assertEqual({
            "admissible": True, "reason": "ok", "resetAt": None,
        }, json.loads(stdout))

    def test_codex_home_check_reports_walled_with_reset(self):
        home = self.home("codex-walled", "acct-walled")
        self.write_fixture([home], home, usages={str(home): 100.0})
        state = json.loads((self.config_root / "state.json").read_text())
        expected_reset = state["snapshots"]["codex"]["accounts"][0]["windows"][0]["resets_at"]

        code, stdout, stderr = self.run_main("codex-home", "--check", str(home))

        self.assertEqual(0, code)
        self.assertEqual("", stderr)
        self.assertEqual({
            "admissible": False,
            "reason": "walled",
            "resetAt": expected_reset,
        }, json.loads(stdout))

    def test_codex_home_check_reports_excluded(self):
        home = self.home("codex-excluded", "acct-excluded")
        self.write_fixture([home], home)
        config = json.loads((self.config_root / "config.json").read_text())
        config["codex"]["appHome"] = str(home)
        (self.config_root / "config.json").write_text(json.dumps(config))

        code, stdout, stderr = self.run_main("codex-home", "--check", str(home))

        self.assertEqual(0, code)
        self.assertEqual("", stderr)
        self.assertEqual({
            "admissible": False, "reason": "excluded", "resetAt": None,
        }, json.loads(stdout))

    def test_codex_home_check_reports_mode(self):
        home = self.home("codex-mode", "acct-mode")
        self.write_fixture([home], home)
        home.chmod(0o755)

        code, stdout, stderr = self.run_main("codex-home", "--check", str(home))

        self.assertEqual(0, code)
        self.assertEqual("", stderr)
        self.assertEqual({
            "admissible": False, "reason": "mode", "resetAt": None,
        }, json.loads(stdout))

    def test_codex_home_check_reports_unknown_home(self):
        home = self.home("codex-known", "acct-known")
        self.write_fixture([home], home)
        unknown = str((Path(self.tempdir.name) / "codex-unknown").resolve())

        code, stdout, stderr = self.run_main("codex-home", "--check", unknown)

        self.assertEqual(0, code)
        self.assertEqual("", stderr)
        self.assertEqual({
            "admissible": False, "reason": "unknown-home", "resetAt": None,
        }, json.loads(stdout))

    def test_codex_home_check_reports_ok(self):
        home = self.home("codex-ok", "acct-ok")
        self.write_fixture([home], home)

        code, stdout, stderr = self.run_main("codex-home", "--check", str(home))

        self.assertEqual(0, code)
        self.assertEqual("", stderr)
        self.assertEqual({
            "admissible": True, "reason": "ok", "resetAt": None,
        }, json.loads(stdout))

    def test_codex_home_record_stale_redirect_persists_counter(self):
        stale = self.home("codex-stale", "acct-stale")
        pointer = self.home("codex-pointer", "acct-pointer")
        self.write_fixture([stale, pointer], pointer)

        code, stdout, stderr = self.run_main(
            "codex-home", "--record-stale-redirect"
        )

        self.assertEqual(0, code)
        self.assertEqual("", stderr)
        self.assertEqual(str(pointer) + "\n", stdout)
        state = json.loads((self.config_root / "state.json").read_text())
        self.assertEqual(
            1,
            state["operationalCounters"]["shim_stale_home_redirected"],
        )

    def test_codex_rotate_exhaustion_between_ticks_survives_next_persist(self):
        first = self.home("codex-a", "acct-a")
        second = self.home("codex-b", "acct-b")
        daemon_state = self.write_fixture([first, second], first)
        config = json.loads(
            (self.config_root / "config.json").read_text(encoding="utf-8")
        )
        config.update({
            "enforce": False,
            "notify": False,
            "dailyProof": {"enabled": False},
            "alerts": {"rawClaudeProcesses": False},
            "claude": {"enabled": False},
        })
        config["codex"]["enabled"] = False

        self.daemon.tick(
            config, daemon_state, False, self.log, inventory_source=lambda: {}
        )
        code, stdout, stderr = self.run_main(
            "codex-rotate", "--exhausted", str(second)
        )
        self.assertEqual(0, code, stderr)
        self.assertEqual(str(first) + "\n", stdout)
        self.daemon._reload_tick_state(daemon_state)
        self.daemon.tick(
            config, daemon_state, False, self.log, inventory_source=lambda: {}
        )

        saved = json.loads(
            (self.config_root / "state.json").read_text(encoding="utf-8")
        )
        self.assertEqual(
            "usage-limit",
            saved["providers"]["codex"]["exhausted"][str(second)]["reason"],
        )

    def test_codex_home_refuses_missing_and_exhausted_pointer(self):
        home = self.home("codex-a", "acct-a")
        self.write_fixture([home], home)
        (self.config_root / "codex-current").unlink()
        self.assertEqual(
            (1, '{"status":"refused","reason":"invalid-active-home"}\n'),
            self.run_main("codex-home")[:2],
        )

        reset_at = time.time() + 3600.0
        self.write_fixture(
            [home],
            home,
            exhausted={
                str(home): {"observedAt": 1000.0, "reason": "usage-limit",
                            "resetAt": reset_at}
            },
        )
        self.assertEqual(
            (1, json.dumps({"status": "refused", "reason": "no-quota",
                            "nextResetAt": reset_at,
                            "nextResetHome": str(home), "cause": "quota",
                            "loginDeadHomes": []}, separators=(",", ":")) + "\n"),
            self.run_main("codex-home")[:2],
        )

        self.write_fixture([home], home)
        (home / "auth.json").unlink()
        self.assertEqual(
            (1, '{"status":"refused","reason":"no-quota","nextResetAt":null,"nextResetHome":null,"cause":"quota","loginDeadHomes":[]}\n'),
            self.run_main("codex-home")[:2],
        )

    def test_repo_subswitchctl_dispatches_to_daemon(self):
        home = self.home("codex-a", "acct-a")
        self.write_fixture([home], home)
        environment = os.environ.copy()
        environment["SUBSWITCH_CONFIG_HOME"] = str(self.config_root)
        completed = subprocess.run(
            [sys.executable, str(REPO_ROOT / "bin" / "subswitchctl"), "codex-home"],
            env=environment,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        self.assertEqual((0, str(home) + "\n"), (completed.returncode, completed.stdout))

    def test_repo_subswitchctl_probe_json_and_resets_at_contract(self):
        home = self.home("codex-a", "acct-a")
        self.write_fixture([home], home)
        environment = os.environ.copy()
        environment.update({
            "SUBSWITCH_CONFIG_HOME": str(self.config_root),
            "SUBSWITCH_PROBE_EPISODE": "cli-contract",
        })
        command = [sys.executable, str(REPO_ROOT / "bin" / "subswitchctl")]
        admitted = subprocess.run(
            command + [
                "probe-admit", "--provider", "claude", "--slot", "7",
                "--kind", "plan",
            ],
            env=environment, text=True, capture_output=True, check=False,
        )
        self.assertEqual(0, admitted.returncode, admitted.stderr)
        self.assertEqual({
            "admitted": True,
            "cachedUsage": None,
            "explain": False,
            "kind": "plan",
            "provider": "claude",
            "reason": "due",
            "slot": "7",
        }, json.loads(admitted.stdout))

        recorded = subprocess.run(
            command + [
                "probe-record", "--provider", "claude", "--slot", "7",
                "--kind", "plan", "--status", "ok",
                "--resets-at", "2026-09-03T00:00:00Z",
            ],
            env=environment, text=True, capture_output=True, check=False,
        )
        self.assertEqual(0, recorded.returncode, recorded.stderr)
        self.assertEqual({
            "kind": "plan",
            "provider": "claude",
            "recorded": True,
            "slot": "7",
            "status": "ok",
        }, json.loads(recorded.stdout))
        state = json.loads((self.config_root / "state.json").read_text())
        self.assertEqual(
            "2026-09-03T00:00:00Z",
            state["probeLedger"]["claude"]["7"]["last_resets_at"],
        )

    def test_codex_homes_json_uses_selector_health_predicate(self):
        first = self.home("codex-a", "acct-a")
        second = self.home("codex-b", "acct-b")
        self.write_fixture([first, second], first)
        state = json.loads((self.config_root / "state.json").read_text())
        state["snapshots"]["codex"]["accounts"][1]["probe_allowed"] = False
        self.d.atomic_write(
            self.config_root / "state.json",
            json.dumps(state, indent=2, sort_keys=True) + "\n",
        )

        code, stdout, _stderr = self.run_main("codex-homes", "--json")

        self.assertEqual(0, code)
        rows = json.loads(stdout)
        self.assertEqual(
            {str(first): True, str(second): False},
            {row["home"]: row["freshHealthy"] for row in rows},
        )

    def test_concurrent_rotates_select_once_under_machine_lock(self):
        first = self.home("codex-a", "acct-a")
        second = self.home("codex-b", "acct-b")
        self.write_fixture([first, second], first)
        environment = os.environ.copy()
        environment["SUBSWITCH_CONFIG_HOME"] = str(self.config_root)
        command = [
            sys.executable,
            str(REPO_ROOT / "bin" / "subswitchctl"),
            "codex-rotate",
            "--exhausted",
            str(first),
        ]
        clients = [
            subprocess.Popen(
                command,
                env=environment,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            for _ in range(2)
        ]
        completed = [client.communicate(timeout=5.0) for client in clients]
        self.assertEqual([0, 0], [client.returncode for client in clients])
        self.assertEqual(
            [str(second) + "\n", str(second) + "\n"],
            [stdout for stdout, _stderr in completed],
        )
        self.assertEqual(
            str(second) + "\n",
            (self.config_root / "codex-current").read_text(),
        )

    def test_rotate_waits_for_machine_lock(self):
        first = self.home("codex-a", "acct-a")
        second = self.home("codex-b", "acct-b")
        self.write_fixture([first, second], first)
        ready = Path(self.tempdir.name) / "lock-ready"
        script = (
            "import fcntl,pathlib,time; "
            "p=pathlib.Path(%r); p.parent.mkdir(parents=True,exist_ok=True); "
            "h=p.open('a+'); fcntl.flock(h,fcntl.LOCK_EX); "
            "pathlib.Path(%r).write_text('ready'); time.sleep(.35)"
            % (str(self.d.CONTROL_LOCK_PATH), str(ready))
        )
        holder = subprocess.Popen([sys.executable, "-c", script])
        self.addCleanup(lambda: holder.poll() is None and holder.terminate())
        deadline = time.monotonic() + 2.0
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(ready.exists())

        started = time.monotonic()
        code, stdout, _stderr = self.run_main(
            "codex-rotate", "--exhausted", str(first)
        )
        elapsed = time.monotonic() - started
        holder.wait(timeout=2.0)
        self.assertGreaterEqual(elapsed, 0.20)
        self.assertEqual((0, str(second) + "\n"), (code, stdout))

    def test_concurrent_rotates_interleaved_with_daemon_preserve_latches(self):
        first = self.home("codex-a", "acct-a")
        second = self.home("codex-b", "acct-b")
        third = self.home("codex-c", "acct-c")
        retained_observed_at = time.time()
        retained = {
            str(third): {
                "observedAt": retained_observed_at,
                "resetAt": retained_observed_at + 3600.0,
                "reason": "usage-limit",
                "generation": 1,
            }
        }
        before = self.write_fixture(
            [first, second, third], first, exhausted=retained,
            observation_ages={str(third): 120.0},
        )
        config = json.loads((self.config_root / "config.json").read_text())
        daemon_state = self.d.merge_state(json.loads(json.dumps(before)))
        daemon_snapshot = self.d._persisted_codex_snapshot(
            daemon_state, str(first)
        )
        collection_started = threading.Event()
        finish_collection = threading.Event()
        daemon_errors = []

        def collect_while_clients_rotate(*_args, **_kwargs):
            collection_started.set()
            if not finish_collection.wait(timeout=5.0):
                raise RuntimeError("test did not release daemon collection")
            return daemon_snapshot

        def run_daemon_tick():
            try:
                self.d.tick(
                    config, daemon_state, False, self.log,
                    inventory_source=self.inventory_source,
                )
            except BaseException as error:
                daemon_errors.append(error)

        environment = os.environ.copy()
        environment["SUBSWITCH_CONFIG_HOME"] = str(self.config_root)
        command = [
            sys.executable,
            str(REPO_ROOT / "bin" / "subswitchctl"),
            "codex-rotate",
            "--exhausted",
            str(first),
        ]
        with contextlib.ExitStack() as stack:
            stack.enter_context(
                patch.object(
                    self.d,
                    "collect_codex",
                    side_effect=collect_while_clients_rotate,
                )
            )
            for name in (
                "scan_dead_codex_auth",
                "scan_unusable_codex_fleet",
                "scan_unlanded_switches",
                "scan_walled_codex_processes",
            ):
                stack.enter_context(patch.object(self.d, name))
            stack.enter_context(
                patch.object(self.d, "scan_codex_panes", return_value=[])
            )
            stack.enter_context(
                patch.object(self.d, "guard_codex_identities", return_value={})
            )
            daemon_switch = stack.enter_context(
                patch.object(self.d, "execute_switch")
            )

            daemon_thread = threading.Thread(target=run_daemon_tick)
            daemon_thread.start()
            self.assertTrue(collection_started.wait(timeout=2.0))
            lock_handle = self.d.acquire_control_lock()
            try:
                clients = [
                    subprocess.Popen(
                        command,
                        env=environment,
                        text=True,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                    )
                    for _ in range(2)
                ]
            finally:
                self.d.release_control_lock(lock_handle)
            completed = [client.communicate(timeout=5.0) for client in clients]
            finish_collection.set()
            daemon_thread.join(timeout=5.0)

        self.assertFalse(daemon_thread.is_alive())
        self.assertEqual([], daemon_errors)
        self.assertEqual([0, 0], [client.returncode for client in clients])
        self.assertEqual(
            [str(second) + "\n", str(second) + "\n"],
            [stdout for stdout, _stderr in completed],
        )
        self.assertEqual(
            str(second) + "\n",
            (self.config_root / "codex-current").read_text(),
        )
        daemon_switch.assert_not_called()
        saved = json.loads((self.config_root / "state.json").read_text())
        exhausted = saved["providers"]["codex"]["exhausted"]
        self.assertEqual({str(first), str(third)}, set(exhausted))
        self.assertEqual(retained[str(third)], exhausted[str(third)])

    def test_pre_latch_inflight_response_cannot_clear_or_rotate_back(self):
        first = self.home("codex-a", "acct-a")
        second = self.home("codex-b", "acct-b")
        state = self.write_fixture([first, second], first)
        config = json.loads((self.config_root / "config.json").read_text())
        for account in state["snapshots"]["codex"]["accounts"]:
            account["observed_at"] = 1000.0
            account["probe_succeeded_at"] = 1000.0
            account["probe_started_at"] = 1000.0
            account["windows"][0]["resets_at"] = 5000.0
        self.d.atomic_write(
            self.config_root / "state.json",
            json.dumps(state, indent=2, sort_keys=True) + "\n",
        )
        request_clock = FakeSchedulerClock(1000.0)
        self.d.record_direct_probe(
            state,
            self.d._provider_key("codex", str(second)),
            1000.0,
            config,
            "success",
            (self.d.Window(
                "weekly", 10.0, self.d.WindowKind.WEEKLY, 5000.0,
            ),),
            probe_allowed=True,
            clock=request_clock,
        )
        admitted = self.d.direct_probe_budget(
            state,
            self.d._provider_key("codex", str(first)),
            1000.0,
            config,
            self.log,
            clock=request_clock,
        )
        self.assertTrue(admitted.allowed)

        with patch.object(self.d.time, "time", return_value=1001.0):
            code, stdout, stderr = self.run_main(
                "codex-rotate", "--exhausted", str(first)
            )
        self.assertEqual((0, str(second) + "\n", ""), (code, stdout, stderr))
        self.assertEqual(
            str(second) + "\n",
            (self.config_root / "codex-current").read_text(),
        )

        state = self.d.merge_state(json.loads(
            (self.config_root / "state.json").read_text()
        ))
        response_clock = FakeSchedulerClock(1002.0)
        self.d.record_direct_probe(
            state,
            self.d._provider_key("codex", str(first)),
            1000.0,
            config,
            "success",
            (self.d.Window(
                "weekly", 0.0, self.d.WindowKind.WEEKLY, 5000.0,
            ),),
            probe_allowed=True,
            clock=response_clock,
        )
        ledger = state["probeLedger"]["codex"][str(first)]
        self.assertEqual(1000.0, ledger["direct_observation_started_at"])
        self.assertEqual(1002.0, ledger["observed_at"])
        snapshot = self.d.collect_codex(
            config["codex"],
            state,
            1002.0,
            self.log,
            runtime_config=config,
            clock=response_clock,
        )
        provider_state = self.d.policy_state(state["providers"]["codex"])
        result = self.d.evaluate(
            snapshot,
            provider_state,
            self.d.PolicyConfig(stale_max_seconds=900.0),
            1002.0,
        )

        self.assertIn(str(first), result.next_state.exhausted)
        self.assertFalse(any(
            isinstance(decision, self.d.SwitchDecision)
            and decision.to_account_id == str(first)
            for decision in result.decisions
        ))
        self.assertEqual(
            str(second) + "\n",
            (self.config_root / "codex-current").read_text(),
        )

    def test_rotate_never_mutates_auth_and_persists_latch_before_pointer(self):
        first = self.home("codex-a", "acct-a")
        second = self.home("codex-b", "acct-b")
        self.write_fixture([first, second], first)
        before = {home: (home / "auth.json").read_bytes() for home in (first, second)}
        with patch.object(self.d, "atomic_pointer", side_effect=OSError("crash")):
            code, stdout, _stderr = self.run_main(
                "codex-rotate", "--exhausted", str(first)
            )
        self.assertEqual((2, ""), (code, stdout))
        self.assertEqual(
            before,
            {home: (home / "auth.json").read_bytes() for home in (first, second)},
        )
        saved = json.loads((self.config_root / "state.json").read_text())
        self.assertIn(str(first), saved["providers"]["codex"]["exhausted"])
        self.assertEqual(str(first) + "\n", (self.config_root / "codex-current").read_text())
        self.assertEqual(
            (0, str(second) + "\n"),
            self.run_main("codex-home")[:2],
        )
        self.assertEqual(str(second) + "\n", (self.config_root / "codex-current").read_text())
        self.assertEqual(before, {home: (home / "auth.json").read_bytes()
                                  for home in (first, second)})

    def test_successful_rotate_never_mutates_auth_json(self):
        first = self.home("codex-a", "acct-a")
        second = self.home("codex-b", "acct-b")
        self.write_fixture([first, second], first)
        before = {
            home: (home / "auth.json").read_bytes() for home in (first, second)
        }

        code, stdout, _stderr = self.run_main(
            "codex-rotate", "--exhausted", str(first)
        )

        self.assertEqual((0, str(second) + "\n"), (code, stdout))
        self.assertEqual(
            before,
            {home: (home / "auth.json").read_bytes() for home in (first, second)},
        )

    def test_one_home_rotate_is_fleet_exhausted_and_preserves_pointer(self):
        only = self.home("codex-a", "acct-a")
        self.write_fixture([only], only)

        code, stdout, _stderr = self.run_main(
            "codex-rotate", "--exhausted", str(only)
        )

        self.assertEqual(
            (3, '{"status":"fleet-exhausted","reason":"no-fresh-healthy-home"}\n'),
            (code, stdout),
        )
        self.assertEqual(
            str(only) + "\n",
            (self.config_root / "codex-current").read_text(encoding="utf-8"),
        )

    def test_rotate_proven_wall_prefers_more_serviceable_pressure_peer(self):
        """Control rotation shares the wall-only fallback and headroom order."""
        hi = self.home("codex-hi", "acct-hi")
        gus = self.home("codex-gus", "acct-gus")
        admin = self.home("codex-admin", "acct-admin")
        self.write_fixture(
            [hi, gus, admin], hi,
            usages={str(gus): 95.0, str(admin): 99.0},
            # Admin resets sooner; its one remaining percent must not win.
            reset_offsets={str(gus): 3600.0, str(admin): 60.0},
        )

        code, stdout, stderr = self.run_main(
            "codex-rotate", "--exhausted", str(hi),
        )

        self.assertEqual((0, str(gus) + "\n", ""), (code, stdout, stderr))
        self.assertEqual(
            str(gus) + "\n",
            (self.config_root / "codex-current").read_text(encoding="utf-8"),
        )

    def test_rotate_chooses_fresh_healthy_over_stale_exhausted_home(self):
        first = self.home("codex-a", "acct-a")
        stale = self.home("codex-b", "acct-b")
        fresh = self.home("codex-c", "acct-c")
        self.write_fixture(
            [first, stale, fresh],
            first,
            usages={str(stale): 100.0, str(fresh): 40.0},
            observation_ages={str(stale): 901.0},
            reset_offsets={str(stale): -60.0},
            exhausted={
                str(stale): {
                    "observedAt": time.time() - 901.0,
                    "reason": "usage-limit",
                }
            },
        )

        code, stdout, _stderr = self.run_main(
            "codex-rotate", "--exhausted", str(first)
        )

        self.assertEqual((0, str(fresh) + "\n"), (code, stdout))

    def test_atomic_pointer_does_not_parse_credential(self):
        first = self.home("codex-a", "acct-a")
        second = self.home("codex-b", "acct-b")
        self.write_fixture([first, second], first)
        (second / "auth.json").write_text("not-json\n", encoding="utf-8")

        self.d.atomic_pointer(str(second))

        self.assertEqual(
            str(second) + "\n",
            (self.config_root / "codex-current").read_text(encoding="utf-8"),
        )

    def test_no_fresh_healthy_home_is_structured_and_preserves_pointer(self):
        first = self.home("codex-a", "acct-a")
        second = self.home("codex-b", "acct-b")
        self.write_fixture([first, second], first, usages={str(second): 100.0})
        code, stdout, _stderr = self.run_main(
            "codex-rotate", "--exhausted", str(first)
        )
        self.assertEqual(
            (3, '{"status":"fleet-exhausted","reason":"no-fresh-healthy-home"}\n'),
            (code, stdout),
        )
        self.assertEqual(str(first) + "\n", (self.config_root / "codex-current").read_text())
        code, output, _ = self.run_main("codex-home")
        saved = json.loads((self.config_root / "state.json").read_text())
        self.assertEqual((1, {"status": "refused", "reason": "no-quota",
                              "nextResetAt": saved["providers"]["codex"]["exhausted"][str(first)]["resetAt"],
                              "nextResetHome": str(first), "cause": "quota",
                              "loginDeadHomes": []}), (code, json.loads(output)))
        self.assertEqual(str(first) + "\n", (self.config_root / "codex-current").read_text())

    def test_invalid_target_is_structured_and_pointer_is_preserved(self):
        first = self.home("codex-a", "acct-a")
        second = self.home("codex-b", "acct-b")
        self.write_fixture([first, second], first)
        real_valid = self.d._valid_codex_control_home

        def reject_target(home, config, state, exclusions):
            if home == str(second):
                return False
            return real_valid(home, config, state, exclusions)

        with patch.object(
            self.d, "_valid_codex_control_home", side_effect=reject_target
        ):
            code, stdout, _stderr = self.run_main(
                "codex-rotate", "--exhausted", str(first)
            )
        self.assertEqual(
            (1, '{"status":"refused","reason":"invalid-target-home"}\n'),
            (code, stdout),
        )
        self.assertEqual(
            str(first) + "\n", (self.config_root / "codex-current").read_text()
        )

    def test_stale_breach_is_refused_for_past_and_future_resets(self):
        for reset_offset in (-60.0, 2000.0):
            with self.subTest(reset_offset=reset_offset):
                first = self.home("codex-a-%s" % abs(int(reset_offset)), "acct-a")
                stale = self.home("codex-b-%s" % abs(int(reset_offset)), "acct-b")
                self.write_fixture(
                    [first, stale],
                    first,
                    usages={str(stale): 100.0},
                    observation_ages={str(stale): 1201.0},
                    reset_offsets={str(stale): reset_offset},
                )
                code, stdout, _stderr = self.run_main(
                    "codex-rotate", "--exhausted", str(first)
                )
                self.assertEqual(3, code)
                self.assertEqual(
                    '{"status":"fleet-exhausted","reason":"no-fresh-healthy-home"}\n',
                    stdout,
                )
                self.assertEqual(
                    str(first) + "\n",
                    (self.config_root / "codex-current").read_text(),
                )

    def test_glob_discovery_has_no_hardcoded_count(self):
        homes = [self.home(".codex" if i == 1 else ".codex-%d" % i, "acct-%d" % i)
                 for i in range(1, 7)]
        ignored = Path(self.tempdir.name) / ".codex-not-logged-in"
        ignored.mkdir()
        discovered = self.d.resolve_codex_homes(
            {"homeGlob": str(Path(self.tempdir.name) / ".codex*")}
        )
        self.assertEqual({str(home) for home in homes}, set(discovered))

    def test_fold58_fix5_control_rotate_advances_once_when_snapshot_omits_reported_home(self):
        """The control latch is one event even when its old snapshot lacks it."""
        reported = self.home("fold58-reported", "fold58-reported")
        target = self.home("fold58-target", "fold58-target")
        state = self.write_fixture([reported, target], reported)
        state["codexGenerations"][str(reported)] = 7
        state["providers"]["codex"]["exhausted"][str(reported)] = {
            "observedAt": 900.0,
            "reason": "usage-limit",
            "generation": 7,
        }
        state["snapshots"]["codex"] = self.d.snapshot_json(
            self.d.ProviderSnapshot(
                "codex", str(reported),
                (self.d.AccountSnapshot(
                    str(target),
                    (self.d.Window(
                        "weekly", 10.0, self.d.WindowKind.WEEKLY, 5_000.0,
                    ),),
                    1_000.0,
                    probe_succeeded_at=1_000.0,
                    probe_started_at=1_000.0,
                    probe_allowed=True,
                ),),
            )
        )
        self.d.atomic_write(
            self.config_root / "state.json", json.dumps(state, sort_keys=True),
        )

        with patch.object(self.d.time, "time", return_value=1_001.0):
            code, stdout, stderr = self.run_main(
                "codex-rotate", "--exhausted", str(reported)
            )

        self.assertEqual((0, str(target) + "\n", ""), (code, stdout, stderr))
        saved = self.d.merge_state(json.loads(
            (self.config_root / "state.json").read_text(encoding="utf-8")
        ))
        self.assertEqual(
            8, saved["codexGenerations"][str(reported)],
        )
        self.assertEqual(
            8,
            saved["providers"]["codex"]["exhausted"][str(reported)]["generation"],
        )

    def _assert_fold58_fix5_seed_range(self, first_seed, stop_seed):
        """Exercise the same real Codex collection/state transitions for a seed range."""
        homes = [
            self._tick_home("fold58-property-%s" % index)
            for index in range(2)
        ]
        legacy = self._tick_home("fold58-property-legacy-generationless")
        missing = self._tick_home("fold58-property-refresh-only")
        (missing / "auth.json").write_text(
            json.dumps({"tokens": {"refresh_token": "refresh-only"}}),
            encoding="utf-8",
        )
        os.chmod(missing / "auth.json", 0o600)
        self.write_fixture(homes + [legacy, missing], homes[0])
        home_ids = [str(home) for home in homes]
        legacy_home = str(legacy)
        missing_home = str(missing)
        all_homes = home_ids + [legacy_home, missing_home]
        runtime_config = {
            "probing": {
                "directMinIntervalSeconds": 900,
                "http429BackoffSeconds": 3600,
            },
        }
        policy = self.d.PolicyConfig(
            stale_max_seconds=900.0, require_five_hour=False,
        )
        required = (
            "exhausted", "control-rotate", "cached-exhausted", "headroom",
            "exhausted", "backoff", "deferred", "missing-token",
            "restart-merge", "backward-clock",
        )
        started = time.monotonic()

        with patch.dict(os.environ, {"SUBSWITCH_NETWORK_GUARD": "1"}):
            for seed in range(first_seed, stop_seed):
                rng = random.Random(seed)
                clock = FakeSchedulerClock(
                    1_000_000.0 + seed * 10_000.0, 10_000.0 + seed,
                    "fold58-boot-%d" % seed, "fold58-process-%d" % seed,
                )
                state = self.d.default_state()
                state["codexGenerations"][missing_home] = 1
                state["providers"]["codex"]["exhausted"][missing_home] = {
                    "observedAt": clock.wall - 1.0,
                    "resetAt": clock.wall + 3_600.0,
                    "reason": "usage-limit",
                    "generation": 1,
                }
                state["providers"]["codex"]["exhausted"][legacy_home] = {
                    "observedAt": clock.wall - 1.0,
                    "resetAt": clock.wall + 3_600.0,
                    "reason": "usage-limit",
                }
                state["probeLedger"]["codex"][legacy_home] = {
                    "call_outcomes": {"direct": {"reason": "success"}},
                    "direct_reason": "success",
                    "direct_until_wall": clock.wall + 900.0,
                    "last_direct_probe_at": clock.wall,
                    "last_usage_probe_at": clock.wall,
                    "observed_at": clock.wall,
                    "probe_allowed": False,
                    "reason": "success",
                    "source": "direct",
                    "windows": [{
                        "kind": "weekly", "name": "weekly",
                        "resets_at": clock.wall + 3_600.0,
                        "used_percent": 100.0,
                    }],
                }
                self.d.atomic_write(
                    self.d.STATE_PATH, json.dumps(state, sort_keys=True),
                )
                self.d.atomic_write(
                    self.config_root / "codex-current", home_ids[0] + "\n",
                )
                log = self.d.Log(self.config_root / ("fold58-%d.log" % seed))
                trace = []
                expected_events = {home: 0 for home in all_homes}
                expected_events[legacy_home] = 1
                baseline_generations = {
                    home: self.d._codex_generation_high_water(state, home)
                    for home in all_homes
                }
                prior_durable = dict(baseline_generations)
                active = home_ids[0]
                last_latched_home = None
                control_target_evidence = None
                provider_attempts = {home: [] for home in all_homes}
                latched_attempts = {home: [] for home in all_homes}
                provider_invocations = []
                clearances = []
                response_modes = {}

                def check(condition, invariant, detail=""):
                    if not condition:
                        self.fail(
                            "%s failed; first_seed=%d first_tick=%d detail=%s trace=%r"
                            % (invariant, seed, tick, detail, trace)
                        )

                def latch_map(value):
                    exhausted = value["providers"]["codex"].get("exhausted", {})
                    return json.loads(json.dumps(exhausted))

                def apply_cycle(snapshot, stage):
                    """Use production evaluate/apply and count semantic latch events."""
                    prior = latch_map(state)
                    result = self.d.evaluate(
                        snapshot,
                        self.d.policy_state(state["providers"]["codex"]),
                        policy,
                        clock.wall,
                    )
                    candidates = result.next_state.exhausted
                    evidence = {account.account_id: account for account in snapshot.accounts}
                    for account_id, prior_latch in prior.items():
                        if account_id not in candidates and isinstance(prior_latch, dict):
                            clearances.append((
                                account_id,
                                self.d.codex_latch_generation(prior_latch),
                                evidence.get(account_id),
                                stage,
                            ))
                    self.d.apply_result_state(state, "codex", result.next_state)
                    return result

                def provider_response(request, *_args, **_kwargs):
                    authorization = request.get_header("Authorization") or ""
                    home = next(
                        (
                            candidate for candidate in home_ids
                            if authorization.endswith("access-%s" % Path(candidate).name)
                        ),
                        None,
                    )
                    check(home is not None, "I-synthetic-provider-home", authorization)
                    mode = response_modes.get(home, "headroom")
                    if mode == "http-429":
                        raise urllib.error.HTTPError(
                            self.d.CODEX_USAGE_URL, 429, "synthetic", {}, io.BytesIO(),
                        )
                    exhausted = mode == "exhausted"
                    return Response({"rate_limit": {
                        "allowed": not exhausted,
                        "primary_window": {
                            "used_percent": 100.0 if exhausted else 0.0,
                            "limit_window_seconds": 604800,
                            "reset_at": clock.wall + 3_600.0,
                        },
                    }})

                real_provider_call = self.d.provider_call

                def tracked_provider_call(*args, **kwargs):
                    key = args[1]
                    account_id = key.slot
                    provider_invocations.append(account_id)
                    latched = isinstance(
                        state["providers"]["codex"]["exhausted"].get(account_id),
                        dict,
                    )
                    at = (kwargs.get("clock") or clock).now_wall()
                    try:
                        result = real_provider_call(*args, **kwargs)
                    except BaseException:
                        provider_attempts[account_id].append(at)
                        if latched:
                            latched_attempts[account_id].append(at)
                        raise
                    if result.attempted:
                        provider_attempts[account_id].append(at)
                    if result.attempted and latched:
                        latched_attempts[account_id].append(at)
                    return result

                with patch.object(
                    self.d.urllib.request, "urlopen", side_effect=provider_response,
                ), patch.object(
                    self.d, "provider_call", side_effect=tracked_provider_call,
                ):
                    for tick in range(30):
                        operation = (
                            required[tick] if tick < len(required)
                            else rng.choice((
                                "headroom", "missing-token",
                                "restart-merge",
                            ))
                        )
                        response_modes = {home: "headroom" for home in home_ids}
                        selected = home_ids[rng.randrange(len(home_ids))]
                        if operation == "exhausted":
                            selected = home_ids[0]
                            last_latched_home = selected
                            response_modes[selected] = "exhausted"
                        elif operation == "cached-exhausted":
                            selected = last_latched_home or selected
                            response_modes[selected] = "exhausted"
                        elif operation == "headroom":
                            selected = last_latched_home or selected
                        elif operation == "control-rotate":
                            selected = active
                            last_latched_home = selected
                            response_modes[selected] = "exhausted"
                        elif operation in ("restart-merge", "backward-clock"):
                            selected = last_latched_home or selected
                            if selected in response_modes:
                                response_modes[selected] = "exhausted"
                        elif operation == "backoff":
                            selected = last_latched_home or selected
                            response_modes[selected] = "http-429"
                        elif operation == "deferred":
                            selected = last_latched_home or selected

                        jump = 0.0
                        if operation == "backward-clock":
                            jump = float(rng.randrange(1, 900))
                            clock.jump_wall(-jump)

                        attempt_start = {
                            home: len(attempts)
                            for home, attempts in provider_attempts.items()
                        }
                        cached_event_count = expected_events.get(selected, 0)
                        trace.append({
                            "tick": tick,
                            "operation": operation,
                            "home": selected,
                            "wall": clock.wall,
                            "mono": clock.mono,
                            "seed_case": (
                                "legacy-generationless-latch"
                                if tick == 0 else None
                            ),
                        })
                        collection_homes = [home_ids[0]]
                        if tick == 0:
                            collection_homes = list(home_ids) + [legacy_home]
                        if operation == "missing-token":
                            collection_homes.append(missing_home)
                        snapshot = self.d.collect_codex(
                            {"homes": collection_homes, "planGuard": False},
                            state, clock.wall, log, runtime_config=runtime_config,
                            phase_ready=operation in (
                                "exhausted", "control-rotate", "headroom", "backoff",
                            ),
                            bootstrap_empty_cache=tick == 0,
                            clock=clock,
                        )
                        for account_id in collection_homes:
                            attempted_now = (
                                len(provider_attempts[account_id])
                                > attempt_start[account_id]
                            )
                            if (
                                attempted_now
                                and response_modes.get(account_id) == "exhausted"
                            ):
                                expected_events[account_id] += 1
                        apply_cycle(snapshot, "collector")
                        trace[-1]["after_collect_generation"] = (
                            self.d._codex_generation_high_water(state, selected)
                        )
                        trace[-1]["snapshot_probe_generation"] = next((
                            account.probe_generation
                            for account in snapshot.accounts
                            if account.account_id == selected
                        ), None)
                        trace[-1]["snapshot_observed_at"] = next((
                            account.observed_at
                            for account in snapshot.accounts
                            if account.account_id == selected
                        ), None)
                        if tick == 0:
                            control_target_evidence = next(
                                (
                                    account for account in snapshot.accounts
                                    if account.account_id == home_ids[1]
                                ),
                                None,
                            )

                        if operation == "control-rotate":
                            reported = active
                            before_control_generation = (
                                self.d._codex_generation_high_water(state, reported)
                            )
                            control_snapshot = snapshot
                            if control_target_evidence is not None:
                                control_snapshot = self.d.dataclasses.replace(
                                    snapshot,
                                    accounts=snapshot.accounts + (
                                        control_target_evidence,
                                    ),
                                )
                            state["snapshots"]["codex"] = self.d.snapshot_json(
                                control_snapshot,
                            )
                            self.d.atomic_write(
                                self.d.STATE_PATH, json.dumps(state, sort_keys=True),
                            )
                            with patch.object(self.d.time, "time", return_value=clock.wall):
                                code, stdout, stderr = self.run_main(
                                    "codex-rotate", "--exhausted", reported,
                                )
                            check(
                                code == 0 and stdout.strip() in set(home_ids)
                                and stdout.strip() != active and not stderr,
                                "I-real-control-codex-rotate",
                                "control=%r/%r/%r" % (code, stdout, stderr),
                            )
                            state = self.d.merge_state(self.d.load_json(
                                self.d.STATE_PATH, {},
                            ))
                            expected_events[reported] += 1
                            check(
                                self.d._codex_generation_high_water(state, reported)
                                == before_control_generation + 1,
                                "I-control-is-exactly-one-latch-event",
                                "home=%s before=%s after=%s" % (
                                    reported, before_control_generation,
                                    self.d._codex_generation_high_water(
                                        state, reported,
                                    ),
                                ),
                            )
                            active = stdout.strip()
                        else:
                            state["snapshots"]["codex"] = self.d.snapshot_json(snapshot)

                        if operation == "restart-merge":
                            restarted = self.d.merge_state(json.loads(json.dumps(state)))
                            merge_generation = (
                                self.d._codex_generation_high_water(
                                    restarted, selected,
                                ) + 1
                            )
                            concurrent = self.d.default_state()
                            concurrent["codexGenerations"][selected] = merge_generation
                            concurrent["providers"]["codex"]["exhausted"][selected] = {
                                "observedAt": clock.wall,
                                "reason": "usage-limit",
                                "generation": merge_generation,
                            }
                            self.d.merge_control_owned_state(
                                restarted, concurrent,
                            )
                            expected_events[selected] += 1
                            state = restarted

                        if operation == "backward-clock":
                            trace[-1]["backward_wall_jump"] = jump

                        # (a) Durable generations are one-per-distinct-latch,
                        # including the intentional cached exhausted replay.
                        durable = self.d.merge_state(json.loads(json.dumps(state)))
                        for account_id in all_homes:
                            observed = self.d._codex_generation_high_water(
                                durable, account_id,
                            )
                            expected = (
                                baseline_generations[account_id]
                                + expected_events[account_id]
                            )
                            check(
                                observed >= prior_durable[account_id]
                                and observed == expected,
                                "I-generation-monotonic-one-per-distinct-latch",
                                "home=%s expected=%s actual=%s prior=%s" % (
                                    account_id, expected, observed,
                                    prior_durable[account_id],
                                ),
                            )
                            prior_durable[account_id] = observed
                        if operation == "cached-exhausted" and tick == 2:
                            repeated = provider_attempts[selected][attempt_start[selected]:]
                            check(
                                not repeated
                                and expected_events[selected] == cached_event_count,
                                "I-cached-exhausted-is-not-a-new-latch-event",
                                "home=%s attempts=%r events=%s/%s" % (
                                    selected, repeated, cached_event_count,
                                    expected_events[selected],
                                ),
                            )

                        if tick == 0:
                            check(
                                state["probeLedger"]["codex"][legacy_home].get(
                                    "direct_admission_generation"
                                ) == 0,
                                "I-legacy-exhausted-cache-keeps-pre-event-provenance",
                                "home=%s entry=%r" % (
                                    legacy_home,
                                    state["probeLedger"]["codex"][legacy_home],
                                ),
                            )

                        # (b) A cleared latch always has fresh successful
                        # evidence admitted at or after its latch generation.
                        for account_id, generation, evidence, stage in clearances:
                            check(
                                evidence is not None
                                and evidence.probe_succeeded_at is not None
                                and evidence.probe_generation is not None
                                and evidence.probe_generation >= generation,
                                "I-clear-needs-current-successful-admission",
                                "home=%s generation=%s evidence=%r stage=%s" % (
                                    account_id, generation, evidence, stage,
                                ),
                            )
                        clearances[:] = []

                        # (c) A backward wall jump cannot spend a latched
                        # home's 900-second interval early.
                        for account_id, attempts in latched_attempts.items():
                            check(
                                all(
                                    current - previous >= 900.0
                                    for previous, current in zip(attempts, attempts[1:])
                                ),
                                "I-latched-probes-are-900-wall-seconds-apart",
                                "home=%s attempts=%r" % (account_id, attempts),
                            )

                        # (d) A restart/merge never leaves an active latch
                        # ahead of its durable Codex high-water mark.
                        for account_id, latch in durable["providers"]["codex"]["exhausted"].items():
                            check(
                                durable["codexGenerations"].get(account_id, 0)
                                >= self.d.codex_latch_generation(latch),
                                "I-merged-generation-covers-active-latch",
                                "home=%s latch=%r durable=%r" % (
                                    account_id, latch,
                                    durable["codexGenerations"].get(account_id),
                                ),
                            )

                        # (e) Counter/log proof is exact; refresh-only auth
                        # failures never reach admission or deferred accounting.
                        lines = (
                            log.path.read_text(encoding="utf-8").splitlines()
                            if log.path.exists() else []
                        )
                        probe_lines = [
                            line for line in lines
                            if "Codex latched-home probe home=" in line
                        ]
                        deferred_lines = [
                            line for line in lines
                            if "Codex latched-home deferred home=" in line
                        ]
                        attempted_latched = sum(
                            len(attempts) for attempts in latched_attempts.values()
                        )
                        counters = durable["operationalCounters"]
                        check(
                            counters["codex_probe_latched_homes"] == attempted_latched
                            and attempted_latched == len(probe_lines)
                            and counters["codex_latched_home_deferred"] == len(deferred_lines)
                            and missing_home not in provider_invocations
                            and not any("home=%s" % missing_home in line for line in deferred_lines),
                            "I-latched-probe-and-deferred-counter-log-proof",
                            "attempted=%s probes=%s deferred=%s/%s missing_calls=%s" % (
                                attempted_latched, len(probe_lines),
                                counters["codex_latched_home_deferred"],
                                len(deferred_lines),
                                provider_invocations.count(missing_home),
                            ),
                        )

                        if tick in (0, 1):
                            clock.advance(60.0)
                        elif tick in (2, 3, 4, 5):
                            clock.advance(901.0 + jump)
                        else:
                            # The post-jump advance leaves the next actual
                            # attempt at least 900 wall seconds from this one.
                            clock.advance(60.0 + jump)

        print(
            "FOLD58_FIX5_PROPERTY seeds=%d ticks=30 runtime_seconds=%.3f"
            % (stop_seed - first_seed, time.monotonic() - started)
        )

    def test_fold58_fix5_seeded_freshness_generation_part_1(self):
        self._assert_fold58_fix5_seed_range(58_500, 58_600)

    def test_fold58_fix5_seeded_freshness_generation_part_2(self):
        self._assert_fold58_fix5_seed_range(58_600, 58_700)

    def test_fold58_fix5_seeded_freshness_generation_part_3(self):
        self._assert_fold58_fix5_seed_range(58_700, 58_800)

    def test_fold58_fix5_seeded_freshness_generation_part_4(self):
        self._assert_fold58_fix5_seed_range(58_800, 58_900)

    def test_fold58_fix5_seeded_freshness_generation_part_5(self):
        self._assert_fold58_fix5_seed_range(58_900, 59_000)


class LinuxProbeEpisodeTests(SubswitchdTestCase):
    def test_usage_and_plan_share_one_direct_probe_episode(self):
        now = 10_000.0
        homes = []
        for name in ("claude-1", "claude-2"):
            home = Path(self.tempdir.name) / name
            home.mkdir(mode=0o700)
            credential = home / ".credentials.json"
            credential.write_text(json.dumps({
                "claudeAiOauth": {"accessToken": "token"}
            }))
            os.chmod(credential, 0o600)
            homes.append(home)
        payload = {
            "activeAccountNumber": 1,
            "accounts": [{
                "number": 2,
                "email": "two@example.test",
                "organizationUuid": "org-two",
                "usageStatus": "unavailable",
                "usageAgeSeconds": 901,
            }],
        }
        state = self.daemon.default_state()
        state["claudeTelemetry"] = {"at": now, "payload": payload}
        runtime = {
            "host": {"role": "server"},
            "probing": {"directMinIntervalSeconds": 900},
        }
        clock = FakeSchedulerClock(now, now, "boot-a")
        endpoints = []

        def fake_urlopen(request, timeout=None):
            del timeout
            if request.full_url.endswith("/usage"):
                endpoints.append("usage")
                return Response({
                    "five_hour": {
                        "utilization": 34.0,
                        "resets_at": "2099-01-01T00:00:00Z",
                    },
                    "seven_day": {
                        "utilization": 20.0,
                        "resets_at": "2099-01-08T00:00:00Z",
                    },
                })
            endpoints.append("plan")
            return Response({
                "account": {"has_claude_max": True, "email": "two@example.test", "organizationUuid": "org-two"},
                "organization": {"rate_limit_tier": "max"},
            })

        config = {
            "homes": [str(home) for home in homes],
            "directFallback": True,
            "planGuard": True,
        }
        with patch.object(
            self.daemon.urllib.request, "urlopen", side_effect=fake_urlopen
        ):
            first = self.daemon.collect_claude(
                config, now, self.log, state, telemetry=False,
                runtime_config=runtime, probe_slots=("2",), clock=clock,
            )
            entry_after_plan = state["probeLedger"]["claude"]["2"]
            self.assertEqual("direct", entry_after_plan["source"])
            self.assertEqual("success", entry_after_plan["direct_reason"])
            self.assertIn("observed_at", entry_after_plan)
            self.assertTrue(entry_after_plan["windows"])
            clock.advance(60.0)
            second = self.daemon.collect_claude(
                config, now + 60.0, self.log, state, telemetry=False,
                runtime_config=runtime, probe_slots=("2",), clock=clock,
            )

        self.assertEqual(["plan", "usage"], endpoints)
        self.assertEqual(1, state["probeCounters"]["probes_direct"])
        self.assertEqual(1, state["probeCounters"]["probes_skipped_budget"])
        self.assertEqual(
            ["identity", "direct"],
            state["probeLedger"]["claude"]["2"]["episode_kinds"],
        )
        self.assertEqual(34.0, first.accounts[0].windows[0].used_percent)
        self.assertEqual(34.0, second.accounts[0].windows[0].used_percent)
        entry = state["probeLedger"]["claude"]["2"]
        self.assertEqual("direct", entry["source"])
        self.assertEqual("success", entry["direct_reason"])
        self.assertIn("observed_at", entry)
        self.assertTrue(entry["windows"])


class ClaudeProbeSchedulingTests(SubswitchdTestCase):
    """Inc-2 contracts for the durable, phase-staggered direct-probe lane."""

    DIRECT = {
        "probing": {
            "directMinIntervalSeconds": 900,
            "http429BackoffSeconds": 3600,
        },
        "staleMaxSeconds": 900,
    }

    def _direct_config_with_tokens(self, count):
        homes = []
        for slot in range(1, count + 1):
            home = Path(self.tempdir.name) / ("due-home-%d" % slot)
            home.mkdir(mode=0o700)
            credential = home / ".credentials.json"
            credential.write_text(json.dumps({"claudeAiOauth": {
                "accessToken": "fixture-token-%d" % slot,
            }}))
            credential.chmod(0o600)
            homes.append(str(home))
        return {**self.DIRECT, "claude": {"homes": homes}}

    @staticmethod
    def _allowed_and_reason(budget):
        if isinstance(budget, tuple):
            return bool(budget[0]), str(budget[1])
        return bool(budget.allowed), str(budget.reason)

    def test_mac_phase_is_thirty_seconds_and_server_is_zero(self):
        """The two hosts must not enter the shared usage endpoint together."""
        mac = {"host": {"role": "mac"}}
        server = {"host": {"role": "server"}}
        self.assertEqual("mac", self.daemon.host_role(mac))
        self.assertEqual("server", self.daemon.host_role(server))
        self.assertEqual(30.0, self.daemon.probe_phase_seconds(mac, 60.0))
        self.assertEqual(0.0, self.daemon.probe_phase_seconds(server, 60.0))

        # Start on an exact server boundary. A scheduler must wait 30 seconds
        # before the Mac's initial tick, then preserve its own 60s cadence;
        # returning zero here would immediately collide with the server.
        self.assertEqual(0.0, self.daemon.next_poll_delay(960.0, 60.0, 0.0))
        self.assertEqual(30.0, self.daemon.next_poll_delay(960.0, 60.0, 30.0))
        self.assertEqual(0.0, self.daemon.next_poll_delay(990.0, 60.0, 30.0))

        with patch.object(self.daemon.sys, "platform", "darwin"):
            self.assertEqual("mac", self.daemon.host_role({}))
        with patch.object(self.daemon.sys, "platform", "linux"):
            self.assertEqual("server", self.daemon.host_role({}))

    def test_short_poll_is_clamped_warned_and_keeps_mac_at_thirty_seconds(self):
        mac = {"host": {"role": "mac"}, "pollSeconds": 20}
        period = self.daemon.normalized_poll_seconds(mac, self.log)
        self.assertEqual(60.0, period)
        self.assertEqual(30.0, self.daemon.probe_phase_seconds(mac, period))
        self.assertEqual(30.0, self.daemon.next_poll_delay(960.0, period, 30.0))
        self.assertIn(
            "pollSeconds 20.0 is below 60; clamping to 60s",
            (self.config_root / "test.log").read_text(),
        )

    def test_real_loop_initial_stagger_uses_injected_clock(self):
        clock = FakeSchedulerClock(960.0, 100.0, "boot-a")
        config = {
            "host": {"role": "mac"},
            "pollSeconds": 60,
            "notify": False,
            "claude": {"enabled": False},
            "codex": {"enabled": False},
        }
        ticks = []

        def fake_tick(*args, **kwargs):
            ticks.append((clock.now_wall(), clock.now_mono(), kwargs.get("clock")))
            self.daemon.STOP_REQUESTED = True
            return {"at": "fake", "enforce": False, "decisions": []}

        def advance_sleep(seconds):
            clock.advance(seconds)

        self.daemon.STOP_REQUESTED = False
        with patch.object(self.daemon, "ensure_config", return_value=config), patch.object(
            self.daemon, "tick", side_effect=fake_tick
        ), patch.object(self.daemon.signal, "signal"), patch.object(
            self.daemon.time, "sleep", side_effect=advance_sleep
        ):
            result = self.daemon.main([], clock=clock)

        self.assertEqual(0, result)
        self.assertEqual([(990.0, 130.0, clock)], ticks)

    def test_first_tick_bootstraps_ledger_due_claude_slots_active_first(self):
        now = 1_001.0  # Deliberately outside the server's normal probe phase.
        homes = []
        for slot in (1, 2, 3):
            home = Path(self.tempdir.name) / ("claude-%s" % slot)
            home.mkdir(mode=0o700)
            credential = home / ".credentials.json"
            credential.write_text(json.dumps({
                "email": "%s@example.test" % slot,
                "claudeAiOauth": {"accessToken": "token-%s" % slot},
            }))
            os.chmod(credential, 0o600)
            homes.append(home)
        payload = {
            "activeAccountNumber": 2,
            "accounts": [
                {
                    "number": 1, "email": "1@example.test",
                    "usageStatus": "ok", "usageAgeSeconds": 1_100,
                    "usage": {"fiveHour": {"pct": 10}},
                },
                {
                    "number": 3, "email": "3@example.test",
                    "usageStatus": "ok", "usageAgeSeconds": 1_200,
                    "usage": {"fiveHour": {"pct": 10}},
                },
                {
                    "number": 2, "email": "2@example.test",
                    "usageStatus": "unknown", "usageAgeSeconds": None,
                },
            ],
        }
        config = {
            "enforce": False,
            "notify": False,
            "pollSeconds": 60,
            "host": {"role": "server"},
            "alerts": {"rawClaudeProcesses": False},
            "dailyProof": {"enabled": False},
            "claude": {
                "enabled": True,
                "homes": [str(home) for home in homes],
                "directFallback": True,
                "identityGuard": False,
                "planGuard": False,
                "staleRefreshSeconds": 600,
                "staleMaxSeconds": 900,
            },
            "codex": {"enabled": False},
            "probing": {
                "directMinIntervalSeconds": 900,
                "http429BackoffSeconds": 3600,
            },
        }
        usage_order = []

        def fake_urlopen(request, timeout=None):
            del timeout
            slot = request.get_header("Authorization").rsplit("token-", 1)[-1]
            if request.full_url.endswith("/profile"):
                return Response({"account": {"email": "%s@example.test" % slot}})
            usage_order.append(slot)
            return Response({
                "five_hour": {
                    "utilization": 10.0,
                    "resets_at": "2099-01-01T00:00:00Z",
                },
                "seven_day": {
                    "utilization": 20.0,
                    "resets_at": "2099-01-08T00:00:00Z",
                },
            })

        state = self.daemon.default_state()
        clock = FakeSchedulerClock(now, now, "bootstrap")
        with patch.object(self.daemon, "_DAEMON_PROCESS_TICKED", False), patch.object(
            self.daemon, "scan_claude_panes", return_value=[]
        ), patch.object(
            self.daemon, "_run_claude_roster",
            return_value=(0, json.dumps(payload), ""),
        ), patch.object(
            self.daemon.urllib.request, "urlopen", side_effect=fake_urlopen
        ):
            self.daemon.tick(
                config, state, False, self.log, clock=clock,
                inventory_source=self.inventory_source,
            )

        self.assertEqual(["2", "1", "3"], usage_order)
        self.assertEqual(3, state["probeCounters"]["probes_direct"])

    def test_steady_state_prioritizes_active_then_rotates_due_peers(self):
        now = 1_800.0
        direct_config = self._direct_config_with_tokens(3)
        payload = {
            "activeAccountNumber": 2,
            "accounts": [
                {"number": 1, "email": "1@example.test", "usageStatus": "ok",
                 "usageAgeSeconds": 1_200},
                {"number": 3, "email": "3@example.test", "usageStatus": "ok",
                 "usageAgeSeconds": 1_300},
                {"number": 2, "email": "2@example.test", "usageStatus": "ok",
                 "usageAgeSeconds": 1_100},
            ],
        }
        state = self.daemon.default_state()
        state["claudeTelemetry"] = {"at": now, "payload": payload}
        clock = FakeSchedulerClock(now, now, "steady")
        # Begin with staggered per-slot episodes from the preceding rotation.
        for at, slot in ((900.0, "2"), (1_020.0, "3"), (1_140.0, "1")):
            clock.wall = clock.mono = at
            self.daemon.provider_call(
                state, self.daemon._provider_key("claude", slot), "direct",
                at, self.DIRECT, self.log, lambda: b"ok", clock=clock,
            )
            self.daemon.record_direct_probe(
                state, self.daemon._provider_key("claude", slot), at,
                self.DIRECT, "success", windows=(
                    self.daemon.Window("fiveHour", 10.0, self.daemon.WindowKind.FIVE_HOUR),
                ), clock=clock,
            )

        expected = [
            (1_799.0, "telemetry", ()),
            (1_800.0, "direct", ("2",)),
            (1_920.0, "direct", ("3",)),
            (2_040.0, "direct", ("1",)),
            (2_699.0, "telemetry", ()),
            (2_700.0, "telemetry", ()),
        ]
        for at, expected_mode, expected_slots in expected:
            with self.subTest(at=at):
                clock.wall = clock.mono = at
                mode, due = self.daemon.claude_collection_mode(
                    direct_config, state, at, clock=clock,
                )
                self.assertEqual((expected_mode, expected_slots), (mode, due))
                for slot in due:
                    self.daemon.provider_call(
                        state, self.daemon._provider_key("claude", slot),
                        "direct", at, self.DIRECT, self.log, lambda: b"ok",
                        clock=clock,
                    )
                    self.daemon.record_direct_probe(
                        state, self.daemon._provider_key("claude", slot), at,
                        self.DIRECT, "success", windows=(
                            self.daemon.Window(
                                "fiveHour", 10.0,
                                self.daemon.WindowKind.FIVE_HOUR,
                            ),
                        ), clock=clock,
                    )

    def test_aged_roster_refreshes_before_continuously_due_direct_slots(self):
        """An old cache cannot let missing reserve observations starve roster discovery."""

        direct_config = self._direct_config_with_tokens(4)
        for slot in (2, 3):
            (Path(direct_config["claude"]["homes"][slot - 1]) / ".credentials.json").unlink()
        state = self.daemon.default_state()
        state["claudeTelemetry"] = {"at": 841.0, "payload": {
            "activeAccountNumber": 1,
            "accounts": [
                {"number": 1, "usageStatus": "missing"},
                {"number": 2, "usageStatus": "missing"},
                {"number": 3, "usageStatus": "missing"},
                {"number": 4, "usageStatus": "missing"},
            ],
        }}
        clock = FakeSchedulerClock(1_740.0, 1_740.0, "aged-roster")

        # Neither slot has a direct observation, so both remain due across
        # ticks. Before the roster's own cadence expires, the direct lane is
        # still selected and its ordinary budget is merely previewed.
        self.assertEqual(
            ("direct", ("1", "4")),
            self.daemon.claude_collection_mode(direct_config, state, 1_740.0, clock=clock),
        )
        ledger_before_refresh = json.dumps(state["probeLedger"]["claude"], sort_keys=True)

        # At the existing direct interval, refresh the cache-only roster first;
        # do not make a direct reservation or combine both passes.
        clock.wall = clock.mono = 1_800.0
        self.assertEqual(
            ("telemetry", ()),
            self.daemon.claude_collection_mode(direct_config, state, 1_800.0, clock=clock),
        )
        self.assertEqual(
            ledger_before_refresh,
            json.dumps(state["probeLedger"]["claude"], sort_keys=True),
        )
        self.assertEqual(0, state["probeCounters"]["probes_direct"])

    def test_atomic_reservation_denies_a_concurrent_second_process(self):
        first_state = self.daemon.default_state()
        second_state = self.daemon.default_state()
        clock = FakeSchedulerClock(1000.0)
        first = self.daemon.direct_probe_budget(
            first_state, self.daemon._provider_key("claude", "1"),
            1000.0, self.DIRECT, self.log, clock=clock
        )
        second = self.daemon.direct_probe_budget(
            second_state, self.daemon._provider_key("claude", "1"),
            1000.0, self.DIRECT, self.log, clock=clock
        )
        self.assertTrue(self._allowed_and_reason(first)[0])
        self.assertEqual((False, "interval"), self._allowed_and_reason(second))
        persisted = self.daemon.load_json(self.daemon.STATE_PATH, {})
        self.assertEqual(1000.0, persisted["probeLedger"]["claude"]["1"]["last_direct_probe_at"])
        self.assertEqual(1, persisted["probeCounters"]["probes_direct"])
        self.assertEqual(1, persisted["probeCounters"]["probes_skipped_budget"])

    def test_force_bypasses_budget_and_logs_explicitly(self):
        state = self.daemon.default_state()
        self.daemon.direct_probe_budget(
            state, self.daemon._provider_key("claude", "1"),
            1000.0, self.DIRECT, self.log
        )
        forced = self.daemon.direct_probe_budget(
            state, self.daemon._provider_key("claude", "1"),
            1001.0, self.DIRECT, self.log, force=True
        )
        self.assertEqual((True, "forced"), self._allowed_and_reason(forced))
        self.assertIn(
            "FORCED direct probe bypass provider=claude slot=1",
            (self.config_root / "test.log").read_text(),
        )

    def test_probe_ledger_and_reservations_survive_restart(self):
        """A restart must retain both cached usage and a reserved 429 backoff."""
        state = self.daemon.default_state()
        self.assertIn("probeLedger", state)
        self.assertIn("probeCounters", state)
        windows = (
            self.daemon.Window("fiveHour", 34.0, self.daemon.WindowKind.FIVE_HOUR),
            self.daemon.Window("sevenDay", 20.0, self.daemon.WindowKind.WEEKLY),
        )
        clock = FakeSchedulerClock(1000.0, boot_id="first")
        self.daemon.record_direct_probe(
            state, self.daemon._provider_key("claude", "1"),
            1000.0, self.DIRECT, "success", windows=windows,
            clock=clock,
        )
        clock.advance(900.0)
        first_budget = self.daemon.direct_probe_budget(
            state, self.daemon._provider_key("claude", "1"),
            1900.0, self.DIRECT, self.log,
            force=False, reserve=True, clock=clock,
        )
        self.assertTrue(self._allowed_and_reason(first_budget)[0])
        self.daemon.record_direct_probe(
            state, self.daemon._provider_key("claude", "1"),
            1900.0, self.DIRECT, "http-429", windows=(),
            clock=clock,
        )

        restored = self.daemon.merge_state(json.loads(json.dumps(state)))
        self.assertEqual(state["probeLedger"], restored["probeLedger"])
        self.assertEqual(state["probeCounters"], restored["probeCounters"])
        entry = restored["probeLedger"]["claude"]["1"]
        self.assertEqual(1000.0, entry["observed_at"])
        self.assertEqual("http-429", entry["reason"])
        self.assertEqual(5500.0, entry["backoff_until_wall"])

        # The durable 429 hold lasts until 5500, even after restart and even
        # when the usage freshness window expires at 2920.
        restart_clock = FakeSchedulerClock(2919.0, boot_id="restart")
        budget = self.daemon.direct_probe_budget(
            restored, self.daemon._provider_key("claude", "1"),
            2919.0, self.DIRECT, self.log,
            force=False, reserve=True, clock=restart_clock,
        )
        allowed, reason = self._allowed_and_reason(budget)
        self.assertFalse(allowed)
        self.assertTrue(reason)
        self.assertEqual(1, restored["probeCounters"]["probes_skipped_budget"])
        self.assertEqual(1, restored["probeCounters"]["backoff_active"])

        restart_clock.wall = 2920.0
        after = self.daemon.direct_probe_budget(
            restored, self.daemon._provider_key("claude", "1"),
            2920.0, self.DIRECT, self.log,
            force=False, reserve=True, clock=restart_clock,
        )
        self.assertEqual((False, "backoff"), self._allowed_and_reason(after))
        restart_clock.wall = 5500.0
        released = self.daemon.direct_probe_budget(
            restored, self.daemon._provider_key("claude", "1"),
            5500.0, self.DIRECT, self.log,
            force=False, reserve=True, clock=restart_clock,
        )
        self.assertTrue(self._allowed_and_reason(released)[0])


class IncidentLifecycleTests(SubswitchdTestCase):
    NOW = 1_785_000_000.0

    def _open(self, state, incident_class="auth-dead", now=None):
        return self.daemon.open_incident(
            state,
            provider="claude",
            subject="slot-2",
            kind="account-unusable",
            incident_class=incident_class,
            detail="credential rejected",
            operator_command="bin/claude-relogin.sh account@example.com",
            reset_at=self.NOW + 3600,
            now=self.NOW if now is None else now,
            log=self.log,
            hostname="mac-test",
        )

    def test_open_once_resolve_once_and_no_six_hour_repeat(self):
        state = self.daemon.default_state()
        with self.capture_alert_deliveries() as (messages, _):
            self._open(state)
            state = self.daemon.merge_state(json.loads(json.dumps(state)))
            for hours in (6, 12, 18):
                self._open(state, now=self.NOW + hours * 3600)
            self.assertEqual(1, len(messages))
            self.daemon.resolve_incident(
                state, "claude", "slot-2", "account-unusable",
                self.NOW + 19 * 3600, self.log, hostname="mac-test",
            )
            self.daemon.resolve_incident(
                state, "claude", "slot-2", "account-unusable",
                self.NOW + 20 * 3600, self.log, hostname="mac-test",
            )
        self.assertEqual(2, len(messages))
        self.assertIn("event=OPEN", messages[0])
        self.assertIn("event=RESOLVE", messages[1])

    def test_claude_unusable_fleet_notify_false_disables_incident(self):
        state = self.daemon.default_state()
        snapshot = self.daemon.ProviderSnapshot("claude", "", tuple())

        with self.capture_alert_deliveries() as (messages, _commands):
            self.daemon.scan_unusable_claude_fleet(
                {
                    "invisibleThresholdSeconds": 0,
                    "unusableFleetNotify": False,
                },
                state,
                snapshot,
                4000.0,
                self.log,
                notifications_enabled=True,
            )

        self.assertEqual([], messages)
        self.assertEqual({}, state["claudeFleetUnusable"])
        self.assertNotIn(
            self.daemon.incident_id("claude", "fleet", "fleet-unusable"),
            state["incidents"],
        )

    def test_class_change_realerts_without_changing_incident_id(self):
        state = self.daemon.default_state()
        with self.capture_alert_deliveries() as (messages, _):
            first = self._open(state, "auth-dead")
            second = self._open(state, "walled", self.NOW + 60)
        self.assertEqual(first, second)
        self.assertEqual(2, len(messages))
        self.assertIn("class=walled", messages[1])

    def test_alert_text_has_exact_command_host_and_known_reset(self):
        state = self.daemon.default_state()
        with self.capture_alert_deliveries() as (messages, _):
            self._open(state)
        self.assertEqual(1, len(messages))
        text = messages[0]
        self.assertIn("cmd=bin/claude-relogin.sh account@example.com", text)
        self.assertIn("host=mac-test", text)
        self.assertIn("reset=", text)
        self.assertNotIn("reset=n/a", text)

    def test_successful_delivery_is_persisted_before_next_tick_and_restart_dedupes(self):
        state = self.daemon.default_state()
        with self.capture_alert_deliveries() as (messages, _):
            self._open(state)
            persisted = self.daemon.merge_state(
                self.daemon.load_json(self.daemon.STATE_PATH, {})
            )
            incident = next(iter(persisted["incidents"].values()))
            self.assertTrue(incident["openSent"])
            self.assertEqual(self.NOW, incident["notifiedAt"])
            self._open(persisted, now=self.NOW + 60)
        self.assertEqual(1, len(messages))
        self.assertIn("event=OPEN", messages[0])

    def test_successful_resolve_is_persisted_immediately(self):
        state = self.daemon.default_state()
        with self.capture_alert_deliveries() as (messages, _):
            self._open(state)
            self.daemon.resolve_incident(
                state, "claude", "slot-2", "account-unusable",
                self.NOW + 60, self.log, hostname="mac-test",
            )
        self.assertEqual(2, len(messages))
        self.assertIn("event=OPEN", messages[0])
        self.assertIn("event=RESOLVE", messages[1])
        persisted = self.daemon.merge_state(
            self.daemon.load_json(self.daemon.STATE_PATH, {})
        )
        incident = next(iter(persisted["incidents"].values()))
        self.assertEqual("resolved", incident["status"])
        self.assertTrue(incident["resolveSent"])

    def test_plan_alert_uses_stable_incident_lifecycle_and_exact_command(self):
        state = self.daemon.default_state()
        readings = [
            (self.daemon.PLAN_DOWNGRADED, {
                "chatgpt_subscription_active_until": "2026-09-10T00:00:00Z"
            }),
            (self.daemon.PLAN_USABLE, {}),
        ]
        with self.capture_alert_deliveries() as (messages, _):
            first = self.daemon._plan_gate(
                "codex|/h/one", "Codex /h/one", lambda: readings.pop(0),
                state, self.NOW, self.log, provider="codex", subject="/h/one",
                operator_command="bin/codex-relogin.sh /h/one",
            )
            state["planVerdicts"]["codex|/h/one"]["at"] = 0
            second = self.daemon._plan_gate(
                "codex|/h/one", "Codex /h/one", lambda: readings.pop(0),
                state, self.NOW + 4000, self.log, provider="codex", subject="/h/one",
                operator_command="bin/codex-relogin.sh /h/one",
            )
        self.assertEqual(self.daemon.PLAN_DOWNGRADED, first)
        self.assertEqual(self.daemon.PLAN_USABLE, second)
        self.assertEqual(2, len(messages))
        opened, resolved = messages
        self.assertIn("class=plan", opened)
        self.assertIn("cmd=bin/codex-relogin.sh /h/one", opened)
        self.assertNotIn("reset=n/a", opened)
        self.assertIn("event=RESOLVE", resolved)
        self.assertEqual(
            opened.split("incident=", 1)[1].split()[0],
            resolved.split("incident=", 1)[1].split()[0],
        )


class WallIncidentLifecycleTests(SubswitchdTestCase):
    def test_two_claude_uuids_on_same_home_share_one_wall_incident(self):
        state = self.d.default_state()
        hits = [
            {
                "pane": "%%%d" % index, "home": str(Path.home() / ".claude-4"),
                "accountId": "4", "sessionId": session_id,
                "sessionIdSource": "argv",
            }
            for index, session_id in enumerate((
                "123e4567-e89b-12d3-a456-426614174000",
                "123e4567-e89b-12d3-a456-426614174001",
            ), 1)
        ]
        with self.capture_alert_deliveries() as (messages, _):
            self.d.evaluate_wall_incidents(
                state, hits, [], self.NOW, self.log, True, hostname="linux-test"
            )

        self.assertEqual(1, len(messages))
        self.assertEqual(1, len(state["incidents"]))
        self.assertEqual(1, state["wallCounters"]["claude"]["detected"])
        self.assertEqual(
            {str(Path.home() / ".claude-4")},
            {entry["subject"] for entry in state["incidents"].values()},
        )

    NOW = 1_785_000_000.0

    def test_busy_pane_incident_stays_pending_even_after_pointer_lands(self):
        state = self.daemon.default_state()
        state["panes"]["%busy"] = {"pendingBusy": True}
        hit = {"pane": "%busy", "home": "/h/dead", "fingerprint": "wall"}
        with patch.object(self.daemon, "notify", return_value=True) as notified:
            self.daemon.evaluate_wall_incidents(
                state, [], [hit], 1000.0, self.log, True,
                codex_landed=True,
            )
        self.assertIn("cmd=auto-resume pending (busy)", notified.call_args.args[0])

    def test_raw_wall_uses_exact_forge_session_command_and_no_policy_notify(self):
        state = self.d.default_state()
        hit = {
            "pane": "%raw", "session": "raw-shell", "accountId": "2",
            "resetsAt": self.NOW + 3600,
        }
        decision = self.d.NotifyDecision(
            provider="claude", reason="hard limit reached",
            key="switch:2:3", message="generic hard-limit notification",
        )
        with self.capture_alert_deliveries() as (messages, _):
            self.d.deliver_policy_notification(
                decision, "claude", state, self.NOW, self.log, decision.message,
                notifications_enabled=True, wall_incident_owned=True,
            )
            self.d.evaluate_wall_incidents(
                state, [hit], [], self.NOW, self.log, True, hostname="linux-test",
                raw_sessions=["raw-shell"],
            )

        self.assertEqual(1, len(messages))
        self.assertIn("event=OPEN", messages[0])
        self.assertIn("slot=2", messages[0])
        self.assertIn("class=wall", messages[0])
        self.assertIn("cmd=forge-resume raw-shell", messages[0])
        self.assertIn("host=linux-test", messages[0])
        self.assertNotIn("generic hard-limit notification", messages[0])

    def test_wall_opens_once_across_restart_then_landed_resume_resolves_and_counts(self):
        state = self.d.default_state()
        hit = {"pane": "%wall", "home": "slot-2", "resetsAt": self.NOW + 3600}
        same_incident = {
            "pane": "%same-slot", "home": "slot-2", "resetsAt": self.NOW + 3600,
        }
        with self.capture_alert_deliveries() as (messages, _):
            self.d.evaluate_wall_incidents(
                state, [], [hit, same_incident], self.NOW, self.log, True,
                hostname="linux-test",
            )
            state = self.d.merge_state(json.loads(json.dumps(state)))
            self.d.evaluate_wall_incidents(
                state, [], [hit], self.NOW + 60, self.log, True, hostname="linux-test"
            )
            state["panes"]["%wall"] = {"lastResumeAt": self.NOW + 120}
            self.d.evaluate_wall_incidents(
                state, [], [hit], self.NOW + 120, self.log, True, hostname="linux-test",
                codex_landed=True,
            )
            self.d._reset_alert_budget()
            state["panes"]["%wall"] = {"lastResumeAt": self.NOW + 240}
            self.d.evaluate_wall_incidents(
                state, [], [hit], self.NOW + 240, self.log, True, hostname="linux-test"
            )
            self.d.evaluate_wall_incidents(
                state, [], [hit], self.NOW + 240, self.log, True, hostname="linux-test",
                codex_landed=True,
            )

        self.assertEqual(4, len(messages))
        self.assertIn("event=OPEN", messages[0])
        self.assertIn("cmd=auto-resume pending", messages[0])
        self.assertIn("event=RESOLVE", messages[1])
        self.assertEqual({"detected": 2, "resolved": 2}, state["wallCounters"]["codex"])
        iid = self.d.incident_id("codex", "slot-2", "wall")
        self.assertEqual("resolved", state["incidents"][iid]["status"])

    def test_real_tick_orders_wall_after_landed_switch_and_renders_real_counters(self):
        """The real tick, not a hand-wired notifier, owns the wall flow."""
        d = self.d
        state = d.default_state()
        snapshot = d.ProviderSnapshot("codex", "slot-a", (
            d.AccountSnapshot(
                "slot-a", (d.Window("weekly", 100, d.WindowKind.WEEKLY),),
                self.NOW, None, probe_succeeded_at=self.NOW, probe_allowed=True,
            ),
            d.AccountSnapshot(
                "slot-b", (d.Window("weekly", 10, d.WindowKind.WEEKLY),),
                self.NOW, None, probe_succeeded_at=self.NOW, probe_allowed=True,
            ),
        ))
        hit = {"pane": "%wall", "fingerprint": "wall", "sessionId": "pinned", "home": "slot-a"}
        config = {
            "enforce": True, "notify": True,
            "alerts": {"rawClaudeProcesses": True},
            "dailyProof": {"enabled": False},
            "claude": {"enabled": False},
            "codex": {"enabled": True, "homes": [], "configGuard": False,
                      "computerUseCanary": False,
                      "watcher": {"autoResume": True}},
        }

        def resumed(_hits, _target, _config, live_state, live_now, *_args, **_kwargs):
            live_state["panes"]["%wall"] = {"lastResumeAt": live_now}

        sequence = []
        real_raw = d.alert_raw_claude_processes
        real_walls = d.evaluate_wall_incidents
        real_proof = d.maybe_send_daily_proof

        def scanned(*_args, **_kwargs):
            sequence.append("watcher")
            return [hit]

        def collected(*_args, **_kwargs):
            sequence.append("collection")
            return snapshot

        active_home = {"value": "slot-a"}

        def switched(*_args, **_kwargs):
            sequence.append("execute")
            active_home["value"] = "slot-b"
            return True

        def raw(*args, **kwargs):
            sequence.append("raw-incident")
            return real_raw(*args, **kwargs)

        def walls(*args, **kwargs):
            sequence.append("wall-incident")
            return real_walls(*args, **kwargs)

        def proof(*args, **kwargs):
            sequence.append("daily-proof")
            return real_proof(*args, **kwargs)

        def phase(name):
            def record(*_args, **_kwargs):
                sequence.append(name)
            return record

        with self.capture_alert_deliveries() as (messages, _), \
             patch.object(d, "scan_codex_panes", side_effect=scanned), \
             patch.object(d, "guard_codex_identities", return_value={}), \
             patch.object(d, "codex_active_home", side_effect=lambda *_args, **_kwargs: active_home["value"]), \
             patch.object(d, "strict_codex_pointer", side_effect=lambda: active_home["value"]), \
             patch.object(d, "collect_codex", side_effect=collected), \
             patch.object(d, "scan_dead_codex_auth", side_effect=phase("account-incident")), \
             patch.object(d, "scan_unusable_codex_fleet", side_effect=phase("fleet-incident")), \
             patch.object(d, "scan_walled_codex_processes", side_effect=phase("process-incident")), \
             patch.object(d, "scan_unlanded_switches", side_effect=phase("unlanded-incident")), \
             patch.object(d, "execute_codex_switch", side_effect=switched), \
             patch.object(d, "atomic_pointer"), \
             patch.object(d, "resume_panes", side_effect=resumed), \
             patch.object(d, "measure_claude_session_hygiene", return_value={
                 "raw_claude_processes": 0, "unregistered_claude_panes": 0, "raw_sessions": [],
             }), \
             patch.object(d, "alert_raw_claude_processes", side_effect=raw), \
             patch.object(d, "evaluate_wall_incidents", side_effect=walls), \
             patch.object(d, "maybe_send_daily_proof", side_effect=proof):
            d.tick(
                config, state, False, self.log,
                clock=FakeSchedulerClock(self.NOW, mono=1.0),
                inventory_source=self.inventory_source,
            )

        self.assertEqual(
            [
                "watcher", "collection", "execute", "account-incident",
                "fleet-incident", "process-incident", "unlanded-incident",
                "raw-incident", "wall-incident", "daily-proof",
            ],
            sequence,
        )
        self.assertEqual(2, len(messages))
        self.assertIn("event=OPEN", messages[0])
        self.assertIn("cmd=auto-resume landed", messages[0])
        self.assertIn("event=RESOLVE", messages[1])
        proof = d.daily_proof_line(
            {}, state, {"codex": snapshot},
            {"raw_claude_processes": 0, "unregistered_claude_panes": 0},
            "codex", self.NOW, "2026-07-01", hostname="linux-test",
        )
        self.assertIn("w=1/1/inc3", proof)


class DailyProofTests(SubswitchdTestCase):
    TZ = ZoneInfo("America/Mexico_City")

    def _epoch(self, year, month, day, hour, minute=0, second=0):
        return datetime(year, month, day, hour, minute, second, tzinfo=self.TZ).timestamp()

    def _snapshots(self, now):
        window = self.daemon.Window("fiveHour", 10.0, self.daemon.WindowKind.FIVE_HOUR)
        return {
            "claude": self.daemon.ProviderSnapshot(
                "claude", "1", (
                    self.daemon.AccountSnapshot("1", (window,), now, None),
                    self.daemon.AccountSnapshot("2", tuple(), None, "dead"),
                )
            ),
            "codex": self.daemon.ProviderSnapshot(
                "codex", "/h/one", (
                    self.daemon.AccountSnapshot("/h/one", (window,), now, None),
                )
            ),
        }

    def test_emits_once_per_provider_at_nine_across_dst_edges(self):
        config = {
            "host": {"role": "server"},
            "dailyProof": {"enabled": True, "timezone": "America/Mexico_City", "hour": 9},
        }
        for year, month, day in ((2026, 3, 8), (2026, 11, 1)):
            state = self.daemon.default_state()
            before = self._epoch(year, month, day, 8, 59, 59)
            due = self._epoch(year, month, day, 9, 0, 0)
            metrics = {"raw_claude_processes": 0, "unregistered_claude_panes": 0}
            with self.capture_alert_deliveries() as (messages, _):
                self.daemon.maybe_send_daily_proof(
                    config, state, self._snapshots(before), metrics, before,
                    self.log, hostname="server-test",
                )
                self.assertEqual([], messages)
                self.daemon.maybe_send_daily_proof(
                    config, state, self._snapshots(due), metrics, due,
                    self.log, hostname="server-test",
                )
                self.assertEqual(2, len(messages))
                self.daemon.maybe_send_daily_proof(
                    config, state, self._snapshots(due + 3600), metrics, due + 3600,
                    self.log, hostname="server-test",
                )
                self.assertEqual(2, len(messages))
            self.assertTrue(all("proof=1" in message for message in messages))
            self.assertEqual(
                {"claude", "codex"},
                {message.split(" p=", 1)[1].split()[0] for message in messages},
            )

    def test_restart_does_not_duplicate_and_lines_are_parseable_and_bounded(self):
        now = self._epoch(2026, 11, 1, 9)
        config = {
            "host": {"role": "mac"},
            "dailyProof": {"enabled": True, "timezone": "America/Mexico_City", "hour": 9},
        }
        state = self.daemon.default_state()
        state["probeCounters"].update({
            "probes_direct": 7,
            "probes_skipped_budget": 11,
            "http_429_by_kind": {"direct": 2},
        })
        state["daemonRuntime"] = {"startedAt": now - 600, "starts": 3, "restarts": 2}
        self.daemon.record_operational_event(state, "switch", now - 60, "claude", "threshold")
        self.daemon.record_operational_event(state, "http_429", now - 30, "claude", "direct")
        metrics = {"raw_claude_processes": 2, "unregistered_claude_panes": 1}
        with self.capture_alert_deliveries() as (messages, _):
            self.daemon.maybe_send_daily_proof(
                config, state, self._snapshots(now), metrics, now,
                self.log, hostname="macbook-test",
            )
            # This reload is the crash boundary: maybe_send_daily_proof must
            # durably write each successful provider delivery before tick() has
            # a chance to perform its ordinary end-of-tick state write.
            restored = self.daemon.merge_state(
                self.daemon.load_json(self.daemon.STATE_PATH, {})
            )
            self.assertEqual(
                {"claude": ["2026-11-01"], "codex": ["2026-11-01"]},
                restored["dailyProof"]["delivered"],
            )
            self.daemon.maybe_send_daily_proof(
                config, restored, self._snapshots(now + 60), metrics, now + 60,
                self.log, hostname="macbook-test",
            )
        self.assertEqual(2, len(messages))
        for line in messages:
            self.assertLessEqual(len(line), 240)
            self.assertTrue(all("=" in field for field in line.split()))
            self.assertIn("sw24=", line)
            self.assertIn("h429=", line)
            self.assertIn("pd=7", line)
            self.assertIn("ps=11", line)
            self.assertIn("raw=2", line)
            self.assertIn("panes=1", line)
            self.assertIn("w=0/0/inc3", line)
            self.assertIn("s=", line)
            self.assertIn("role=mac", line)
            self.assertIn("d=600/2", line)

    def test_rollback_and_restart_never_repeat_or_backfill_daily_proofs(self):
        config = {
            "host": {"role": "server"},
            "dailyProof": {"enabled": True, "timezone": "America/Mexico_City", "hour": 9},
        }
        metrics = {"raw_claude_processes": 0, "unregistered_claude_panes": 0}
        sep_2 = self._epoch(2026, 9, 2, 9)
        sep_1 = self._epoch(2026, 9, 1, 9)
        state = self.daemon.default_state()
        with self.capture_alert_deliveries() as (messages, _):
            self.daemon.maybe_send_daily_proof(
                config, state, self._snapshots(sep_2), metrics, sep_2,
                self.log, hostname="server-test",
            )
            state = self.daemon.merge_state(
                self.daemon.load_json(self.daemon.STATE_PATH, {})
            )
            self.daemon.maybe_send_daily_proof(
                config, state, self._snapshots(sep_1), metrics, sep_1,
                self.log, hostname="server-test",
            )
            state = self.daemon.merge_state(
                self.daemon.load_json(self.daemon.STATE_PATH, {})
            )
            # The pre-existing Sep-2 keys on disk must win after a second
            # restart even though the wall clock has rolled forward again.
            self.daemon.maybe_send_daily_proof(
                config, state, self._snapshots(sep_2), metrics, sep_2,
                self.log, hostname="server-test",
            )
        self.assertEqual(2, len(messages))
        self.assertTrue(all("proof=1" in message for message in messages))
        self.assertEqual(
            {"claude": ["2026-09-02"], "codex": ["2026-09-02"]},
            state["dailyProof"]["delivered"],
        )
        self.assertEqual(
            {"claude": "2026-09-02", "codex": "2026-09-02"},
            state["dailyProof"]["highWater"],
        )

    def test_legacy_daily_proof_state_normalizes_and_first_tick_delivers(self):
        config = {
            "host": {"role": "server"},
            "dailyProof": {"enabled": True, "timezone": "America/Mexico_City", "hour": 9},
        }
        now = self._epoch(2026, 9, 2, 9)
        state = self.daemon.merge_state({"dailyProof": {"sent": {}}})
        self.assertEqual({}, state["dailyProof"]["delivered"])
        self.assertEqual({}, state["dailyProof"]["highWater"])
        with self.capture_alert_deliveries() as (messages, _):
            self.daemon.maybe_send_daily_proof(
                config, state, self._snapshots(now),
                {"raw_claude_processes": 0, "unregistered_claude_panes": 0}, now,
                self.log, hostname="server-test",
            )
        self.assertEqual(2, len(messages))
        self.assertTrue(all("proof=1" in message for message in messages))
        self.assertEqual(
            {"claude": ["2026-09-02"], "codex": ["2026-09-02"]},
            state["dailyProof"]["delivered"],
        )

    def test_restart_after_forward_jump_delivers_and_keeps_seven_day_history(self):
        config = {
            "host": {"role": "server"},
            "dailyProof": {"enabled": True, "timezone": "America/Mexico_City", "hour": 9},
        }
        metrics = {"raw_claude_processes": 0, "unregistered_claude_panes": 0}
        state = self.daemon.default_state()
        with self.capture_alert_deliveries() as (messages, _):
            first = self._epoch(2026, 9, 1, 9)
            self.daemon.maybe_send_daily_proof(
                config, state, self._snapshots(first), metrics, first,
                self.log, hostname="server-test",
            )
            state = self.daemon.merge_state(
                self.daemon.load_json(self.daemon.STATE_PATH, {})
            )
            jumped = self._epoch(2026, 9, 6, 9)
            self.daemon.maybe_send_daily_proof(
                config, state, self._snapshots(jumped), metrics, jumped,
                self.log, hostname="server-test",
            )
            for day in range(7, 15):
                now = self._epoch(2026, 9, day, 9)
                self.daemon.maybe_send_daily_proof(
                    config, state, self._snapshots(now), metrics, now,
                    self.log, hostname="server-test",
                )
        self.assertEqual(20, len(messages))
        self.assertTrue(all("proof=1" in message for message in messages))
        self.assertEqual(
            ["2026-09-%02d" % day for day in range(8, 15)],
            state["dailyProof"]["delivered"]["claude"],
        )
        self.assertEqual(
            ["2026-09-%02d" % day for day in range(8, 15)],
            state["dailyProof"]["delivered"]["codex"],
        )
        self.assertEqual(
            {"claude": "2026-09-14", "codex": "2026-09-14"},
            state["dailyProof"]["highWater"],
        )

    def test_worst_case_six_digit_proof_is_at_most_240_characters(self):
        now = self._epoch(2026, 9, 2, 9)
        state = self.daemon.default_state()
        state["probeCounters"].update({
            "probes_direct": 999999,
            "probes_skipped_budget": 999999,
            "http_429_by_kind": {"direct": 999999},
        })
        state["operationalCounters"]["ladder_entries"] = 999999
        state["daemonRuntime"] = {
            "startedAt": now - 999999, "starts": 1000000, "restarts": 999999,
        }
        state["wallCounters"] = {
            "claude": {"detected": 999999, "resolved": 999999}
        }
        def rolling(_state, _provider, event_type, _now, normalize=None):
            del _state, _provider, _now, normalize
            return {
                "switch": {"threshold": 999999},
                "http_429": {"direct": 999999},
                "alert_open": {"x": 999999},
                "alert_resolve": {"x": 999999},
            }[event_type]

        with patch.object(self.daemon, "_rolling_counts", side_effect=rolling), \
                patch.object(self.daemon, "_usable_slot_counts", return_value=(999999, 999999)):
            line = self.daemon.daily_proof_line(
                {"host": {"role": "server"}}, state, self._snapshots(now),
                {"raw_claude_processes": 999999, "unregistered_claude_panes": 999999},
                "claude", now, "2026-09-02",
                hostname="host-name-that-is-exactly-thirty-two-x",
            )
        self.assertLessEqual(len(line), 240, line)
        for expected in (
            "sw24=t:999999", "h429=d:999999", "a=999999/999999",
            "s=999999/999999", "w=999999/999999/inc3", "l=999999",
            "raw=999999", "panes=999999", "d=999999/999999",
        ):
            self.assertIn(expected, line)

    def test_wall_counters_from_inc3_are_used_when_present(self):
        now = self._epoch(2026, 9, 2, 9)
        state = self.daemon.default_state()
        state["wallCounters"] = {"claude": {"detected": 4, "resolved": 3}}
        line = self.daemon.daily_proof_line(
            {"host": {"role": "server"}}, state, self._snapshots(now),
            {"raw_claude_processes": 0, "unregistered_claude_panes": 0},
            "claude", now, "2026-09-02", hostname="server",
        )
        self.assertIn("w=4/3/inc3", line)

    def test_other_provider_wall_mapping_is_not_attributed_to_inc3(self):
        now = self._epoch(2026, 9, 2, 9)
        state = self.daemon.default_state()
        state["wallCounters"] = {"codex": {"detected": 4, "resolved": 3}}
        line = self.daemon.daily_proof_line(
            {"host": {"role": "server"}}, state, self._snapshots(now),
            {"raw_claude_processes": 0, "unregistered_claude_panes": 0},
            "claude", now, "2026-09-02", hostname="server",
        )
        self.assertIn("w=0/0/n/a", line)

    def test_unmocked_tick_schedule_survives_restarts_and_midnight(self):
        config = {
            "notify": True,
            "alerts": {"rawClaudeProcesses": False},
            "dailyProof": {"enabled": True, "timezone": "America/Mexico_City", "hour": 9},
            "claude": {"enabled": False},
            "codex": {"enabled": False},
        }
        moments = [
            self._epoch(2026, 9, 2, 8, 59), self._epoch(2026, 9, 2, 9, 0),
            self._epoch(2026, 9, 2, 9, 1), self._epoch(2026, 9, 2, 23, 59),
            self._epoch(2026, 9, 3, 0, 1), self._epoch(2026, 9, 3, 9, 0),
        ]
        state = self.daemon.default_state()
        with self.capture_alert_deliveries() as (messages, _):
            for moment in moments:
                self.daemon.tick(
                    config, state, True, self.log,
                    clock=FakeSchedulerClock(moment, mono=moment),
                    inventory_source=self.inventory_source,
                )
                state = self.daemon.merge_state(
                    self.daemon.load_json(self.daemon.STATE_PATH, {})
                )
        self.assertEqual(4, len(messages))
        self.assertTrue(all("proof=1" in message for message in messages))
        self.assertEqual({"claude": "2026-09-03", "codex": "2026-09-03"},
                         state["dailyProof"]["sent"])

    def test_mexico_city_is_fixed_utc_minus_six_all_year(self):
        for month in (1, 7, 11):
            local = datetime(2026, month, 1, 9, tzinfo=self.TZ)
            self.assertEqual(-6 * 3600, int(local.utcoffset().total_seconds()))

    def test_tick_proofs_are_outside_three_incident_alert_budget(self):
        now = self._epoch(2026, 9, 2, 9)
        config = {
            "notify": True,
            "alerts": {"rawClaudeProcesses": False},
            "dailyProof": {"enabled": True, "timezone": "America/Mexico_City", "hour": 9},
            "claude": {"enabled": False},
            "codex": {"enabled": False},
        }

        def spend_budget(*args, **kwargs):
            del args, kwargs
            for index in range(3):
                self.daemon.notify(
                    "incident-%d" % index, "incident-%d" % index,
                    state, now, self.log, whatsapp=True,
                )

        state = self.daemon.default_state()
        with self.capture_alert_deliveries() as (messages, _):
            with patch.object(
                self.daemon, "scan_unlanded_switches", side_effect=spend_budget
            ):
                self.daemon.tick(
                    config, state, True, self.log,
                    clock=FakeSchedulerClock(now, mono=123.0),
                    inventory_source=self.inventory_source,
                )
        self.assertEqual(5, len(messages))
        self.assertEqual(
            ["incident-0", "incident-1", "incident-2"], messages[:3]
        )
        self.assertTrue(all("proof=1" in message for message in messages[3:]))

    def test_tick_uses_the_injected_clock_and_existing_notify_path(self):
        now = self._epoch(2026, 9, 2, 9)
        clock = FakeSchedulerClock(now, mono=123.0)
        config = {
            "notify": False,
            "alerts": {"rawClaudeProcesses": False},
            "dailyProof": {"enabled": True, "timezone": "America/Mexico_City", "hour": 9},
            "claude": {"enabled": False},
            "codex": {"enabled": False},
        }
        state = self.daemon.default_state()
        with patch.object(self.daemon, "maybe_send_daily_proof") as proof:
            self.daemon.tick(
                config, state, True, self.log, clock=clock,
                inventory_source=self.inventory_source,
            )
        proof.assert_called_once()
        self.assertEqual(now, proof.call_args.args[4])

    def test_existing_configs_receive_enabled_runtime_defaults(self):
        self.daemon.CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        self.daemon.CONFIG_PATH.write_text("{}\n", encoding="utf-8")
        config = self.daemon.ensure_config()
        self.assertTrue(config["alerts"]["rawClaudeProcesses"])
        self.assertEqual(
            {"enabled": True, "timezone": "UTC", "hour": 9},
            config["dailyProof"],
        )
        self.assertEqual(
            [
                "Login expired · Please run /login",
                "Login reached its time limit · Please run /login",
                "Please run /login",
                "Goal cleared after an unrecoverable error (authentication failed)",
                "Claude Code can't use your Claude subscription",
                "Claude Code can’t use your Claude subscription",
                "Error during compaction: Claude Code can't use your Claude subscription",
                "Error during compaction: Claude Code can’t use your Claude subscription",
            ],
            config["claude"]["watcher"]["authDeadSignatures"],
        )
        self.assertEqual("forge-shell", config["claude"]["watcher"]["wrapperProgram"])
        self.assertEqual(
            "{wrapper} {session} --b64 {command_b64}",
            config["claude"]["watcher"]["wrapperRecreateCommand"],
        )
        self.assertEqual(
            ["You've hit your usage limit"],
            config["codex"]["watcher"]["limitSignatures"],
        )
        self.assertEqual(
            [
                "You've hit your session limit · resets <time> (<TZ>)",
                "You've hit your usage limit · resets <time> (<TZ>)",
                "You've hit your weekly limit · resets <time> (<TZ>)",
                "You've hit your Fable <n> limit · resets <time> (<TZ>)",
                "You've hit your monthly spend limit · your weekly limit resets <time> (<TZ>)",
                "You've reached your Fable limit. Run /usage-credits to continue or switch models with /model.",
                "You've reached your Fable limit. Switch to another model, or manage usage credits at claude.ai/settings/usage?from=cc_cli_limit_message, to continue.",
            ],
            config["watcher"]["claudeWallSignatures"],
        )
        example = json.loads((REPO_ROOT / "config.example.json").read_text())
        signatures = self.daemon._configured_signatures(
            example, "claudeWallSignatures", self.daemon.DEFAULT_CLAUDE_WALL_SIGNATURES,
        )
        weekly = "You've hit your weekly limit · resets Sep 14, 12pm (Europe/Berlin)"
        self.assertIn("You've hit your weekly limit · resets <time> (<TZ>)", signatures)
        self.assertIsNotNone(self.daemon._claude_wall_banner_match(weekly, signatures))
        for kind in ("session", "usage"):
            with self.subTest(configurable_clockless_kind=kind):
                signature = (
                    "You've reached your %s limit. Run /usage-credits to "
                    "continue or switch models with /model." % kind
                )
                self.assertIsNone(
                    self.daemon._claude_wall_banner_match(signature)
                )
                self.assertFalse(self.daemon.is_usage_limit_line(signature))
                self.assertIsNotNone(self.daemon._claude_wall_banner_match(
                    signature, (signature,),
                ))
        self.assertEqual(
            [
                "● Login expired · Please run /login",
                "● Goal cleared after an unrecoverable error (authentication failed)",
                "ERROR: You've hit your usage limit",
            ],
            config["watcher"]["stuckSignatures"],
        )


class ClaudeSessionHygieneTests(SubswitchdTestCase):
    def _proc(
        self, root, pid, parent, managed=False, argv=None, uid=None,
        environment=None, comm="claude", executable=None, cwd=None,
        start_ticks=None,
    ):
        process = root / str(pid)
        process.mkdir(parents=True)
        uid = os.geteuid() if uid is None else uid
        argv = argv or ["/usr/bin/claude", "--resume", "id"]
        (process / "comm").write_text(comm + "\n", encoding="utf-8")
        (process / "cmdline").write_bytes(
            b"\0".join(item.encode() for item in argv) + b"\0"
        )
        if environment is None:
            environment = ["CLAUDE_CONFIG_DIR=/tmp/account"] if managed else ["PATH=/usr/bin"]
        (process / "environ").write_bytes(
            b"\0".join(item.encode() for item in environment) + b"\0"
        )
        (process / "status").write_text(
            "Name:\t%s\nPPid:\t%d\nUid:\t%d\t%d\t%d\t%d\n"
            % (comm, parent, uid, uid, uid, uid), encoding="utf-8",
        )
        if executable is not None:
            (process / "exe").symlink_to(executable)
        if cwd is not None:
            (process / "cwd").symlink_to(cwd)
        if start_ticks is not None:
            stat_fields = ["S"] + ["0"] * 18 + [str(start_ticks)]
            (process / "stat").write_text(
                "%d (%s) %s\n" % (pid, comm, " ".join(stat_fields)),
                encoding="utf-8",
            )

    def test_counts_raw_processes_and_unregistered_tmux_panes_from_fixtures(self):
        root = Path(self.tempdir.name) / "proc"
        root.mkdir()
        self._proc(root, 101, 10, managed=True)
        self._proc(root, 202, 20, managed=False)
        registry = Path(self.tempdir.name) / "registry.tsv"
        registry.write_text("registered\tmain\t/tmp\tuuid\n", encoding="utf-8")
        tmux = "registered\t10\tbash\nlost-session\t20\tbash\n"
        metrics = self.daemon.measure_claude_session_hygiene(
            proc_root=root,
            registry_path=registry,
            tmux_output=tmux,
            local_bin=Path(self.tempdir.name) / ".local" / "bin",
        )
        self.assertEqual(1, metrics["raw_claude_processes"])
        self.assertEqual(1, metrics["unregistered_claude_panes"])
        self.assertEqual(["lost-session"], metrics["raw_sessions"])

    def test_tick_uses_fixture_inventory_source_and_records_scan_duration(self):
        """Tick hygiene never needs the host process inventory under test."""

        calls = []
        config = {
            "enforce": False, "notify": False,
            "alerts": {"rawClaudeProcesses": True},
            "dailyProof": {"enabled": False},
            "claude": {"enabled": False}, "codex": {"enabled": False},
        }
        state = self.daemon.default_state()
        with patch.object(self.daemon, "run_command", return_value=(0, "", "")), \
             patch.object(self.daemon, "time") as daemon_time:
            daemon_time.perf_counter.side_effect = (10.0, 10.123)
            self.daemon.tick(
                config, state, True, self.log,
                inventory_source=lambda: calls.append("fixture") or {},
            )

        self.assertEqual(["fixture"], calls)
        self.assertEqual(123, state["sessionHygiene"]["hygiene_scan_ms"])

    def test_linux_legacy_orphan_probe_is_excluded_only_before_two_hours(self):
        root = Path(self.tempdir.name) / "proc"
        root.mkdir()
        root.joinpath("uptime").write_text("10000.00 0.00\n", encoding="utf-8")
        script_dir = Path(self.daemon.__file__).resolve().parent
        uid = os.geteuid()
        prompt = self.daemon.LEGACY_PROBE_PROMPT_PREFIX + " status"
        self._proc(
            root, 101, 1, argv=["/usr/bin/claude", "-p", prompt],
            cwd=script_dir, start_ticks=280100,
        )
        self._proc(
            root, 102, 1,
            argv=["/usr/bin/claude", "--model", "sonnet", "-p", prompt],
            cwd=script_dir, start_ticks=280100,
        )
        self._proc(
            root, 103, 1, argv=["/usr/bin/claude", "-p", prompt],
            cwd=script_dir, start_ticks=280000,
        )
        self._proc(
            root, 104, 1, argv=["/usr/bin/claude", "-p", "unrelated work"],
            cwd=script_dir, start_ticks=280100,
        )
        self._proc(
            root, 105, 1,
            argv=["/usr/bin/claude", "-p", prompt, "--resume", "real-session"],
            cwd=script_dir, start_ticks=280100,
        )
        self._proc(
            root, 106, 1,
            argv=["/usr/bin/claude", "--model", "sonnet", "-p", prompt, "--resume", "real-session"],
            cwd=script_dir, start_ticks=280100,
        )
        self._proc(
            root, 107, 1, argv=["/usr/bin/claude", "-p", prompt],
            environment=["SUBSWITCH_PROBE=1"], cwd=script_dir,
            start_ticks=280100,
        )
        inventory = self.daemon._linux_claude_inventory(
            root, Path(self.tempdir.name) / ".local" / "bin", 900, uid
        )
        self.assertTrue(inventory["101"]["legacy_probe"])
        self.assertFalse(inventory["101"]["raw"])
        self.assertTrue(inventory["102"]["legacy_probe"])
        self.assertFalse(inventory["102"]["raw"])
        self.assertFalse(inventory["103"]["legacy_probe"])
        self.assertTrue(inventory["103"]["raw"])
        self.assertFalse(inventory["104"]["legacy_probe"])
        self.assertTrue(inventory["104"]["raw"])
        self.assertFalse(inventory["105"]["legacy_probe"])
        self.assertTrue(inventory["105"]["raw"])
        self.assertFalse(inventory["106"]["legacy_probe"])
        self.assertTrue(inventory["106"]["raw"])
        self.assertFalse(inventory["107"]["legacy_probe"])
        self.assertFalse(inventory["107"]["raw"])

    def test_linux_inventory_applies_every_uid_origin_identity_and_shim_rule(self):
        root = Path(self.tempdir.name) / "proc"
        root.mkdir()
        local_bin = Path(self.tempdir.name) / ".local" / "bin"
        local_bin.mkdir(parents=True)
        shim = local_bin / "claude"
        other = local_bin / "other-tool"
        shim.write_text("shim", encoding="utf-8")
        other.write_text("other", encoding="utf-8")
        uid = os.geteuid()
        self._proc(root, 20, 1, argv=["/bin/bash"], comm="bash")
        self._proc(root, 300, 20, argv=["/usr/bin/npx"], comm="node")
        self._proc(root, 900, 1, argv=["/usr/bin/python3", "subswitchd.py"], comm="python3")
        self._proc(root, 101, 20, managed=True)
        self._proc(root, 202, 20)
        self._proc(root, 203, 20, uid=uid + 1)
        self._proc(root, 204, 900)
        self._proc(
            root, 205, 20, argv=["/usr/bin/claude", "-p", "probe"],
            environment=["SUBSWITCH_PROBE=1"],
        )
        self._proc(
            root, 214, 20, argv=["/usr/bin/claude", "--print", "probe"],
            environment=["SUBSWITCH_PROBE=1"],
        )
        for pid, flag in ((206, "--version"), (211, "-v"), (212, "doctor"), (213, "--help")):
            self._proc(root, pid, 20, argv=["/usr/bin/claude", flag])
        self._proc(root, 207, 20, argv=["/usr/bin/claude-helper"], comm="claude-helper")
        self._proc(
            root, 208, 300,
            argv=["/usr/bin/node", "/opt/npm/@anthropic-ai/claude-code/cli.js", "chat"],
            comm="node",
        )
        self._proc(root, 209, 20, executable=shim)
        self._proc(root, 210, 20, executable=other)
        registry = Path(self.tempdir.name) / "registry.tsv"
        registry.write_text("registered\tmain\t/tmp\tuuid\n", encoding="utf-8")
        metrics = self.daemon.measure_claude_session_hygiene(
            proc_root=root, registry_path=registry,
            tmux_output="lost-session\t20\tbash\n", local_bin=local_bin,
            daemon_pid=900, daemon_uid=uid,
        )
        self.assertEqual(3, metrics["raw_claude_processes"])
        self.assertEqual(1, metrics["unregistered_claude_panes"])
        self.assertEqual(["lost-session"], metrics["raw_sessions"])

    def test_darwin_uses_one_bounded_cwd_inventory_and_same_classifier(self):
        uid = os.geteuid()
        local_bin = Path(self.tempdir.name) / ".local" / "bin"
        local_bin.mkdir(parents=True)
        shim = local_bin / "claude"
        shim.write_text("shim", encoding="utf-8")
        config_dir = self.config_root
        ps_output = "\n".join((
            "%d %d 1 1 python3 /usr/bin/python3 subswitchd.py" % (900, uid),
            "%d %d 1 1 bash /bin/bash" % (20, uid),
            "%d %d 20 1 claude /usr/bin/claude chat" % (101, uid),
            "%d %d 20 1 claude /usr/bin/claude chat" % (102, uid + 1),
            "%d %d 900 1 claude /usr/bin/claude chat" % (103, uid),
            "%d %d 20 1 claude-helper /usr/bin/claude-helper" % (104, uid),
            "%d %d 20 1 node /usr/bin/node /opt/@anthropic-ai/claude-code/cli.js chat" % (105, uid),
            "%d %d 20 1 claude %s chat" % (106, uid, shim),
            "%d %d 1 7199 claude /usr/bin/claude -p '%s status'" % (
                107, uid, self.daemon.LEGACY_PROBE_PROMPT_PREFIX,
            ),
            "%d %d 1 7200 claude /usr/bin/claude -p '%s status'" % (
                108, uid, self.daemon.LEGACY_PROBE_PROMPT_PREFIX,
            ),
            "%d %d 1 7199 claude /usr/bin/claude -p '%s unknown'" % (
                109, uid, self.daemon.LEGACY_PROBE_PROMPT_PREFIX,
            ),
        ))
        cwd_output = "p107\nfcwd\nn%s\n" % config_dir
        with patch.object(self.daemon, "run_command", return_value=(0, cwd_output, "")) as run:
            inventory = self.daemon._darwin_claude_inventory(
                local_bin, 900, uid, ps_output,
            )
        run.assert_called_once_with(
            ["lsof", "-a", "-p", "107,109", "-d", "cwd", "-Fn"], timeout=5
        )
        self.assertTrue(inventory["107"]["legacy_probe"])
        self.assertFalse(inventory["107"]["raw"])
        self.assertFalse(inventory["108"]["legacy_probe"])
        self.assertTrue(inventory["108"]["raw"])
        self.assertFalse(inventory["109"]["legacy_probe"])
        self.assertTrue(inventory["109"]["raw"])

    def test_darwin_skips_lsof_when_there_are_no_legacy_candidates(self):
        uid = os.geteuid()
        ps_output = "%d %d 20 1 claude /usr/bin/claude chat\n" % (101, uid)
        with patch.object(self.daemon, "run_command") as run:
            inventory = self.daemon._darwin_claude_inventory(
                Path(self.tempdir.name) / ".local" / "bin", 900, uid, ps_output,
            )
        run.assert_not_called()
        self.assertTrue(inventory["101"]["raw"])

    def test_darwin_lsof_failure_leaves_legacy_candidate_raw(self):
        uid = os.geteuid()
        prompt = self.daemon.LEGACY_PROBE_PROMPT_PREFIX + " status"
        ps_output = "%d %d 1 1 claude /usr/bin/claude -p '%s'\n" % (
            107, uid, prompt,
        )
        with patch.object(
            self.daemon, "run_command", return_value=(127, "", "timeout")
        ) as run:
            inventory = self.daemon._darwin_claude_inventory(
                Path(self.tempdir.name) / ".local" / "bin", 900, uid, ps_output,
            )
        run.assert_called_once_with(
            ["lsof", "-a", "-p", "107", "-d", "cwd", "-Fn"], timeout=5
        )
        self.assertFalse(inventory["107"]["legacy_probe"])
        self.assertTrue(inventory["107"]["raw"])

    def test_raw_processes_open_one_incident_and_recovery_resolves_once(self):
        state = self.daemon.default_state()
        start = 1_785_000_000.0
        metrics = {
            "raw_claude_processes": 2,
            "unregistered_claude_panes": 1,
            "raw_sessions": ["lost-session"],
        }
        with self.capture_alert_deliveries() as (messages, _):
            for tick in (start, start + 6 * 3600, start + 12 * 3600):
                self.daemon.alert_raw_claude_processes(state, metrics, tick, self.log, hostname="server")
            self.daemon.alert_raw_claude_processes(
                state,
                {"raw_claude_processes": 0, "unregistered_claude_panes": 0, "raw_sessions": []},
                start + 13 * 3600,
                self.log,
                hostname="server",
            )
        self.assertEqual(2, len(messages))
        opened = messages[0]
        self.assertIn("cmd=forge-resume lost-session", opened)
        self.assertIn("restart this session through forge so it is account-managed", opened)
        self.assertIn("event=RESOLVE", messages[1])

    def test_multiple_raw_sessions_render_one_exact_forge_command_each(self):
        state = self.daemon.default_state()
        now = 1_785_000_000.0
        metrics = {
            "raw_claude_processes": 2, "unregistered_claude_panes": 2,
            "raw_sessions": ["one", "two"], "raw_panes": ["%1", "%2"],
        }
        with self.capture_alert_deliveries() as (messages, _):
            self.daemon.alert_raw_claude_processes(
                state, metrics, now, self.log, hostname="server"
            )
        self.assertEqual(1, len(messages))
        text = messages[0]
        self.assertIn("cmd=forge-resume one,forge-resume two", text)
        self.assertNotIn("kill-pane", text)

    def test_unknown_session_names_pane_and_says_attach_with_forge(self):
        state = self.daemon.default_state()
        now = 1_785_000_000.0
        metrics = {
            "raw_claude_processes": 1, "unregistered_claude_panes": 0,
            "raw_sessions": [], "raw_panes": ["%7"],
        }
        with self.capture_alert_deliveries() as (messages, _):
            self.daemon.alert_raw_claude_processes(
                state, metrics, now, self.log, hostname="server"
            )
        self.assertEqual(1, len(messages))
        text = messages[0]
        self.assertIn("cmd=attach with forge pane=%7", text)
        self.assertNotIn("kill-pane", text)

    def test_doctor_raw_process_failure_has_exact_instruction_and_exit_one(self):
        home = Path(self.tempdir.name) / "home"
        config = Path(self.tempdir.name) / "config"
        (home / ".local" / "bin").mkdir(parents=True)
        (home / ".codex").mkdir()
        (home / ".codex-2").mkdir()
        (home / ".codex-3").mkdir()
        (home / ".codex" / "config.toml").write_text(
            "[mcp_servers.computer-use]\nenabled = true\n", encoding="utf-8"
        )
        (home / ".local" / "bin" / "codex").symlink_to(REPO_ROOT / "bin" / "codex")
        canonical = home / ".codex" / "chrome-native-hosts-v2.json"
        canonical.write_text("{}\n", encoding="utf-8")
        for name in (".codex-2", ".codex-3"):
            (home / name / "chrome-native-hosts-v2.json").symlink_to(canonical)
        config.mkdir()
        (config / "state.json").write_text(json.dumps({
            "snapshots": {}, "planVerdicts": {},
            "sessionHygiene": {
                "raw_claude_processes": 2,
                "unregistered_claude_panes": 2,
                "raw_sessions": ["one", "two"],
            },
        }), encoding="utf-8")
        env = dict(os.environ)
        env.update({
            "HOME": str(home), "SUBSWITCH_CONFIG_HOME": str(config),
            "PATH": "%s:%s" % (home / ".local" / "bin", env.get("PATH", "")),
        })
        result = subprocess.run(
            ["bash", str(REPO_ROOT / "bin" / "doctor.sh"), "--quick"],
            env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(1, result.returncode)
        self.assertIn(
            "Fix: forge one, forge two  # attach each unmanaged session through forge",
            result.stdout,
        )

class WalledProcessWatcherTests(SubswitchdTestCase):
    def result(self, home):
        return self.daemon.PolicyResult((), self.daemon.PolicyState(), (
            self.daemon.AccountEvaluation(
                home, True, float("inf"), 100.0, True,
                weekly_percent=100.0, universal_blocked=True,
            ),
        ))

    def inventory(self, home, pid="707"):
        return {
            pid: {
                "argv": ["/usr/bin/codex", "resume", "--last"],
                "environment": ["CODEX_HOME=%s" % home],
                "executable": "/usr/bin/codex",
                "age_seconds": 301.0,
            },
        }

    def test_exec_lane_and_runtime_helper_get_one_summary_without_alert(self):
        home = str((Path(self.tempdir.name) / "codex-lane").resolve())
        state = self.daemon.default_state()
        snapshot = self.daemon.ProviderSnapshot("codex", home, tuple())
        inventory = {
            "707": {"argv": ["/usr/bin/codex", "exec", "-o", "/tmp/out"],
                    "executable": "/usr/bin/codex", "age_seconds": 301.0,
                    "environment": ["CODEX_HOME=" + home]},
            "708": {"argv": ["/usr/bin/codex-code-mode-host"],
                    "executable": "/usr/bin/codex-code-mode-host", "parent": "707",
                    "age_seconds": 301.0, "environment": ["CODEX_HOME=" + home]},
        }
        with patch.object(self.daemon, "notify") as notified:
            for now in (3000.0, 3060.0):
                self.daemon.scan_walled_codex_processes(
                    {}, state, snapshot, self.result(home), now, self.log,
                    inventory_source=lambda: inventory, pane_inventory=[],
                )
        notified.assert_not_called()
        self.assertEqual({}, state["incidents"])
        self.assertEqual(1, state["operationalCounters"]["codex_wall_lane"])
        text = (self.config_root / "test.log").read_text()
        self.assertEqual(1, text.count("CODEX WALL LANE"))

    def test_unattached_process_has_no_actionable_wall_alert(self):
        home = str((Path(self.tempdir.name) / "codex-unattached").resolve())
        state = self.daemon.default_state()
        with patch.object(self.daemon, "notify") as notified:
            self.daemon.scan_walled_codex_processes(
                {}, state, self.daemon.ProviderSnapshot("codex", home, tuple()),
                self.result(home), 3000.0, self.log,
                inventory_source=lambda: self.inventory(home), pane_inventory=[],
            )
        notified.assert_not_called()
        self.assertEqual({}, state["incidents"])

    def test_current_interactive_pane_wall_keeps_actionable_alert(self):
        home = str((Path(self.tempdir.name) / "codex-pane").resolve())
        state = self.daemon.default_state()
        with patch.object(self.daemon, "notify", return_value=True) as notified:
            self.daemon.scan_walled_codex_processes(
                {}, state, self.daemon.ProviderSnapshot("codex", home, tuple()),
                self.result(home), 3000.0, self.log,
                inventory_source=lambda: self.inventory(home),
                pane_inventory=[{"pane": "%1", "agentPid": "707", "home": home,
                                 "sessionId": "session-1", "currentWallObserved": True}],
            )
        notified.assert_called_once()
        incident = state["incidents"][self.daemon.incident_id(
            "codex", "707", "walled-process")]
        self.assertEqual("open", incident["status"])

    def test_dispatch_in_flight_does_not_raise_restart_alert(self):
        home = str((Path(self.tempdir.name) / "codex-dispatch").resolve())
        state = self.daemon.default_state()
        state["panes"]["%1"] = {
            "resumeObservation": {"status": "source-exit-pending"},
        }
        with patch.object(self.daemon, "notify") as notified:
            self.daemon.scan_walled_codex_processes(
                {}, state, self.daemon.ProviderSnapshot("codex", home, tuple()),
                self.result(home), 3000.0, self.log,
                inventory_source=lambda: self.inventory(home),
                pane_inventory=[{"pane": "%1", "agentPid": "707", "home": home,
                                 "sessionId": "session-1", "currentWallObserved": True}],
            )
        notified.assert_not_called()
        self.assertEqual({}, state["incidents"])

    def test_empty_exiting_process_command_does_not_abort_scan(self):
        for command in ("", "   "):
            with self.subTest(command=command):
                state = self.daemon.default_state()
                snapshot = self.daemon.ProviderSnapshot("codex", "", tuple())
                self.daemon.scan_walled_codex_processes(
                    {}, state, snapshot, self.result("/tmp/codex"),
                    2000.0, self.log, inventory_source=lambda: {
                        "707": {"argv": [], "executable": "", "command": command},
                    },
                )
                self.assertEqual({}, state["walledPids"])

    def test_walled_process_incident_resolves_silently_when_pid_disappears(self):
        home = str((Path(self.tempdir.name) / "codex-gone").resolve())
        state = self.daemon.default_state()
        snapshot = self.daemon.ProviderSnapshot("codex", home, tuple())

        with patch.object(self.daemon, "notify", return_value=True) as notified:
            self.daemon.scan_walled_codex_processes(
                {}, state, snapshot, self.result(home), 3000.0, self.log,
                inventory_source=lambda: self.inventory(home),
            )
            self.daemon.scan_walled_codex_processes(
                {}, state, snapshot, self.result(home), 3060.0, self.log,
                inventory_source=lambda: {},
            )

        notified.assert_called_once()
        incident = state["incidents"][self.daemon.incident_id(
            "codex", "707", "walled-process"
        )]
        self.assertEqual("resolved", incident["status"])
        self.assertEqual("process exited", incident["detail"])
        self.assertNotIn("resolveAttemptedAt", incident)
        self.assertEqual({}, state["walledPids"])

    def test_persisted_legacy_open_walled_process_resolves_on_first_scan(self):
        state = self.daemon.default_state()
        iid = self.daemon.incident_id("codex", "89629", "walled-process")
        state["incidents"][iid] = {
            "id": iid,
            "provider": "codex",
            "subject": "89629",
            "kind": "walled-process",
            "class": "walled",
            "status": "open",
            "generation": 1,
            "openedAt": 1000.0,
            "openSent": True,
        }
        self.assertEqual({}, state["walledPids"])
        self.config_root.mkdir(parents=True, exist_ok=True)
        self.daemon.atomic_write(
            self.daemon.STATE_PATH,
            json.dumps(state, indent=2, sort_keys=True) + "\n",
        )
        state = self.daemon.merge_state(
            self.daemon.load_json(self.daemon.STATE_PATH, {})
        )
        snapshot = self.daemon.ProviderSnapshot("codex", "", tuple())

        with patch.object(self.daemon, "notify") as notified:
            self.daemon.scan_walled_codex_processes(
                {}, state, snapshot, self.result("/tmp/codex"),
                2000.0, self.log, inventory_source=lambda: {},
            )

        notified.assert_not_called()
        self.assertEqual("resolved", state["incidents"][iid]["status"])
        self.assertEqual("process exited", state["incidents"][iid]["detail"])

    def test_legacy_open_incident_resolves_for_every_non_walled_pid_state(self):
        now = 3_000.0
        home = str((Path(self.tempdir.name) / "codex-recovered").resolve())
        pid = "89630"
        weekly = self.daemon.Window(
            "weekly", 50.0, self.daemon.WindowKind.WEEKLY
        )
        healthy_account = self.daemon.AccountSnapshot(
            home, (weekly,), now, None, probe_allowed=True,
        )
        snapshot = self.daemon.ProviderSnapshot(
            "codex", home, (healthy_account,)
        )
        codex_config = {"homes": [home], "requireFiveHour": False}
        healthy_result = self.daemon.PolicyResult(
            tuple(),
            self.daemon.PolicyState(),
            (self.daemon.evaluate_account(
                healthy_account,
                self.daemon.policy_config(codex_config, {}, "codex"),
                now,
            ),),
        )
        codex_inventory = {
            pid: {
                "argv": ["/usr/bin/codex", "resume", "--last"],
                "environment": ["CODEX_HOME=%s" % home],
                "executable": "/usr/bin/codex",
                "age_seconds": 301.0,
            }
        }
        cases = {
            "absent": {},
            "pid-reused-by-non-codex": {
                pid: {
                    "argv": ["/usr/bin/python3", "worker.py"],
                    "environment": [],
                    "executable": "/usr/bin/python3",
                    "age_seconds": 301.0,
                }
            },
            "home-admissible-again": codex_inventory,
        }

        for label, inventory in cases.items():
            with self.subTest(label=label):
                state = self.daemon.default_state()
                iid = self.daemon.incident_id(
                    "codex", pid, "walled-process"
                )
                state["incidents"][iid] = {
                    "id": iid,
                    "provider": "codex",
                    "subject": pid,
                    "kind": "walled-process",
                    "class": "walled",
                    "status": "open",
                    "generation": 1,
                    "openedAt": 1_000.0,
                    "openSent": True,
                }
                with patch.object(self.daemon, "notify") as notified:
                    self.daemon.scan_walled_codex_processes(
                        codex_config,
                        state,
                        snapshot,
                        healthy_result,
                        now,
                        self.log,
                        inventory_source=lambda value=inventory: value,
                    )

                notified.assert_not_called()
                self.assertEqual(
                    "resolved", state["incidents"][iid]["status"], label
                )

    def test_walled_process_incident_stays_open_while_pid_is_alive(self):
        home = str((Path(self.tempdir.name) / "codex-alive").resolve())
        state = self.daemon.default_state()
        snapshot = self.daemon.ProviderSnapshot("codex", home, tuple())
        inventory = self.inventory(home, pid="708")

        with patch.object(self.daemon, "notify", return_value=True) as notified:
            self.daemon.scan_walled_codex_processes(
                {}, state, snapshot, self.result(home), 3000.0, self.log,
                inventory_source=lambda: inventory,
            )
            self.daemon.scan_walled_codex_processes(
                {}, state, snapshot, self.result(home), 3060.0, self.log,
                inventory_source=lambda: inventory,
            )

        notified.assert_called_once()
        incident = state["incidents"][self.daemon.incident_id(
            "codex", "708", "walled-process"
        )]
        self.assertEqual("open", incident["status"])
        self.assertEqual(
            {"708": {"home": home, "openedAt": 3000.0}},
            state["walledPids"],
        )

    def test_walled_process_dedupes_by_pid_and_home(self):
        first = str((Path(self.tempdir.name) / "codex-first").resolve())
        second = str((Path(self.tempdir.name) / "codex-second").resolve())
        state = self.daemon.default_state()

        with patch.object(self.daemon, "notify", return_value=True) as notified:
            self.daemon.scan_walled_codex_processes(
                {}, state,
                self.daemon.ProviderSnapshot("codex", first, tuple()),
                self.result(first), 3000.0, self.log,
                inventory_source=lambda: self.inventory(first, pid="709"),
            )
            self.daemon.scan_walled_codex_processes(
                {}, state,
                self.daemon.ProviderSnapshot("codex", second, tuple()),
                self.result(second), 3060.0, self.log,
                inventory_source=lambda: self.inventory(second, pid="709"),
            )
            self.daemon.scan_walled_codex_processes(
                {}, state,
                self.daemon.ProviderSnapshot("codex", second, tuple()),
                self.result(second), 3120.0, self.log,
                inventory_source=lambda: self.inventory(second, pid="709"),
            )

        self.assertEqual(2, notified.call_count)
        self.assertEqual(
            {"709": {"home": second, "openedAt": 3060.0}},
            state["walledPids"],
        )
        incident = state["incidents"][self.daemon.incident_id(
            "codex", "709", "walled-process"
        )]
        self.assertEqual("open", incident["status"])
        self.assertEqual(2, incident["generation"])


class ResumeAndIncidentRegressionTests(SubswitchdTestCase):
    UUID = "123e4567-e89b-12d3-a456-426614174000"

    def test_per_home_resume_requires_landed_account_before_any_command(self):
        first, second = (Path(self.tempdir.name) / value for value in ("one", "two"))
        first.mkdir(); second.mkdir()
        result = self.daemon.PolicyResult((), self.daemon.PolicyState(), (
            self.daemon.AccountEvaluation("1", True, float("inf"), 100.0, True,
                                          five_hour_percent=100.0, universal_blocked=True),
            self.daemon.AccountEvaluation("2", True, 0.1, 10.0, False, five_hour_percent=10.0),
        ))
        hit = {"pane": "%1", "pids": ["7"], "home": str(first), "accountId": "1",
               "session": "forge", "window": "one", "windowId": "@1", "cwd": "/tmp"}
        with patch.object(self.daemon, "claude_resume_uuid", return_value=("argv", self.UUID)), \
             patch.object(self.daemon, "run_command") as command:
            self.daemon.resume_claude_panes(
                [hit], result, {"homes": [str(first), str(second)], "watcher": {"autoResume": True}},
                self.daemon.default_state(), 1000.0, True, self.log, landed_account=None,
            )
        command.assert_not_called()

    def test_live_uuid_refuses_parent_child_fd_disagreement(self):
        home = Path(self.tempdir.name) / "claude"
        first = home / "projects" / "a" / (self.UUID + ".jsonl")
        other = "123e4567-e89b-12d3-a456-426614174001"
        second = home / "projects" / "b" / (other + ".jsonl")
        first.parent.mkdir(parents=True); second.parent.mkdir(parents=True)
        first.write_text("{}"); second.write_text("{}")
        with patch.object(self.daemon, "_claude_process_argv", return_value=([], str(home))), \
             patch.object(self.daemon, "_claude_open_paths", side_effect=lambda pid: [str(first if pid == "7" else second)]):
            self.assertEqual(
                ("ambiguous-uuid", None),
                self.daemon.claude_live_uuid(
                    {"claudePid": "7", "directChildPids": ["8"], "home": str(home)}, self.log,
                ),
            )

    def _resume_result(self):
        return self.daemon.PolicyResult((), self.daemon.PolicyState(), (
            self.daemon.AccountEvaluation(
                "1", True, float("inf"), 100.0, True,
                five_hour_percent=100.0, universal_blocked=True,
            ),
            self.daemon.AccountEvaluation(
                "2", True, 0.1, 10.0, False, five_hour_percent=10.0,
            ),
        ))

    def _resume_hit(self, home, **extra):
        hit = {
            "pane": "%1", "pids": ["7", "8"], "claudePid": "7",
            "directChildPids": ["8"], "home": str(home), "accountId": "1",
            "session": "forge", "window": "one", "windowId": "@1",
            "cwd": "/tmp",
        }
        hit.update(extra)
        return hit

    def test_changed_live_fd_uuid_refuses_resume_before_any_command(self):
        home, target = (Path(self.tempdir.name) / value for value in ("one", "two"))
        home.mkdir(); target.mkdir()
        (target / ".claude.json").write_text(
            json.dumps({"hasCompletedOnboarding": True}), encoding="utf-8"
        )
        old = self.UUID
        new = "123e4567-e89b-12d3-a456-426614174001"
        live = home / "projects" / "x" / (new + ".jsonl")
        live.parent.mkdir(parents=True); live.write_text("{}")
        hit = self._resume_hit(
            home, sessionId=old, sessionIdSource="jsonl-linux",
        )
        with patch.object(self.daemon, "_claude_process_argv", return_value=([], str(home))), \
             patch.object(self.daemon, "_direct_child_pids", return_value=["8"]), \
             patch.object(self.daemon, "_claude_open_paths", side_effect=lambda pid, *_args: [str(live)] if pid == "7" else []), \
             patch.object(self.daemon, "run_command") as command:
            self.daemon.resume_claude_panes(
                [hit], self._resume_result(),
                {"homes": [str(home), str(target)], "watcher": {"autoResume": True}},
                self.daemon.default_state(), 1000.0, True, self.log,
                landed_account="2",
            )
        command.assert_not_called()

    def test_parent_child_uuid_disagreement_refuses_resume_before_any_command(self):
        home, target = (Path(self.tempdir.name) / value for value in ("one", "two"))
        home.mkdir(); target.mkdir()
        (target / ".claude.json").write_text(
            json.dumps({"hasCompletedOnboarding": True}), encoding="utf-8"
        )
        other = "123e4567-e89b-12d3-a456-426614174001"
        paths = {}
        for pid, session_id in (("7", self.UUID), ("8", other)):
            path = home / "projects" / pid / (session_id + ".jsonl")
            path.parent.mkdir(parents=True); path.write_text("{}")
            paths[pid] = str(path)
        hit = self._resume_hit(home)
        with patch.object(self.daemon, "_direct_child_pids", return_value=["8"]), \
             patch.object(self.daemon, "_claude_process_argv", return_value=([], str(home))), \
             patch.object(self.daemon, "_claude_open_paths", side_effect=lambda pid, *_args: [paths[pid]]), \
             patch.object(self.daemon, "run_command") as command:
            self.daemon.resume_claude_panes(
                [hit], self._resume_result(),
                {"homes": [str(home), str(target)], "watcher": {"autoResume": True}},
                self.daemon.default_state(), 1000.0, True, self.log,
                landed_account="2",
            )
        command.assert_not_called()

    def test_resume_revalidates_current_direct_children_before_any_command(self):
        home, target = (Path(self.tempdir.name) / value for value in ("one", "two"))
        home.mkdir(); target.mkdir()
        (target / ".claude.json").write_text(
            json.dumps({"hasCompletedOnboarding": True}), encoding="utf-8"
        )
        replacement_uuid = "123e4567-e89b-12d3-a456-426614174001"
        paths = {}
        for pid, session_id in (("7", self.UUID), ("8", self.UUID), ("9", replacement_uuid)):
            path = home / "projects" / pid / (session_id + ".jsonl")
            path.parent.mkdir(parents=True); path.write_text("{}")
            paths[pid] = str(path)
        hit = self._resume_hit(
            home, sessionId=self.UUID, sessionIdSource="jsonl-linux",
        )
        with patch.object(
            self.daemon, "_direct_child_pids", return_value=["9"]
        ) as children, patch.object(
            self.daemon, "_claude_process_argv", return_value=([], str(home))
        ), patch.object(
            self.daemon, "_claude_open_paths", side_effect=lambda pid, *_args: [paths[pid]]
        ), patch.object(self.daemon, "run_command") as command:
            self.daemon.resume_claude_panes(
                [hit], self._resume_result(),
                {"homes": [str(home), str(target)], "watcher": {"autoResume": True}},
                self.daemon.default_state(), 1000.0, True, self.log,
                landed_account="2",
            )
        children.assert_called_with("7", {})
        command.assert_not_called()

    def test_expired_codex_plan_jwt_is_unknown(self):
        payload = {"tokens": {"id_token": "x.%s.x" % base64.urlsafe_b64encode(json.dumps({
            "exp": 999.0, "iat": 1.0,
            "https://api.openai.com/auth": {"chatgpt_plan_type": "plus"},
        }).encode()).decode().rstrip("=")}}
        self.assertEqual(self.daemon.PLAN_UNKNOWN, self.daemon._codex_plan_verdict("/unused", 1000.0, payload)[0])

    def test_unknown_or_partial_codex_snapshot_never_opens_fleet_incident(self):
        first = self.codex_home("codex-unknown-one", "unknown-one")
        second = self.codex_home("codex-unknown-two", "unknown-two")
        homes = [str(first.resolve()), str(second.resolve())]
        config = {"homes": homes, "invisibleThresholdSeconds": 0}
        state = self.daemon.default_state()

        # A restart can leave the persisted fleet fuse intact while collection
        # has not reconstructed its per-home cache yet. UNKNOWN is not proof
        # that a paid home cannot serve, so it must neither start nor advance
        # the fleet incident.
        state["codexUnusable"] = {"since": 1.0}
        with self.capture_alert_deliveries() as (messages, _commands):
            self.daemon.scan_unusable_codex_fleet(
                config,
                state,
                self.daemon.ProviderSnapshot("codex", homes[0], tuple()),
                10000.0,
                self.log,
                True,
            )
            self.daemon.scan_unusable_codex_fleet(
                config,
                state,
                self.daemon.ProviderSnapshot("codex", homes[0], (
                    self.daemon.AccountSnapshot(
                        homes[0], tuple(), None, "usage unavailable",
                    ),
                )),
                20000.0,
                self.log,
                True,
            )
        self.assertEqual([], messages)
        self.assertEqual({}, state["incidents"])

    def test_codex_fleet_incident_needs_positive_evidence_for_every_home(self):
        first = self.codex_home("codex-evidence-one", "evidence-one")
        second = self.codex_home("codex-evidence-two", "evidence-two")
        homes = [str(first.resolve()), str(second.resolve())]
        config = {"homes": homes, "invisibleThresholdSeconds": 0}
        state = self.daemon.default_state()
        walled = self.daemon.AccountSnapshot(
            homes[0], tuple(), None, "usage unavailable", limit_observed=True,
        )
        unknown = self.daemon.AccountSnapshot(
            homes[1], tuple(), None, "usage unavailable",
        )
        exhausted = self.daemon.AccountSnapshot(
            homes[1], (self.daemon.Window(
                "weekly", 100.0, self.daemon.WindowKind.WEEKLY,
            ),), 10000.0,
        )

        with self.capture_alert_deliveries() as (messages, _commands):
            self.daemon.scan_unusable_codex_fleet(
                config, state,
                self.daemon.ProviderSnapshot("codex", homes[0], (walled, unknown)),
                10000.0, self.log, True,
            )
            self.assertEqual([], messages)
            self.daemon.scan_unusable_codex_fleet(
                config, state,
                self.daemon.ProviderSnapshot("codex", homes[0], (walled, exhausted)),
                10001.0, self.log, True,
            )
        self.assertEqual(["OPEN"], [
            message.split("event=", 1)[1].split()[0] for message in messages
        ])

    def test_codex_fleet_positive_evidence_covers_each_supported_reason(self):
        homes = [
            str(self.codex_home("codex-evidence-%s" % name, name).resolve())
            for name in ("auth", "plan", "wall", "full")
        ]
        state = self.daemon.default_state()
        state["providers"]["codex"]["auth_dead_accounts"] = {
            "codex": {homes[0]: True},
        }
        _payload, auth_sha = self.daemon._codex_auth_snapshot(homes[1])
        state["planVerdicts"]["codex|%s|%s" % (homes[1], auth_sha)] = {
            "verdict": self.daemon.PLAN_DOWNGRADED,
        }
        snapshot = self.daemon.ProviderSnapshot("codex", homes[2], (
            self.daemon.AccountSnapshot(
                homes[2], tuple(), None, "usage unavailable", limit_observed=True,
            ),
            self.daemon.AccountSnapshot(homes[3], (self.daemon.Window(
                "weekly", 100.0, self.daemon.WindowKind.WEEKLY,
            ),), 10000.0),
        ))

        self.assertEqual({
            homes[0]: "login-dead", homes[1]: "plan-unusable",
            homes[2]: "walled", homes[3]: "100%",
        }, self.daemon._codex_fleet_unusable_evidence(
            {"homes": homes}, state, snapshot,
        ))

    def test_codex_fleet_log_lists_each_home_reason_and_updates_metrics(self):
        homes = [
            str(self.codex_home("codex-reason-%s" % name, name).resolve())
            for name in ("wall", "full")
        ]
        config = {"homes": homes, "invisibleThresholdSeconds": 0}
        state = self.daemon.default_state()
        state["providers"]["codex"]["exhausted"] = {
            homes[0]: {"observedAt": 9999.0, "reason": "usage-limit"},
        }
        snapshot = self.daemon.ProviderSnapshot("codex", homes[0], (
            self.daemon.AccountSnapshot(homes[0], (self.daemon.Window(
                "weekly", 100.0, self.daemon.WindowKind.WEEKLY,
            ),), 10000.0, probe_succeeded_at=10000.0, probe_allowed=False),
            self.daemon.AccountSnapshot(homes[1], (self.daemon.Window(
                "weekly", 100.0, self.daemon.WindowKind.WEEKLY,
            ),), 10000.0, probe_succeeded_at=10000.0, probe_allowed=True),
        ))

        self.daemon.scan_unusable_codex_fleet(
            config, state, snapshot, 10000.0, self.log, False,
        )

        counters = state["operationalCounters"]
        self.assertEqual(1, counters["codex_fleet_unusable_ticks"])
        self.assertEqual(0, counters["codex_homes_admissible_now"])
        text = self.log.path.read_text(encoding="utf-8")
        self.assertIn(
            "homes=[%s=exhausted,%s=100%%]" % (homes[0], homes[1]), text,
        )

        healthy = self.daemon.ProviderSnapshot("codex", homes[1], (
            self.daemon.AccountSnapshot(homes[1], (self.daemon.Window(
                "weekly", 0.0, self.daemon.WindowKind.WEEKLY,
            ),), 10001.0, probe_succeeded_at=10001.0, probe_allowed=True),
        ))
        state["providers"]["codex"]["exhausted"] = {}
        self.daemon.scan_unusable_codex_fleet(
            config, state, healthy, 10001.0, self.log, False,
        )
        self.assertEqual(1, counters["codex_fleet_unusable_ticks"])
        self.assertEqual(1, counters["codex_homes_admissible_now"])
        incident = state["incidents"][self.daemon.incident_id(
            "codex", "fleet", "fleet-unusable"
        )]
        self.assertEqual("resolved", incident["status"])

    def test_expired_codex_latch_remains_diagnostic_exhausted_until_proven(self):
        home = self.codex_home("codex-expired-diagnostic", "expired-diagnostic")
        home_id = str(home.resolve())
        config = {"homes": [home_id], "invisibleThresholdSeconds": 0}
        reset_at = 9999.0
        state = self.daemon.default_state()
        state["providers"]["codex"]["exhausted"] = {
            home_id: {
                "observedAt": 9800.0,
                "reason": "usage-limit",
                "resetAt": reset_at,
                "generation": 1,
            },
        }
        cached = self.daemon.AccountSnapshot(
            home_id, (self.daemon.Window(
                "weekly", 10.0, self.daemon.WindowKind.WEEKLY,
            ),), 9990.0, probe_error="HTTP 429", probe_succeeded_at=9990.0,
            probe_started_at=9700.0, probe_allowed=True,
        )
        before_reset = self.daemon.ProviderSnapshot("codex", home_id, (cached,))
        after_reset = self.daemon.ProviderSnapshot("codex", home_id, (cached,))

        self.daemon.scan_unusable_codex_fleet(
            config, state, before_reset, 9998.0, self.log, False,
        )
        self.assertEqual({home_id: "exhausted"}, self.daemon._codex_home_admissibility_reasons(
            config, state, before_reset, 9998.0,
        ))
        self.daemon.scan_unusable_codex_fleet(
            config, state, after_reset, 10000.0, self.log, False,
        )

        self.assertTrue(self.daemon._codex_control_home_is_positively_unusable(
            home_id, state, after_reset, {"codex": config}, 10000.0,
        ))
        config_value = self.daemon.dataclasses.replace(
            self.daemon.policy_config(config, None, "codex"),
            require_five_hour=False,
        )
        self.assertFalse(self.daemon.codex_home_is_fresh_healthy(
            after_reset, self.daemon.evaluate_account(cached, config_value, 10000.0),
            self.daemon.policy_state(state["providers"]["codex"]), config_value, 10000.0,
        ))
        self.assertEqual({home_id: "latched-unproven"}, self.daemon._codex_home_admissibility_reasons(
            config, state, after_reset, 10000.0,
        ))
        self.assertEqual(0, state["operationalCounters"]["codex_homes_admissible_now"])
        incident = state["incidents"][self.daemon.incident_id(
            "codex", "fleet", "fleet-unusable"
        )]
        self.assertEqual("open", incident["status"])

        proven = self.daemon.AccountSnapshot(
            home_id, cached.windows, 10001.0, probe_succeeded_at=10001.0,
            probe_started_at=10000.5, probe_generation=1, probe_allowed=True,
        )
        recovered = self.daemon.ProviderSnapshot("codex", home_id, (proven,))
        self.daemon.scan_unusable_codex_fleet(
            config, state, recovered, 10001.0, self.log, False,
        )

        self.assertFalse(self.daemon._codex_control_home_is_positively_unusable(
            home_id, state, recovered, {"codex": config}, 10001.0,
        ))
        self.assertTrue(self.daemon.codex_home_is_fresh_healthy(
            recovered, self.daemon.evaluate_account(proven, config_value, 10001.0),
            self.daemon.policy_state(state["providers"]["codex"]), config_value, 10001.0,
        ))
        self.assertEqual({home_id: "admissible"}, self.daemon._codex_home_admissibility_reasons(
            config, state, recovered, 10001.0,
        ))
        self.assertEqual(1, state["operationalCounters"]["codex_homes_admissible_now"])
        self.assertEqual("resolved", incident["status"])


class TickControlLockSubprocessTests(SubswitchdTestCase):
    """Exercise the kernel flock across real processes, never a lock mock."""

    def test_collection_race_preserves_all_control_owned_state(self):
        self.config_root.mkdir(parents=True, exist_ok=True)
        home = (Path(self.tempdir.name) / "codex-home").resolve()
        home.mkdir(mode=0o700)
        auth = home / "auth.json"
        auth.write_text(
            json.dumps({"tokens": {
                "account_id": "acct-test", "access_token": "token-test",
            }}),
            encoding="utf-8",
        )
        os.chmod(auth, 0o600)
        config = {
            "enforce": False,
            "notify": False,
            "dailyProof": {"enabled": False},
            "alerts": {"rawClaudeProcesses": False},
            "claude": {
                "enabled": True,
                "identityGuard": False,
                "directFallback": False,
            },
            # Codex is deliberately disabled in the daemon tick: the control
            # exhaustion latch must survive without a Codex policy result.
            "codex": {"enabled": False, "homes": [str(home)]},
        }
        (self.config_root / "config.json").write_text(
            json.dumps(config), encoding="utf-8"
        )
        pointer = self.config_root / "codex-current"
        pointer.write_text(str(home) + "\n", encoding="utf-8")
        os.chmod(pointer, 0o600)
        (self.config_root / "state.json").write_text(
            json.dumps(self.daemon.default_state()), encoding="utf-8"
        )
        collection_started = Path(self.tempdir.name) / "collection-started"
        finish_collection = Path(self.tempdir.name) / "finish-collection"
        driver = """
import json
import os
import sys
import time
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.environ["SUBSWITCH_REPO_ROOT"])
from tests.network_guard_bootstrap import install_test_network_guard
install_test_network_guard()
sys.path.insert(0, os.environ["SUBSWITCH_DAEMON_DIR"])
import subswitchd as daemon

config = json.loads(daemon.CONFIG_PATH.read_text(encoding="utf-8"))
state = daemon.merge_state(daemon.load_json(daemon.STATE_PATH, {}))
started = Path(os.environ["SUBSWITCH_COLLECTION_STARTED"])
finish = Path(os.environ["SUBSWITCH_FINISH_COLLECTION"])

def slow_collection(*_args, **_kwargs):
    started.write_text("started\\n", encoding="utf-8")
    deadline = time.monotonic() + 20.0
    while not finish.exists():
        if time.monotonic() >= deadline:
            raise RuntimeError("parent did not release collection")
        time.sleep(0.01)
    return daemon.ProviderSnapshot("claude", "", tuple())

with patch.object(daemon, "scan_claude_panes", return_value=[]), \\
        patch.object(daemon, "collect_claude", side_effect=slow_collection), \\
        patch.object(daemon, "scan_invisible_claude_accounts"), \\
        patch.object(daemon, "scan_unusable_claude_fleet"):
    daemon.tick(
        config,
        state,
        False,
        daemon.Log(daemon.LOG_PATH),
        inventory_source=lambda: {},
    )
"""
        environment = os.environ.copy()
        environment["SUBSWITCH_CONFIG_HOME"] = str(self.config_root)
        environment["SUBSWITCH_REPO_ROOT"] = str(REPO_ROOT)
        environment["SUBSWITCH_DAEMON_DIR"] = str(DAEMON_DIR)
        environment["SUBSWITCH_COLLECTION_STARTED"] = str(collection_started)
        environment["SUBSWITCH_FINISH_COLLECTION"] = str(finish_collection)
        daemon_process = subprocess.Popen(
            [sys.executable, "-c", driver],
            env=environment,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.addCleanup(
            lambda: daemon_process.poll() is None and daemon_process.kill()
        )
        deadline = time.monotonic() + 20.0
        while not collection_started.exists() and daemon_process.poll() is None:
            if time.monotonic() >= deadline:
                daemon_process.kill()
                stdout, stderr = daemon_process.communicate()
                self.fail("daemon did not enter collection: %s" % (stderr or stdout))
            time.sleep(0.01)
        self.assertIsNone(daemon_process.poll(), "daemon exited during collection")

        def control(*command):
            return subprocess.run(
                [sys.executable, str(REPO_ROOT / "bin" / "subswitchctl"), *command],
                env=environment,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=20.0,
                check=False,
            )

        redirected = control("codex-home", "--record-stale-redirect")
        self.assertEqual(0, redirected.returncode, redirected.stderr)
        rotated = control("codex-rotate", "--exhausted", str(home))
        self.assertEqual(3, rotated.returncode, rotated.stderr)
        # The pointer's home is now mode-invalid AND latched exhausted, so the
        # shim's next lookup opens the fleet-availability incident.
        os.chmod(home, 0o750)
        refused = control("codex-home")
        self.assertEqual(1, refused.returncode, refused.stderr)
        os.chmod(home, 0o700)

        finish_collection.write_text("go\n", encoding="utf-8")
        stdout, stderr = daemon_process.communicate(timeout=60.0)
        self.assertEqual(0, daemon_process.returncode, stderr or stdout)

        saved = json.loads(
            (self.config_root / "state.json").read_text(encoding="utf-8")
        )
        self.assertEqual(
            1, saved["operationalCounters"]["shim_stale_home_redirected"]
        )
        incident = saved["incidents"][self.daemon.incident_id(
            "codex", "fleet", "availability"
        )]
        self.assertEqual("open", incident["status"])
        self.assertIn(str(home), saved["providers"]["codex"]["exhausted"])

    def test_failed_collection_consumes_bootstrap_before_next_tick(self):
        config = {
            "pollSeconds": 60,
            "notify": False,
            "claude": {"enabled": False},
            "codex": {"enabled": False},
        }
        observations = []
        clock = FakeSchedulerClock(1_000.0, 0.0, "bootstrap-test")

        def fake_tick(_config, state, *_args, **kwargs):
            observations.append((
                kwargs.get("bootstrap_probes"),
                state["daemonRuntime"]["probeBootstrapPending"],
                self.daemon.load_json(self.daemon.STATE_PATH, {})[
                    "daemonRuntime"
                ]["probeBootstrapPending"],
            ))
            if len(observations) == 1:
                raise RuntimeError("fixture collection failed")
            self.daemon.STOP_REQUESTED = True
            return {"at": "test", "enforce": False, "decisions": []}

        self.daemon.STOP_REQUESTED = False
        self.addCleanup(setattr, self.daemon, "STOP_REQUESTED", False)
        with patch.object(
            self.daemon, "ensure_config", return_value=config
        ), patch.object(
            self.daemon, "tick", side_effect=fake_tick
        ), patch.object(
            self.daemon.signal, "signal"
        ), patch.object(
            self.daemon, "next_poll_delay", return_value=0.01
        ), patch.object(
            self.daemon.time, "sleep", side_effect=clock.advance
        ):
            code = self.daemon.main([], clock=clock)

        self.assertEqual(0, code)
        self.assertEqual(
            [(True, False, False), (False, False, False)], observations
        )

    def test_pending_switch_is_durable_before_post_switch_scanners(self):
        now = 1_000.0
        state = self.daemon.default_state()
        self.config_root.mkdir(parents=True, exist_ok=True)
        self.daemon.atomic_write(
            self.daemon.STATE_PATH,
            json.dumps(state, indent=2, sort_keys=True) + "\n",
        )
        window = self.daemon.Window(
            "fiveHour", 10.0, self.daemon.WindowKind.FIVE_HOUR
        )
        snapshot = self.daemon.ProviderSnapshot("claude", "1", (
            self.daemon.AccountSnapshot("1", (window,), now, None),
            self.daemon.AccountSnapshot("2", (window,), now, None),
        ))
        result = self.daemon.PolicyResult(
            (self.daemon.SwitchDecision("claude", "fixture", "1", "2"),),
            self.daemon.PolicyState(),
            tuple(),
        )
        config = {
            "enforce": True,
            "notify": False,
            "dailyProof": {"enabled": False},
            "alerts": {"rawClaudeProcesses": False},
            "claude": {"enabled": True, "identityGuard": False},
            "codex": {"enabled": False},
        }
        with patch.object(
            self.daemon, "scan_claude_panes", return_value=[]
        ), patch.object(
            self.daemon, "collect_claude", return_value=snapshot
        ), patch.object(
            self.daemon, "evaluate", return_value=result
        ), patch.object(
            self.daemon, "execute_switch", return_value=True
        ), patch.object(
            self.daemon, "scan_invisible_claude_accounts",
            side_effect=RuntimeError("fixture scanner failed"),
        ):
            with self.assertRaisesRegex(RuntimeError, "fixture scanner failed"):
                self.daemon.tick(
                    config,
                    state,
                    False,
                    self.log,
                    clock=FakeSchedulerClock(now, 1.0),
                    inventory_source=lambda: {},
                )

        saved = self.daemon.merge_state(
            self.daemon.load_json(self.daemon.STATE_PATH, {})
        )
        self.assertEqual("2", saved["pendingSwitch"]["claude"]["target"])
        self.assertEqual(0, saved["pendingSwitch"]["claude"]["misses"])

    def test_real_daemon_process_reloads_control_counter_before_next_tick(self):
        self.config_root.mkdir(parents=True, exist_ok=True)
        home = (Path(self.tempdir.name) / "codex-home").resolve()
        home.mkdir(mode=0o700)
        auth = home / "auth.json"
        auth.write_text(
            json.dumps({"tokens": {
                "account_id": "acct-test", "access_token": "token-test",
            }}),
            encoding="utf-8",
        )
        os.chmod(auth, 0o600)
        config = {
            "enforce": False,
            "notify": False,
            "dailyProof": {"enabled": False},
            "alerts": {"rawClaudeProcesses": False},
            "claude": {"enabled": False},
            "codex": {"enabled": False, "homes": [str(home)]},
        }
        (self.config_root / "config.json").write_text(
            json.dumps(config), encoding="utf-8"
        )
        pointer = self.config_root / "codex-current"
        pointer.write_text(str(home) + "\n", encoding="utf-8")
        os.chmod(pointer, 0o600)
        (self.config_root / "state.json").write_text(
            json.dumps(self.daemon.default_state()), encoding="utf-8"
        )
        first_tick = Path(self.tempdir.name) / "first-tick-finished"
        continue_tick = Path(self.tempdir.name) / "continue-second-tick"
        driver = """
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, os.environ["SUBSWITCH_DAEMON_DIR"])
import subswitchd as daemon

class FastClock:
    boot_id = "subswitch-state-reload-test"

    def __init__(self):
        self.wall = 1000.0
        self.mono = 0.0

    def now_wall(self):
        self.wall += 60.0
        return self.wall

    def now_mono(self):
        self.mono += 1.0
        return self.mono

real_tick = daemon.tick
ticks = {"count": 0}
def synchronized_tick(*args, **kwargs):
    result = real_tick(*args, **kwargs)
    ticks["count"] += 1
    if ticks["count"] == 1:
        Path(os.environ["SUBSWITCH_FIRST_TICK"]).write_text(
            "done\\n", encoding="utf-8"
        )
        deadline = time.monotonic() + 10.0
        while not Path(os.environ["SUBSWITCH_CONTINUE_TICK"]).exists():
            if time.monotonic() >= deadline:
                raise RuntimeError("parent did not release second tick")
            time.sleep(0.01)
    elif ticks["count"] == 2:
        daemon.STOP_REQUESTED = True
    return result

daemon.tick = synchronized_tick
daemon.next_poll_delay = lambda *_args: 0.01
raise SystemExit(daemon.main([], clock=FastClock(), inventory_source=lambda: {}))
"""
        environment = os.environ.copy()
        environment["SUBSWITCH_CONFIG_HOME"] = str(self.config_root)
        environment["SUBSWITCH_DAEMON_DIR"] = str(DAEMON_DIR)
        environment["SUBSWITCH_FIRST_TICK"] = str(first_tick)
        environment["SUBSWITCH_CONTINUE_TICK"] = str(continue_tick)
        process = subprocess.Popen(
            [sys.executable, "-c", driver],
            env=environment,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.addCleanup(lambda: process.poll() is None and process.kill())
        deadline = time.monotonic() + 10.0
        while not first_tick.exists() and process.poll() is None:
            if time.monotonic() >= deadline:
                process.kill()
                stdout, stderr = process.communicate()
                self.fail("daemon did not finish first tick: %s" % (stderr or stdout))
            time.sleep(0.01)
        self.assertIsNone(process.poll(), "daemon exited before control command")

        control = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "bin" / "subswitchctl"),
                "codex-home",
                "--record-stale-redirect",
            ],
            env=environment,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=10.0,
            check=False,
        )
        self.assertEqual(0, control.returncode, control.stderr)
        self.assertEqual(str(home) + "\n", control.stdout)
        continue_tick.write_text("go\n", encoding="utf-8")
        stdout, stderr = process.communicate(timeout=30.0)
        self.assertEqual(0, process.returncode, stderr or stdout)

        saved = json.loads(
            (self.config_root / "state.json").read_text(encoding="utf-8")
        )
        self.assertEqual(
            1, saved["operationalCounters"]["shim_stale_home_redirected"]
        )

    def test_persistence_rejects_forged_closed_and_stale_capabilities(self):
        state = self.daemon.default_state()

        forged = object.__new__(self.daemon.ControlLock)
        closed = self.daemon.acquire_control_lock()
        closed._handle.close()
        stale = self.daemon.acquire_control_lock()
        stale.release()

        for capability in (forged, closed, stale):
            with self.subTest(capability=capability), patch.object(
                self.daemon, "acquire_control_lock",
                wraps=self.daemon.acquire_control_lock,
            ) as acquire:
                with self.assertRaisesRegex(RuntimeError, "capability"):
                    self.daemon._persist_delivery_state(state, control_lock=capability)
            acquire.assert_not_called()

    def test_closed_and_reused_fd_is_not_a_live_capability(self):
        capability = self.daemon.acquire_control_lock()
        fd = capability._fd
        replacement = Path(self.tempdir.name) / "replacement.lock"
        os.close(fd)
        replacement_fd = os.open(replacement, os.O_CREAT | os.O_RDWR, 0o600)
        self.assertEqual(fd, replacement_fd)
        try:
            self.assertFalse(capability.is_held())
        finally:
            # release() owns the saved file object, whose fd now denotes the
            # replacement. It invalidates the capability and closes that fd.
            capability.release()
        self.assertTrue(capability._handle.closed)
        self.assertNotIn(id(capability), self.daemon._CONTROL_LOCK_REGISTRY)

    def test_acquire_release_cycles_leave_no_registered_capabilities(self):
        for _ in range(1000):
            capability = self.daemon.acquire_control_lock()
            self.assertTrue(capability.is_held())
            capability.release()
            self.assertFalse(capability.is_held())
        self.assertEqual({}, self.daemon._CONTROL_LOCK_REGISTRY)

    def test_tick_releases_control_lock_after_deliverable_open(self):
        config_home = Path(self.tempdir.name) / "subprocess-config"
        config_home.mkdir()
        (config_home / "config.json").write_text(json.dumps({
            "probing": {
                "directMinIntervalSeconds": 900,
                "http429BackoffSeconds": 3600,
            },
        }))
        script = """
import json, os, sys
sys.path.insert(0, os.environ['DAEMON_DIR'])
import subswitchd as d
d._whatsapp_alert = lambda *args: True
config = {'enforce': False, 'notify': True, 'dailyProof': {'enabled': False},
          'alerts': {'rawClaudeProcesses': True},
          'claude': {'enabled': False}, 'codex': {'enabled': False}}
d.tick(config, d.default_state(), False, d.Log(d.LOG_PATH), inventory_source=lambda: {
    '7': {'claude': True, 'raw': True, 'parent': None}})
state = d.load_json(d.STATE_PATH, {})
assert len(state['incidents']) == 1
assert next(iter(state['incidents'].values()))['openSent'] is True
"""
        env = dict(os.environ, SUBSWITCH_CONFIG_HOME=str(config_home), DAEMON_DIR=str(DAEMON_DIR))
        started = time.monotonic()
        completed = subprocess.run(
            [sys.executable, "-c", script], env=env, capture_output=True,
            text=True, timeout=30,
        )
        tick_elapsed = time.monotonic() - started
        self.assertEqual(0, completed.returncode, completed.stderr)
        self.assertLess(tick_elapsed, 30.0)
        persisted = json.loads((config_home / "state.json").read_text())
        incident = next(iter(persisted["incidents"].values()))
        self.assertEqual("open", incident["status"])
        self.assertTrue(incident["openSent"])

        started = time.monotonic()
        control = subprocess.run(
            [
                sys.executable, str(REPO_ROOT / "bin" / "subswitchctl"),
                "probe-admit", "--provider", "claude", "--slot", "1",
                "--kind", "usage",
            ],
            env=env, capture_output=True, text=True, timeout=5,
        )
        control_elapsed = time.monotonic() - started
        self.assertEqual(0, control.returncode, control.stderr)
        self.assertLess(control_elapsed, 5.0)

    def test_direct_observation_and_snapshot_are_atomic_for_concurrent_codex_home(self):
        config_home = Path(self.tempdir.name) / "atomic-control-config"
        config_home.mkdir()
        home = (Path(self.tempdir.name) / "atomic-codex-home").resolve()
        home.mkdir()
        os.chmod(home, 0o700)
        auth = home / "auth.json"
        auth.write_text(json.dumps({
            "tokens": {
                "account_id": "acct-test",
                "access_token": "token-test",
            }
        }), encoding="utf-8")
        os.chmod(auth, 0o600)
        config = {
            "enforce": False,
            "notify": False,
            "host": {"role": "server"},
            "probing": {"directMinIntervalSeconds": 900},
            "dailyProof": {"enabled": False},
            "alerts": {"rawClaudeProcesses": False},
            "claude": {"enabled": False},
            "codex": {
                "enabled": True,
                "homes": [str(home)],
                "configGuard": False,
                "computerUseCanary": False,
                "planGuard": False,
                "invisibleThresholdSeconds": 300,
                "deadAuthNotify": False,
                "walledProcessNotify": False,
            },
        }
        (config_home / "config.json").write_text(json.dumps(config), encoding="utf-8")
        pointer = config_home / "codex-current"
        pointer.write_text(str(home) + "\n", encoding="utf-8")
        os.chmod(pointer, 0o600)
        (config_home / "state.json").write_text(
            json.dumps(self.daemon.default_state()), encoding="utf-8"
        )
        marker = Path(self.tempdir.name) / "tick-holds-control-lock"
        release = Path(self.tempdir.name) / "release-tick"
        driver = r'''
import json
import os
import sys
import time
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.environ["SUBSWITCH_REPO_ROOT"])
from tests.network_guard_bootstrap import install_test_network_guard
install_test_network_guard()
sys.path.insert(0, os.environ["SUBSWITCH_DAEMON_DIR"])
import subswitchd as daemon

config = json.loads(Path(daemon.CONFIG_PATH).read_text(encoding="utf-8"))
state = daemon.merge_state(daemon.load_json(daemon.STATE_PATH, {}))
marker = Path(os.environ["SUBSWITCH_TICK_MARKER"])
release = Path(os.environ["SUBSWITCH_TICK_RELEASE"])

class Response:
    def read(self):
        return json.dumps({"rate_limit": {
            "allowed": True,
            "primary_window": {
                "used_percent": 93.0,
                "limit_window_seconds": 604800,
            },
        }}).encode("utf-8")
    def __enter__(self):
        return self
    def __exit__(self, *args):
        return False

real_daily_proof = daemon.maybe_send_daily_proof
def pause_with_lock(*args, **kwargs):
    real_daily_proof(*args, **kwargs)
    marker.write_text("held\n", encoding="utf-8")
    deadline = time.monotonic() + 10.0
    while not release.exists():
        if time.monotonic() >= deadline:
            raise RuntimeError("parent did not release tick barrier")
        time.sleep(0.01)

with patch.object(daemon, "scan_codex_panes", return_value=[]), \
        patch.object(daemon.urllib.request, "urlopen", return_value=Response()), \
        patch.object(daemon, "maybe_send_daily_proof", side_effect=pause_with_lock):
    daemon.tick(config, state, False, daemon.Log(daemon.LOG_PATH),
                force_probes=True, inventory_source=lambda: {})
'''
        environment = dict(
            os.environ,
            SUBSWITCH_CONFIG_HOME=str(config_home),
            SUBSWITCH_DAEMON_DIR=str(DAEMON_DIR),
            SUBSWITCH_REPO_ROOT=str(REPO_ROOT),
            SUBSWITCH_TICK_MARKER=str(marker),
            SUBSWITCH_TICK_RELEASE=str(release),
        )
        process = subprocess.Popen(
            [sys.executable, "-c", driver], env=environment, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        deadline = time.monotonic() + 10.0
        while not marker.exists() and process.poll() is None:
            if time.monotonic() >= deadline:
                process.kill()
                stdout, stderr = process.communicate()
                self.fail("tick did not reach locked barrier: %s" % (stderr or stdout))
            time.sleep(0.01)
        self.assertIsNone(process.poll())

        control = subprocess.Popen(
            [sys.executable, str(REPO_ROOT / "bin" / "subswitchctl"), "codex-home"],
            env=environment, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        time.sleep(0.1)
        self.assertIsNone(control.poll(), "codex-home did not wait for tick lock")
        release.write_text("go\n", encoding="utf-8")
        stdout, stderr = process.communicate(timeout=30.0)
        self.assertEqual(0, process.returncode, stderr or stdout)
        control_stdout, control_stderr = control.communicate(timeout=30.0)
        self.assertEqual(0, control.returncode, control_stderr)
        self.assertEqual(str(home) + "\n", control_stdout)

        saved = json.loads((config_home / "state.json").read_text(encoding="utf-8"))
        ledger = saved["probeLedger"]["codex"][str(home)]
        snapshot = saved["snapshots"]["codex"]["accounts"][0]
        self.assertEqual("direct", ledger["source"])
        self.assertEqual(93.0, ledger["windows"][0]["used_percent"])
        self.assertEqual(93.0, snapshot["windows"][0]["used_percent"])

    def test_three_post_acquisition_failures_persist_alert_without_deadlock(self):
        config_home = Path(self.tempdir.name) / "subprocess-failure-config"
        config_home.mkdir()
        script = """
import os, sys
from unittest.mock import patch
sys.path.insert(0, os.environ['DAEMON_DIR'])
import subswitchd as d
d._whatsapp_alert = lambda *args: True
config = {'enforce': False, 'notify': True, 'pollSeconds': 1,
          'dailyProof': {'enabled': False}, 'alerts': {'rawClaudeProcesses': False},
          'claude': {'enabled': False}, 'codex': {'enabled': False}}
calls = 0
def fail_after_lock(*args, **kwargs):
    global calls
    calls += 1
    if calls == 3:
        d.STOP_REQUESTED = True
    raise RuntimeError('injected post-acquisition failure')
with patch.object(d, 'ensure_config', return_value=config), \
     patch.object(d, 'normalized_poll_seconds', return_value=0.01), \
     patch.object(d, 'next_poll_delay', return_value=0.0), \
     patch.object(d, 'reconcile_plan_incidents', side_effect=fail_after_lock):
    assert d.main([]) == 0
state = d.load_json(d.STATE_PATH, {})
incident = state['incidents'][d.incident_id('daemon', 'tick', 'tick-failure')]
assert incident['status'] == 'open'
assert incident['openSent'] is True
assert calls == 3
"""
        env = dict(
            os.environ,
            SUBSWITCH_CONFIG_HOME=str(config_home),
            DAEMON_DIR=str(DAEMON_DIR),
        )
        completed = subprocess.run(
            [sys.executable, "-c", script], env=env, capture_output=True,
            text=True, timeout=30,
        )
        self.assertEqual(0, completed.returncode, completed.stderr)

        started = time.monotonic()
        control = subprocess.run(
            [
                sys.executable, str(REPO_ROOT / "bin" / "subswitchctl"),
                "probe-admit", "--provider", "claude", "--slot", "1",
                "--kind", "usage",
            ],
            env=env, capture_output=True, text=True, timeout=5,
        )
        self.assertEqual(0, control.returncode, control.stderr)
        self.assertLess(time.monotonic() - started, 5.0)

    def test_collision_reconcile_opens_resolves_and_counts_non_active_lifecycles(self):
        state = self.daemon.default_state()
        observation = {
            "provider": "codex", "subject": "/h/duplicate",
            "detail": "duplicate account", "command": "inspect", "active": False,
        }
        with self.capture_alert_deliveries() as (messages, _commands):
            state["identityCollisions"] = {"duplicate": observation}
            self.daemon._reset_alert_budget()
            self.daemon.reconcile_identity_collision_incidents(
                state, 10000.0, self.log, True,
            )
            state["identityCollisions"] = {}
            self.daemon.reconcile_identity_collision_incidents(
                state, 10060.0, self.log, True,
            )
            self.daemon._reset_alert_budget()
            state["identityCollisions"] = {"duplicate": observation}
            self.daemon.reconcile_identity_collision_incidents(
                state, 10120.0, self.log, True,
            )
        self.assertEqual(["OPEN", "RESOLVE", "OPEN"], [
            message.split("event=", 1)[1].split()[0] for message in messages
        ])
        self.assertEqual(
            2, state["operationalCounters"]["non_active_identity_collisions"]
        )

    def test_tick_delivers_plan_and_collision_incidents_after_i20_execute(self):
        first = self.codex_home("codex-one", "same")
        second = self.codex_home("codex-two", "other")
        active, healthy = str(first.resolve()), str(second.resolve())
        snapshot = self.daemon.ProviderSnapshot("codex", active, (
            self.daemon.AccountSnapshot(active, (), None, "duplicate of %s" % healthy),
            self.daemon.AccountSnapshot(
                healthy,
                (self.daemon.Window("weekly", 10.0, self.daemon.WindowKind.WEEKLY),),
                10000.0, probe_succeeded_at=10000.0, probe_allowed=True,
            ),
        ))
        state = self.daemon.default_state()
        sequence = []
        real_plan = self.daemon.reconcile_plan_incidents
        real_collision = self.daemon.reconcile_identity_collision_incidents

        def discover(*_args, **_kwargs):
            state["identityCollisions"] = {"duplicate": {
                "provider": "codex", "subject": active, "detail": "collision",
                "command": "inspect", "active": True,
            }}
            return {active: "duplicate of %s" % healthy}

        def collect(*_args, **_kwargs):
            sequence.append("collection")
            state["planObservations"] = {"plan": {
                "action": "open", "provider": "codex", "subject": active,
                "detail": "plan downgraded", "command": "relogin", "resetAt": None,
            }}
            return snapshot

        def execute(*_args, **_kwargs):
            sequence.append("execute")
            return True

        def plan(*args, **kwargs):
            sequence.append("plan-incident")
            return real_plan(*args, **kwargs)

        def collision(*args, **kwargs):
            sequence.append("collision-incident")
            return real_collision(*args, **kwargs)

        config = {
            "enforce": True, "notify": True,
            "alerts": {"rawClaudeProcesses": False},
            "dailyProof": {"enabled": False},
            "claude": {"enabled": False},
            "codex": {"enabled": True, "homes": [active, healthy],
                      "watcher": {"autoResume": False}},
        }
        with self.capture_alert_deliveries() as (messages, _commands), \
             patch.object(self.daemon, "scan_codex_panes", return_value=[]), \
             patch.object(self.daemon, "guard_codex_identities", side_effect=discover), \
             patch.object(self.daemon, "collect_codex", side_effect=collect), \
             patch.object(self.daemon, "codex_active_home", return_value=active), \
             patch.object(self.daemon, "execute_codex_switch", side_effect=execute), \
             patch.object(self.daemon, "reconcile_plan_incidents", side_effect=plan), \
             patch.object(self.daemon, "reconcile_identity_collision_incidents", side_effect=collision), \
             patch.object(self.daemon, "scan_dead_codex_auth"), \
             patch.object(self.daemon, "scan_unusable_codex_fleet"), \
             patch.object(self.daemon, "scan_walled_codex_processes"), \
             patch.object(self.daemon, "scan_unlanded_switches"):
            self.daemon.tick(
                config, state, False, self.log,
                clock=FakeSchedulerClock(10000.0, 10.0),
                inventory_source=self.inventory_source,
            )
        self.assertEqual(
            ["collection", "execute", "plan-incident", "collision-incident"],
            sequence,
        )
        self.assertEqual(["plan-tier", "identity-collision"], [
            message.split("kind=", 1)[1].split()[0] for message in messages
        ])

    def test_claude_invisibility_scanner_is_exactly_open_then_resolve(self):
        state = self.daemon.default_state()
        state["claudeIdentities"] = {"1": {"email": "one@example.test"}}
        unavailable = self.daemon.ProviderSnapshot("claude", "1", (
            self.daemon.AccountSnapshot(
                "1", (), None, "missing policy usage windows",
                probe_error="incomplete response",
            ),
        ))
        healthy = self.daemon.ProviderSnapshot("claude", "1", (
            self.daemon.AccountSnapshot(
                "1", (self.daemon.Window(
                    "weekly", 10.0, self.daemon.WindowKind.WEEKLY,
                ),), 32000.0,
            ),
        ))
        config = {"invisibleThresholdSeconds": 0, "staleMaxSeconds": 900}
        with self.capture_alert_deliveries() as (messages, _commands):
            self.daemon.scan_invisible_claude_accounts(
                config, state, unavailable, 10000.0, self.log, True,
            )
            self.daemon.scan_invisible_claude_accounts(
                config, state, unavailable, 10000.0 + 6 * 3600, self.log, True,
            )
            self.daemon.scan_invisible_claude_accounts(
                config, state, healthy, 32000.0, self.log, True,
            )
        self.assertEqual(["OPEN"], [
            message.split("event=", 1)[1].split()[0] for message in messages
        ])
        incident = state["incidents"][self.daemon.incident_id(
            "claude", "1", "account-unusable"
        )]
        self.assertEqual("resolved", incident["status"])
        self.assertEqual(32000.0, incident["resolvedAt"])

    def test_codex_fleet_scanner_is_exactly_open_then_resolve(self):
        home = self.codex_home("codex-fleet", "fleet")
        home_id = str(home.resolve())
        state = self.daemon.default_state()
        unavailable = self.daemon.ProviderSnapshot("codex", home_id, (
            self.daemon.AccountSnapshot(home_id, (self.daemon.Window(
                "weekly", 100.0, self.daemon.WindowKind.WEEKLY,
            ),), 10000.0),
        ))
        healthy = self.daemon.ProviderSnapshot("codex", home_id, (
            self.daemon.AccountSnapshot(
                home_id, (self.daemon.Window(
                    "weekly", 10.0, self.daemon.WindowKind.WEEKLY,
                ),), 32000.0,
                probe_succeeded_at=32000.0,
                probe_allowed=True,
            ),
        ))
        config = {"homes": [home_id], "invisibleThresholdSeconds": 0,
                  "staleMaxSeconds": 900}
        with self.capture_alert_deliveries() as (messages, _commands):
            self.daemon.scan_unusable_codex_fleet(
                config, state, unavailable, 10000.0, self.log, True,
            )
            self.daemon.scan_unusable_codex_fleet(
                config, state, unavailable, 10000.0 + 6 * 3600, self.log, True,
            )
            self.daemon.scan_unusable_codex_fleet(
                config, state, healthy, 32000.0, self.log, True,
            )
        self.assertEqual(["OPEN", "RESOLVE"], [
            message.split("event=", 1)[1].split()[0] for message in messages
        ])

    def test_codex_auth_scanner_is_exactly_open_then_resolve(self):
        home = self.codex_home("codex-auth", "auth")
        home_id = str(home.resolve())
        state = self.daemon.default_state()
        dead = self.daemon.ProviderSnapshot("codex", home_id, (
            self.daemon.AccountSnapshot(home_id, (), None, "auth-401"),
        ))
        healthy = self.daemon.ProviderSnapshot("codex", home_id, (
            self.daemon.AccountSnapshot(
                home_id, (self.daemon.Window(
                    "weekly", 10.0, self.daemon.WindowKind.WEEKLY,
                ),), 32000.0,
            ),
        ))
        config = {"homes": [home_id], "deadAuthNotify": True}
        with self.capture_alert_deliveries() as (messages, _commands):
            self.daemon.scan_dead_codex_auth(
                config, state, dead, 10000.0, self.log, True,
            )
            self.daemon.scan_dead_codex_auth(
                config, state, dead, 10000.0 + 6 * 3600, self.log, True,
            )
            self.daemon.scan_dead_codex_auth(
                config, state, healthy, 32000.0, self.log, True,
            )
        self.assertEqual(["OPEN", "RESOLVE"], [
            message.split("event=", 1)[1].split()[0] for message in messages
        ])

    def test_429_in_error_or_probe_error_freezes_all_account_incidents(self):
        home = self.codex_home("codex-pressure", "pressure")
        home_id = str(home.resolve())
        state = self.daemon.default_state()
        claude = self.daemon.ProviderSnapshot("claude", "1", (
            self.daemon.AccountSnapshot(
                "1", (), None, "missing windows", probe_error="HTTP 429",
            ),
        ))
        codex = self.daemon.ProviderSnapshot("codex", home_id, (
            self.daemon.AccountSnapshot(
                home_id, (), None, "refresh token revoked", probe_error="HTTP 429",
            ),
        ))
        with self.capture_alert_deliveries() as (messages, _commands):
            self.daemon.scan_invisible_claude_accounts(
                {"invisibleThresholdSeconds": 0}, state, claude,
                10000.0, self.log, True,
            )
            self.daemon.scan_unusable_codex_fleet(
                {"homes": [home_id], "invisibleThresholdSeconds": 0}, state,
                codex, 10000.0, self.log, True,
            )
            self.daemon.scan_dead_codex_auth(
                {"homes": [home_id]}, state, codex, 10000.0, self.log, True,
            )
        self.assertEqual([], messages)
        self.assertEqual({}, state["incidents"])

    def test_held_direct_429_does_not_become_account_unusable_when_diagnostic_ages_out(self):
        now = 10000.0
        state = self.daemon.default_state()
        state["probeLedger"]["claude"]["1"] = {
            "reason": "http-429",
            "call_outcomes": {"direct": {
                "reason": "http-429", "clock": {"wall": now - 1200},
            }},
            "throttle_429_at": now - 1200,
            "throttle_until_wall": now + 2400,
        }
        stale = self.daemon.ProviderSnapshot("claude", "1", (
            self.daemon.AccountSnapshot(
                "1", (), now - 1800, "usageStatus=identity-unverified",
                probe_error="direct probe skipped: backoff",
                credential_usable=True,
            ),
        ))
        config = {"invisibleThresholdSeconds": 0}
        self.daemon.scan_invisible_claude_accounts(
            config, state, stale, now, self.log, notifications_enabled=False,
        )
        self.assertNotIn("1", state["claudeInvisible"])
        self.assertNotIn(
            self.daemon.incident_id("claude", "1", "account-unusable"),
            state["incidents"],
        )

        self.daemon.scan_invisible_claude_accounts(
            config, state, stale, now + 2401, self.log,
            notifications_enabled=False,
        )
        self.assertEqual(now + 2401, state["claudeInvisible"]["1"]["since"])


class VisibilityGuardsTests(SubswitchdTestCase):
    def _result(self, *evaluations):
        return self.daemon.PolicyResult((), self.daemon.PolicyState(), evaluations)

    def _snapshot(self, active="1", observed_at=1000.0):
        window = self.daemon.Window("fiveHour", 10.0, self.daemon.WindowKind.FIVE_HOUR)
        return self.daemon.ProviderSnapshot("claude", active, (
            self.daemon.AccountSnapshot("1", (window,), observed_at, None),
            self.daemon.AccountSnapshot("2", (window,), observed_at, None),
        ))

    def _healthy(self, account_id):
        return self.daemon.AccountEvaluation(account_id, True, 0.1, 10.0, False,
                                             five_hour_percent=10.0)

    def test_empty_inputs_skip_observational_guards_without_raising(self):
        state = self.daemon.default_state()
        empty_snapshot = self.daemon.ProviderSnapshot("claude", "", ())
        self.daemon.evaluate_visibility_guards(
            state, {}, empty_snapshot, self._result(), [], False,
            1000.0, self.log, False,
        )
        self.assertEqual(
            4, state["visibilityGuards"]["counters"]["guard_skipped"],
        )
        self.assertEqual({}, state["incidents"])

    def test_missing_credentials_file_skips_token_guard_silently(self):
        state = self.daemon.default_state()
        missing_home = Path(self.tempdir.name) / "missing-credentials"
        self.daemon.evaluate_visibility_guards(
            state, {"homes": [str(missing_home)]}, self._snapshot(),
            self._result(self._healthy("1")), [], False, 1000.0, self.log, False,
        )
        self.assertEqual(
            1, state["visibilityGuards"]["counters"]["guard_skipped"],
        )
        self.assertFalse(self.log.path.exists())

    def test_unexpected_guard_error_is_counted_and_never_escapes(self):
        state = self.daemon.default_state()
        with patch.object(self.daemon, "rank_healthy_accounts", side_effect=RuntimeError("boom")):
            self.daemon.evaluate_visibility_guards(
                state, {"homes": []}, self._snapshot(), self._result(self._healthy("1")),
                [], False, 1000.0, self.log, False,
            )
        self.assertEqual(
            1, state["visibilityGuards"]["counters"]["guard_skipped"],
        )
        self.assertIn("VISIBILITY GUARD: skipped: boom", self.log.path.read_text())

    def test_pointer_off_rank_counts_opens_once_and_resolves_when_pointer_matches(self):
        state = self.daemon.default_state()
        result = self._result(self._healthy("1"), self._healthy("2"))
        self.daemon.evaluate_visibility_guards(
            state, {"homes": []}, self._snapshot("2"), result, [], False,
            1000.0, self.log, False,
        )
        self.daemon.evaluate_visibility_guards(
            state, {"homes": []}, self._snapshot("2"), result, [], False,
            4600.0, self.log, False,
        )
        incident = state["incidents"][self.daemon.incident_id("claude", "fleet", "pointer-off-rank")]
        self.assertEqual("open", incident["status"])
        self.assertIn("rank-1 account 1", incident["detail"])
        self.assertEqual("cswap switch 1 --json", incident["operatorCommand"])
        self.assertEqual(2, state["visibilityGuards"]["counters"]["pointer_off_rank"])
        self.config_root.mkdir(parents=True, exist_ok=True)
        self.daemon.STATE_PATH.write_text(json.dumps(state), encoding="utf-8")
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            self.assertEqual(0, self.daemon.main(["--status"]))
        self.assertIn('"pointer_off_rank": 2', stdout.getvalue())
        self.daemon.evaluate_visibility_guards(
            state, {"homes": []}, self._snapshot("1"), result, [], False,
            4660.0, self.log, False,
        )
        self.assertEqual("resolved", incident["status"])

    def test_usage_stale_counts_successful_direct_observations_and_resolves_fresh(self):
        state = self.daemon.default_state()
        state["probeLedger"] = {"claude": {"1": {
            "observed_at": 1.0, "source": "direct", "direct_reason": "success",
            "call_outcomes": {"direct": {"reason": "success"}},
        }}}
        self.daemon.evaluate_visibility_guards(
            state, {"homes": []}, self._snapshot(observed_at=1.0), self._result(self._healthy("1")),
            [], False, 2000.0, self.log, False,
        )
        incident = state["incidents"][self.daemon.incident_id("claude", "1", "usage-stale")]
        self.assertEqual("open", incident["status"])
        self.assertEqual(1, state["visibilityGuards"]["counters"]["usage_stale"])
        state["probeLedger"]["claude"]["1"]["observed_at"] = 1000.0
        self.daemon.evaluate_visibility_guards(
            state, {"homes": []}, self._snapshot(observed_at=1000.0), self._result(self._healthy("1")),
            [], False, 1001.0, self.log, False,
        )
        self.assertEqual("resolved", incident["status"])

    def test_walled_no_target_opens_after_three_minutes_and_resolves_on_landing(self):
        state = self.daemon.default_state()
        walled = ["%7", "%8"]
        result = self._result(
            self.daemon.AccountEvaluation("1", True, float("inf"), 100.0, True,
                                         five_hour_percent=100.0, universal_blocked=True),
            self.daemon.AccountEvaluation("2", True, float("inf"), 100.0, True,
                                         five_hour_percent=100.0, universal_blocked=True),
        )
        hits = [{"pane": pane, "home": "/tmp/home-%s" % pane} for pane in walled]
        self.daemon.evaluate_visibility_guards(
            state, {"homes": []}, self._snapshot(), result, hits, False,
            1000.0, self.log, False,
        )
        self.daemon.evaluate_visibility_guards(
            state, {"homes": []}, self._snapshot(), result, hits, False,
            1180.0, self.log, False,
        )
        incident = state["incidents"][self.daemon.incident_id("claude", "fleet", "walled-no-target")]
        self.assertEqual("open", incident["status"])
        self.assertIn("%7, %8", incident["detail"])
        self.assertIn("all candidates walled", incident["detail"])
        self.assertEqual(2, state["visibilityGuards"]["counters"]["walled_no_target"])
        self.daemon.evaluate_visibility_guards(
            state, {"homes": []}, self._snapshot(), result, hits, True,
            1240.0, self.log, False,
        )
        self.assertEqual("resolved", incident["status"])

    def test_token_family_expiring_uses_roster_home_and_resolves_after_relogin(self):
        home = Path(self.tempdir.name) / "claude-home"
        home.mkdir()
        credential = home / ".credentials.json"
        credential.write_text(json.dumps({"claudeAiOauth": {
            "email": "soon@example.test", "refreshTokenExpiresAt": 1000.0 + 3600,
        }}), encoding="utf-8")
        credential.chmod(0o600)
        state = self.daemon.default_state()
        self.daemon.evaluate_visibility_guards(
            state, {"homes": [str(home)]}, self._snapshot(), self._result(self._healthy("1")),
            [], False, 1000.0, self.log, False,
        )
        incident = state["incidents"][self.daemon.incident_id("claude", "1", "token-family-expiring")]
        self.assertEqual("open", incident["status"])
        self.assertIn("soon@example.test", incident["operatorCommand"])
        self.assertEqual(1000.0 + 3600, state["visibilityGuards"]["soonestTokenExpiry"])
        proof = self.daemon.daily_proof_line(
            {"dailyProof": {}}, state, {}, {}, "claude", 1000.0, "1970-01-01"
        )
        self.assertIn("te=1970-01-01", proof)
        credential.write_text(json.dumps({"claudeAiOauth": {
            "email": "soon@example.test", "refreshTokenExpiresAt": 1000.0 + 3 * 86400,
        }}), encoding="utf-8")
        self.daemon.evaluate_visibility_guards(
            state, {"homes": [str(home)]}, self._snapshot(), self._result(self._healthy("1")),
            [], False, 1001.0, self.log, False,
        )
        self.assertEqual("resolved", incident["status"])

    def test_resume_full_session_dialog_is_a_negative_wall_signature(self):
        capture = (
            "Resuming the full session will consume a substantial portion of your usage limits.\n"
            "We recommend starting a new session instead.\n❯\n"
        )
        self.assertIsNone(self.daemon._claude_wall_match(capture))
        self.assertFalse(self.daemon.is_usage_limit_line(capture.splitlines()[0]))


class StoredClaudePlanTokenTests(SubswitchdTestCase):
    def test_stored_slot_plan_check_reads_the_store_token(self):
        """A drained roster home must not hide a usable stored account token."""

        now = 1_000.0
        active_home = Path(self.tempdir.name) / "active"
        drained_home = Path(self.tempdir.name) / "drained"
        for home in (active_home, drained_home):
            home.mkdir(mode=0o700)
        (drained_home / ".credentials.json").write_text(json.dumps({
            "claudeAiOauth": {"accessToken": "", "refreshToken": ""},
        }), encoding="utf-8")
        os.chmod(drained_home / ".credentials.json", 0o600)

        organization = "stored-org"
        email = "stored@example.test"
        digest = self.daemon.account_digest(organization, email)
        self.config_root.mkdir(mode=0o700)
        store = self.config_root / "claude-store"
        store.mkdir(mode=0o700)
        record = {
            "schemaVersion": 1,
            "digest": digest,
            "organizationUuid": organization,
            "email": email,
            "claudeAiOauth": {
                "accessToken": "stored-plan-token",
                "refreshToken": "stored-refresh-token",
                "expiresAt": now + 3_600.0,
            },
            "exclusiveOwnership": {
                "state": "store", "operationKind": "migrate",
                "operationId": "test-migration", "sourceHome": str(drained_home),
            },
        }
        store_path = store / (digest + ".json")
        store_path.write_text(json.dumps(record), encoding="utf-8")
        os.chmod(store_path, 0o600)

        state = self.daemon.default_state()
        state["claudeLaneAccounts"] = {
            digest: {
                "digest": digest, "email": email,
                "organizationUuid": organization, "location": "store",
            },
        }
        state["claudeLaneDrainedHomes"] = {
            str(drained_home): {
                "digest": digest, "email": email,
                "organizationUuid": organization, "status": "drained",
            },
        }
        stored_usage = {
            "fiveHour": {"pct": 0.0, "resetsAt": None},
            "sevenDay": {"pct": 34.0, "resetsAt": "2099-01-01T00:00:00Z"},
            "scoped": [{"name": "Fable", "pct": 24.0,
                        "resetsAt": "2099-01-01T00:00:00Z"}],
        }
        payload = {
            "schemaVersion": 1, "activeAccountNumber": 1,
            "accounts": [
                self.claude_payload()["accounts"][0],
                {"number": 2, "active": False, "email": email,
                 "organizationUuid": organization, "usageStatus": "stored",
                 "usageAgeSeconds": 0, "usage": stored_usage},
            ],
        }
        state["claudeTelemetry"] = {"at": now, "payload": payload}
        config = {
            "homes": [str(active_home), str(drained_home)],
            "directFallback": True, "planGuard": True, "identityGuard": False,
        }

        with patch.object(
            self.daemon, "_sync_claude_lane_bindings"
        ), patch.object(
            self.daemon, "_refresh_stored_claude_usage",
            return_value=(tuple(), None, False),
        ), patch.object(
            self.daemon, "_claude_plan_verdict",
            return_value=(self.daemon.PLAN_USABLE, {}),
        ) as plan:
            collected = self.daemon.collect_claude(
                config, now, self.log, state, telemetry=False,
                runtime_config={"host": {"role": "server"}}, probe_slots=("2",),
            )

        plan.assert_called_once()
        self.assertEqual("stored-plan-token", plan.call_args.args[0])
        result = self.daemon.evaluate(
            collected, self.daemon.PolicyState(),
            self.daemon.policy_config(config, {"host": {"role": "server"}}, "claude"),
            now,
        )
        _headroom, admissible = self.daemon.fable_reserve(result)
        self.assertIn("2", admissible)


class UsageLimitRegexTests(unittest.TestCase):
    def test_usage_limit_line_uses_the_exact_signature_table(self):
        from subswitchd import is_usage_limit_line
        for banner in (
            "You've hit your usage limit · resets 4:30pm (Europe/Berlin)",
            "You've hit your session limit · resets 4pm (UTC)",
            "└ You’ve hit your Fable 5 limit · resets 4:30pm (Europe/Berlin)",
        ):
            self.assertTrue(is_usage_limit_line(banner), banner)
        for prose in (
            "You've hit your usage limit",
            "You've reached your Fable 5 limit. Run /usage-credits to continue",
        ):
            self.assertFalse(is_usage_limit_line(prose), prose)


class UsageLimitDialogTests(SubswitchdTestCase):
    HOME = "/home/fixture/.claude-2"
    PANE = "%dialog"
    SESSION_ID = "11111111-1111-4111-8111-111111111111"

    def setUp(self):
        super().setUp()
        # Final dialog input re-reads the persisted root action gate rather
        # than trusting the caller's transient config.  Keep this offline
        # fixture on the supported enforce path so positive cases exercise
        # exact process/session authorization rather than an implicit shadow
        # rejection.
        self.config_root.mkdir(parents=True, exist_ok=True)
        self.daemon.CONFIG_PATH.write_text(json.dumps({
            "enforce": True,
            "watcher": {"resumeMode": "enforce", "nudgeMode": "enforce"},
            "claude": {"homes": [self.HOME], "laneMode": "enforce"},
        }), encoding="utf-8")
        self.capture = (FIXTURE_DIR / "claude-usage-limit-dialog-1028.txt").read_text(
            encoding="utf-8"
        )
        self.exact_dialog = (
            "  ⎿  You've hit your session limit · resets 3:40am (Europe/Berlin)\n"
            "     /usage-credits to finish what you’re working on.\n"
            "✻ Waiting for 1 background agent to finish\n"
            "▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔\n"
            "   What do you want to do?\n"
            "   ❯ 1. Stop and wait for limit to reset\n"
            "     2. Wait here, then continue automatically shortly\n"
            "     3. Switch to usage credits\n"
            "   Enter to confirm · Esc to cancel\n"
        )
        self.inventory = {
            "77": {
                "argv": ["claude", "--resume", self.SESSION_ID],
                "executable": "claude",
                "environment": ["CLAUDE_CONFIG_DIR=" + self.HOME],
                "parent": "1", "start_time": 123,
            }
        }

    def _scan(self, capture=None, state=None, candidates=None, now=None):
        capture = self.capture if capture is None else capture
        state = self.daemon.default_state() if state is None else state
        candidates = [] if candidates is None else candidates
        listing = (
            f"{self.PANE}\t77\tclaude\t400\tknown-session\tlive\t/work\t@1\t"
            "forge-shell known-session\n"
        )

        def command(arguments, **_kwargs):
            if arguments[0:2] == ["tmux", "list-panes"]:
                return 0, listing, ""
            if arguments[0:2] == ["tmux", "capture-pane"]:
                return 0, capture, ""
            raise AssertionError(arguments)

        info = {"home": self.HOME, "pids": ["77"], "claudePid": "77",
                "directChildPids": []}
        with patch.object(self.daemon, "run_command", side_effect=command), \
                patch.object(self.daemon, "_pane_claude_info", return_value=info), \
                patch.object(self.daemon, "refresh_forge_registry"), \
                patch.object(self.daemon, "claude_live_uuid", return_value=("argv", self.SESSION_ID)):
            hits = self.daemon.scan_claude_panes(
                state,
                now if now is not None else datetime(2026, 9, 7, 0, 0, tzinfo=timezone.utc).timestamp(),
                self.log, inventory_source=lambda: self.inventory,
                config={"homes": [self.HOME]}, pane_inventory=candidates,
            )
        return state, hits, candidates

    def test_dialog_is_recognized_wall_not_grammar_miss(self):
        state, hits, _candidates = self._scan(self.exact_dialog)
        self.assertEqual(1, len(hits))
        self.assertEqual("usage-limit-dialog", hits[0]["wallKind"])
        self.assertIsNotNone(hits[0]["resetsAt"])
        self.assertEqual(1, state["operationalCounters"]["wall_dialog_seen"])
        self.assertEqual(0, state["operationalCounters"]["wall_panes_unrecognized"])
        self.assertEqual([], list((self.config_root / "wall-misses").glob("*.txt")))

    def test_weekly_reset_link_row_requires_exact_helper(self):
        folder = FIXTURE_DIR / "wall-misses-20260923"
        now = datetime(2026, 9, 23, 18, 1, tzinfo=timezone.utc).timestamp()
        expected = datetime(2026, 9, 25, 10, 0, tzinfo=timezone.utc).timestamp()
        for name in ("3235", "3361"):
            capture = (folder / f"20260923T180100Z-{name}.txt").read_text()
            if name == "3361":
                # This capture stopped before the helper painted. Exercise its
                # exact banner and reset row in a completed editor rendering.
                capture = capture.replace(
                    "     Use your limit reset to reset it now: clau.de/reset\n",
                    "     Use your limit reset to reset it now: clau.de/reset\n"
                    "     /usage-credits to finish what you’re working on.\n",
                )
                capture = capture.replace(
                    "● high · /effort", "",
                )
            with self.subTest(pane=name):
                state, hits, _ = self._scan(capture, now=now)
                self.assertEqual(1, len(hits))
                self.assertEqual(expected, hits[0]["resetsAt"])
                self.assertEqual(0, state["operationalCounters"]["wall_panes_unrecognized"])
        capture = (folder / "20260923T180100Z-3235.txt").read_text()
        for variant, expected_hits in (
            (capture.replace("     Use your limit reset to reset it now: clau.de/reset\n", ""), 1),
            (capture.replace("clau.de/reset", "example.invalid/reset"), 0),
            (capture.replace("     Use your limit reset to reset it now: clau.de/reset", "     unrelated product row"), 0),
        ):
            with self.subTest(variant=variant[:90]):
                _state, hits, _ = self._scan(variant, now=now)
                self.assertEqual(expected_hits, len(hits))

    def test_three_line_weekly_banner_with_reset_link_reaches_helper(self):
        capture = (
            "  ⎿  You've hit your weekly limit ·\n"
            "     resets Sep 25, 12pm\n"
            "     (Europe/Berlin)\n"
            "     Use your limit reset to reset it now: clau.de/reset\n"
            "     /usage-credits to finish what you’re working on.\n"
            "────────────────────────\n❯\u00a0\n────────────────────────\n"
            "  Opus 5 | ctx: 1k/10k | master\n"
            "  ⏵⏵ bypass permissions on (shift+tab to cycle)\n"
        )
        now = datetime(2026, 9, 23, 18, tzinfo=timezone.utc).timestamp()
        state, hits, _ = self._scan(capture, now=now)
        self.assertEqual(1, len(hits))
        self.assertEqual(datetime(2026, 9, 25, 10, tzinfo=timezone.utc).timestamp(),
                         hits[0]["resetsAt"])

    def test_failed_compact_on_current_wall_remains_actionable(self):
        capture = (FIXTURE_DIR / "customer-a-failed-compact-0921.txt").read_text()
        now = datetime(2026, 9, 23, 12, tzinfo=timezone.utc).timestamp()
        state, hits, _ = self._scan(capture, now=now)
        self.assertEqual(1, len(hits))
        self.assertEqual("compact", hits[0]["recoveryOperation"])
        self.assertEqual("usage", hits[0]["wallKind"])

    def test_failed_compact_after_later_reply_reusing_old_banner_is_current(self):
        capture = (FIXTURE_DIR / "wall-misses-20260923" /
                   "20260923T190100Z-3591.txt").read_text()
        banner = "You've hit your weekly limit · resets Sep 25, 12pm (Europe/Berlin)"
        compact = (FIXTURE_DIR / "customer-a-failed-compact-0921.txt").read_text()
        compact = "❯ /compact" + compact.split("❯ /compact", 1)[1]
        compact = compact.replace(
            "You've hit your weekly limit · resets Sep 23, 3pm (Europe/Berlin)", banner,
        )
        capture = capture.split("❯ /compact", 1)[0] + compact
        self.assertIsNotNone(self.daemon._claude_failed_compact_match(capture))
        state, hits, _ = self._scan(
            capture, now=datetime(2026, 9, 23, 19, 1, tzinfo=timezone.utc).timestamp(),
        )
        self.assertEqual(1, len(hits))
        self.assertEqual("compact", hits[0]["recoveryOperation"])
        self.assertEqual(banner, hits[0]["wallStatus"])

    def test_historical_weekly_banners_before_reply_and_compact_do_not_miss(self):
        capture = (FIXTURE_DIR / "wall-misses-20260923" /
                   "20260923T190100Z-3591.txt").read_text()
        state, hits, _ = self._scan(
            capture, now=datetime(2026, 9, 23, 19, 1, tzinfo=timezone.utc).timestamp(),
        )
        self.assertEqual([], hits)
        self.assertEqual({}, state["providers"]["claude"]["walled"])
        self.assertEqual(0, state["operationalCounters"]["wall_panes_unrecognized"])
        self.assertEqual([], list((self.config_root / "wall-misses").glob("*.txt")))

    def test_four_option_dialog_uses_option_text_not_position(self):
        capture = (FIXTURE_DIR / "claude-usage-limit-dialog-four-option-1028.txt").read_text(
            encoding="utf-8"
        )
        state, hits, candidates = self._scan(
            capture, now=datetime(2026, 9, 6, 22, 0, tzinfo=timezone.utc).timestamp(),
        )
        self.assertEqual(1, len(hits))
        candidate = next(item for item in candidates if item.get("wallKind") == "usage-limit-dialog")
        self.assertEqual({
            "stop": "1", "wait": "2", "lower-priority": "3", "usage-credits": "4",
        }, candidate["dialogOptions"])

        # Rendered numbering is product-owned.  The daemon must select the
        # semantic wait option rather than a magic number, and never either
        # weekly-limit or paid-credit escape hatch.
        permuted = capture.replace(
            "1. Stop and wait for limit to reset\n     2. Wait here, then continue automatically at 12:20am\n     3. Continue now at lower priority\n     4. Switch to usage credits",
            "8. Continue now at lower priority\n     9. Switch to usage credits\n     6. Wait here, then continue automatically at 12:20am\n     7. Stop and wait for limit to reset",
        )
        self.assertEqual("6", self.daemon.claude_usage_limit_dialog_option(permuted, "wait"))
        self.assertEqual("7", self.daemon.claude_usage_limit_dialog_option(permuted, "stop"))
        self.assertNotIn(
            self.daemon.claude_usage_limit_dialog_option(permuted, "wait"), ("8", "9"),
        )

    def test_landed_handoff_waits_without_discarding_work(self):
        capture = (FIXTURE_DIR / "claude-usage-limit-dialog-four-option-1028.txt").read_text(
            encoding="utf-8"
        )
        now = datetime(2026, 9, 6, 22, 0, tzinfo=timezone.utc).timestamp()
        state, _hits, candidates = self._scan(
            capture, now=now,
        )
        candidate = next(item for item in candidates if item.get("wallKind") == "usage-limit-dialog")
        candidate["accountDigest"] = "wall-account"
        state["claudeLaneBindings"] = {self.HOME: {"digest": "landed-account"}}
        # A landed handoff no longer selects Stop from the modal alone.  The
        # native Wait path keeps goals and child results intact until a later
        # exact-holder scan authorizes any same-PID continuation.
        self.assertEqual("2", self.daemon.claude_dialog_option_for_candidate(candidate, state))
        self.daemon.STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        self.daemon.atomic_write(self.daemon.STATE_PATH, json.dumps(state) + "\n")
        sent = []
        phase = {"value": "dialog"}

        def command(arguments, **_kwargs):
            if arguments[0:2] == ["tmux", "display-message"]:
                return 0, f"{self.PANE}\t77\tclaude\t400\t0\n", ""
            if arguments[0:2] == ["tmux", "capture-pane"]:
                if phase["value"] == "dialog":
                    return 0, capture, ""
                if phase["value"] == "prompt":
                    return 0, "❯\n", ""
                return 0, "❯ " + self.daemon.DEFAULT_CLAUDE_NUDGE_TEXT + "\n", ""
            if arguments[0:2] == ["tmux", "send-keys"]:
                sent.append(list(arguments))
                if arguments[-1] == "Enter" and phase["value"] == "dialog":
                    phase["value"] = "prompt"
                elif "-l" in arguments and phase["value"] == "prompt":
                    phase["value"] = "draft"
                return 0, "", ""
            raise AssertionError(arguments)

        with patch.object(self.daemon, "run_command", side_effect=command):
            acted = self.daemon.nudge_expired_claude_panes(
                [candidate], {"watcher": {"nudgeMode": "enforce"}}, state,
                now, True, self.log, inventory_source=lambda: self.inventory,
            )
        self.assertEqual([self.PANE], acted)
        self.assertEqual([
            ["tmux", "send-keys", "-t", self.PANE, "-l", "2"],
            ["tmux", "send-keys", "-t", self.PANE, "Enter"],
        ], sent)
        candidate.pop("accountDigest")
        self.assertEqual("2", self.daemon.claude_dialog_option_for_candidate(candidate, state))

    def test_nudge_resolves_live_uuid_before_releasing_identity_incomplete(self):
        state = self.daemon.default_state()
        now = 1_788_745_600.0
        capture = (
            "  You've hit your session limit · resets 12:20am (Europe/Berlin)\n"
            "     /usage-credits to finish what you're working on.\n❯\n"
        )
        candidate = {
            "pane": self.PANE, "pid": "77", "claudePid": "77",
            "agentPid": "77", "agentStartedAt": 123, "home": self.HOME,
            "pids": ["77"], "session": "known-session", "sessionId": "",
            "fingerprint": self.daemon.claude_limit_fingerprint(capture, 400, now),
            "captureDigest": self.daemon.hashlib.sha256(capture.encode("utf-8")).hexdigest(),
            "wallStatus": "You've hit your session limit · resets 12:20am (Europe/Berlin)",
            "resetsAt": now - 1.0, "postResetNudge": True,
        }
        inventory = dict(self.inventory)
        inventory["77"] = dict(inventory["77"], argv=["claude"], open_paths=[
            self.HOME + "/projects/work/" + self.SESSION_ID + ".jsonl",
        ])
        self.daemon.STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        self.daemon.atomic_write(self.daemon.STATE_PATH, json.dumps(state) + "\n")
        with patch.object(self.daemon, "run_command", side_effect=self._nudge_commands(
            capture
        )):
            acted = self.daemon.nudge_expired_claude_panes(
                [candidate], {"watcher": {"nudgeMode": "enforce"}}, state,
                now, True, self.log, inventory_source=lambda: inventory,
            )
        self.assertEqual([self.PANE], acted)
        self.assertEqual(0, state["operationalCounters"].get("nudge_identity_incomplete", 0))

    def test_nudge_sends_when_a_valid_process_session_record_owns_uuid(self):
        """An idle Claude without argv/FD UUID evidence still has a pinned owner."""

        state = self.daemon.default_state()
        now = 1_788_745_600.0
        capture = (
            "  You've hit your session limit · resets 12:20am (Europe/Berlin)\n"
            "     /usage-credits to finish what you're working on.\n❯\n"
        )
        candidate = {
            "pane": self.PANE, "pid": "77", "claudePid": "77",
            "agentPid": "77", "agentStartedAt": 123, "home": self.HOME,
            "pids": ["77"], "session": "known-session", "windowId": "@1",
            "sessionId": "", "fingerprint": self.daemon.claude_limit_fingerprint(capture, 400, now),
            "captureDigest": self.daemon.hashlib.sha256(capture.encode("utf-8")).hexdigest(),
            "wallStatus": "You've hit your session limit · resets 12:20am (Europe/Berlin)",
            "resetsAt": now - 1.0, "postResetNudge": True,
        }
        inventory = dict(self.inventory)
        inventory["77"] = dict(inventory["77"], argv=["claude"], open_paths=[],
            sessionRecordHome=self.HOME,
            pidDomain="linux:test-host:pid:[4026531836]",
            sessionRecord={
                "pid": 77, "sessionId": self.SESSION_ID, "procStart": "123",
                "pidDomain": "linux:test-host:pid:[4026531836]",
                "tmux": "known-session:@1.%dialog", "kind": "interactive",
            })
        self.daemon.STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        self.daemon.atomic_write(self.daemon.STATE_PATH, json.dumps(state) + "\n")
        with patch.object(self.daemon, "run_command", side_effect=self._nudge_commands(capture)):
            acted = self.daemon.nudge_expired_claude_panes(
                [candidate], {"watcher": {"nudgeMode": "enforce"}}, state,
                now, True, self.log, inventory_source=lambda: inventory,
            )
        self.assertEqual([self.PANE], acted)
        self.assertEqual(1, state["operationalCounters"]["nudges_sent"])

    def test_nudge_refuses_invalid_process_session_record(self):
        """Record identity fails closed for PID reuse, pane drift, and live conflict."""

        now = 1_788_745_600.0
        capture = (
            "  You've hit your session limit · resets 12:20am (Europe/Berlin)\n"
            "     /usage-credits to finish what you're working on.\n❯\n"
        )
        for label, mutation in {
            "stale-start": {"procStart": "124"},
            "wrong-pane": {"tmux": "known-session:@1.%other"},
            "wrong-home": {"sessionRecordHome": "/wrong"},
            "argv-conflict": {"argv": ["claude", "--resume", "22222222-2222-4222-8222-222222222222"]},
            "fd-conflict": {"open_paths": [
                self.HOME + "/projects/work/22222222-2222-4222-8222-222222222222.jsonl",
            ]},
        }.items():
            with self.subTest(label=label):
                state = self.daemon.default_state()
                candidate = {
                    "pane": self.PANE, "pid": "77", "claudePid": "77",
                    "agentPid": "77", "agentStartedAt": 123, "home": self.HOME,
                    "pids": ["77"], "session": "known-session", "windowId": "@1",
                    "sessionId": "", "fingerprint": self.daemon.claude_limit_fingerprint(capture, 400, now),
                    "captureDigest": self.daemon.hashlib.sha256(capture.encode("utf-8")).hexdigest(),
                    "wallStatus": "You've hit your session limit · resets 12:20am (Europe/Berlin)",
                    "resetsAt": now - 1.0, "postResetNudge": True,
                }
                record = {
                    "pid": 77, "sessionId": self.SESSION_ID, "procStart": "123",
                    "pidDomain": "linux:test-host:pid:[4026531836]",
                    "tmux": "known-session:@1.%dialog", "kind": "interactive",
                }
                inventory = dict(self.inventory)
                inventory["77"] = dict(inventory["77"], argv=["claude"], open_paths=[],
                    sessionRecordHome=mutation.get("sessionRecordHome", self.HOME),
                    pidDomain="linux:test-host:pid:[4026531836]",
                    sessionRecord={**record, **{
                        key: value for key, value in mutation.items()
                        if key not in ("argv", "open_paths", "sessionRecordHome")
                    }})
                if "argv" in mutation:
                    inventory["77"]["argv"] = mutation["argv"]
                if "open_paths" in mutation:
                    inventory["77"]["open_paths"] = mutation["open_paths"]
                self.daemon.STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
                self.daemon.atomic_write(self.daemon.STATE_PATH, json.dumps(state) + "\n")
                with patch.object(self.daemon, "run_command", side_effect=self._nudge_commands(capture)):
                    acted = self.daemon.nudge_expired_claude_panes(
                        [candidate], {"watcher": {"nudgeMode": "enforce"}}, state,
                        now, True, self.log, inventory_source=lambda: inventory,
                    )
                self.assertEqual([], acted)
                self.assertEqual({}, state["claudeNudgeReservations"])

    def test_nudge_rechecks_session_record_before_claim_and_send(self):
        """A record that drifts after reservation cannot pass action readiness."""

        state = self.daemon.default_state()
        now = 1_788_745_600.0
        capture = (
            "  You've hit your session limit · resets 12:20am (Europe/Berlin)\n"
            "     /usage-credits to finish what you're working on.\n❯\n"
        )
        candidate = {
            "pane": self.PANE, "pid": "77", "claudePid": "77",
            "agentPid": "77", "agentStartedAt": 123, "home": self.HOME,
            "pids": ["77"], "session": "known-session", "windowId": "@1",
            "sessionId": "", "fingerprint": self.daemon.claude_limit_fingerprint(capture, 400, now),
            "captureDigest": self.daemon.hashlib.sha256(capture.encode("utf-8")).hexdigest(),
            "wallStatus": "You've hit your session limit · resets 12:20am (Europe/Berlin)",
            "resetsAt": now - 1.0, "postResetNudge": True,
        }
        record = {
            "pid": 77, "sessionId": self.SESSION_ID, "procStart": "123",
            "pidDomain": "linux:test-host:pid:[4026531836]",
            "tmux": "known-session:@1.%dialog", "kind": "interactive",
        }
        good = dict(self.inventory)
        good["77"] = dict(good["77"], argv=["claude"], open_paths=[],
            pidDomain="linux:test-host:pid:[4026531836]", sessionRecordHome=self.HOME,
            sessionRecord=record)
        bad = dict(good)
        bad["77"] = dict(good["77"], sessionRecord={**record, "tmux": "known-session:@2.%dialog"})
        snapshots = iter((good, bad, bad, bad))
        commands = []
        base_command = self._nudge_commands(capture)

        def command(arguments, **kwargs):
            commands.append(arguments)
            return base_command(arguments, **kwargs)

        self.daemon.STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        self.daemon.atomic_write(self.daemon.STATE_PATH, json.dumps(state) + "\n")
        with patch.object(self.daemon, "run_command", side_effect=command):
            acted = self.daemon.nudge_expired_claude_panes(
                [candidate], {"watcher": {"nudgeMode": "enforce"}}, state,
                now, True, self.log, inventory_source=lambda: next(snapshots, bad),
            )
        self.assertEqual([], acted)
        self.assertFalse(any(item[0:2] == ["tmux", "send-keys"] for item in commands))

    def test_nudge_rejects_a_cached_uuid_that_a_live_owner_disagrees_with(self):
        """A former session UUID must never authorize a current pane nudge."""

        state = self.daemon.default_state()
        now = 1_788_745_600.0
        stale_session_id = "22222222-2222-4222-8222-222222222222"
        capture = (
            "  You've hit your session limit · resets 12:20am (Europe/Berlin)\n"
            "     /usage-credits to finish what you're working on.\n❯\n"
        )
        candidate = {
            "pane": self.PANE, "pid": "77", "claudePid": "77",
            "agentPid": "77", "agentStartedAt": 123, "home": self.HOME,
            "pids": ["77"], "session": "known-session",
            "sessionId": stale_session_id, "sessionIdSource": "jsonl-linux",
            "fingerprint": self.daemon.claude_limit_fingerprint(capture, 400, now),
            "captureDigest": self.daemon.hashlib.sha256(capture.encode("utf-8")).hexdigest(),
            "wallStatus": "You've hit your session limit · resets 12:20am (Europe/Berlin)",
            "resetsAt": now - 1.0, "postResetNudge": True,
        }
        inventory = dict(self.inventory)
        inventory["77"] = dict(inventory["77"], argv=["claude"], open_paths=[
            self.HOME + "/projects/work/" + self.SESSION_ID + ".jsonl",
        ])
        self.daemon.STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        self.daemon.atomic_write(self.daemon.STATE_PATH, json.dumps(state) + "\n")
        with patch.object(self.daemon, "run_command", side_effect=self._nudge_commands(
            capture
        )):
            acted = self.daemon.nudge_expired_claude_panes(
                [candidate], {"watcher": {"nudgeMode": "enforce"}}, state,
                now, True, self.log, inventory_source=lambda: inventory,
            )
        self.assertEqual([], acted)
        self.assertEqual(1, state["operationalCounters"]["nudge_aborted_stale"])
        self.assertEqual(0, state["operationalCounters"].get("nudge_identity_incomplete", 0))
        self.assertEqual({}, state["claudeNudgeReservations"])

    def test_handoff_nudges_plain_wall_before_its_old_reset(self):
        state = self.daemon.default_state()
        now = 1_788_745_600.0
        home = Path(self.tempdir.name) / "landed-home"
        home.mkdir(mode=0o700)
        token = "landed-access-token"
        (home / ".credentials.json").write_text(json.dumps({
            "claudeAiOauth": {"accessToken": token, "refreshToken": "landed-refresh-token"},
        }), encoding="utf-8")
        os.chmod(home / ".credentials.json", 0o600)
        home_id = str(home.resolve())
        token_digest = self.daemon.hashlib.sha256(token.encode("utf-8")).hexdigest()
        old_digest, new_digest = "a" * 64, "b" * 64
        capture = (
            "  You've hit your session limit · resets 12:20am (Europe/Berlin)\n"
            "⚠ /low-priority to continue now at lower priority · uses your weekly limit\n"
            "❯\n  Opus 5 | ctx: 1k/200k\n"
        )
        candidate = {
            "pane": self.PANE, "pid": "77", "claudePid": "77",
            "agentPid": "77", "agentStartedAt": 123, "home": home_id,
            "pids": ["77"], "session": "known-session", "sessionId": self.SESSION_ID,
            "accountDigest": old_digest, "fingerprint": self.daemon.claude_limit_fingerprint(capture, 400, now),
            "captureDigest": self.daemon.hashlib.sha256(capture.encode("utf-8")).hexdigest(),
            "screenCapture": capture,
            "wallStatus": "You've hit your session limit · resets 12:20am (Europe/Berlin)",
            "resetsAt": now + 3600.0, "postResetNudge": False,
        }
        state["claudePanes"][self.PANE] = {
            "wallHitAt": now - 300.0, "wallSessionId": self.SESSION_ID,
            "wallAgentPid": "77", "wallAgentStartedAt": 123,
            "wallFingerprint": candidate["fingerprint"],
            "wallStatus": candidate["wallStatus"],
        }
        state["claudeLaneBindings"] = {home_id: {
            "digest": new_digest, "accessTokenDigest": token_digest,
            "accountIdentityChangedAt": now - 120.0,
            "handoff": {
                "status": "committed", "operationId": "handoff-1",
                "fromDigest": old_digest, "toDigest": new_digest,
                "accessTokenDigest": token_digest, "startedAt": now - 240.0,
                "committedAt": now - 120.0,
                "sessions": [{
                    "pane": self.PANE, "home": home_id,
                    "sessionId": self.SESSION_ID, "agentPid": "77",
                    "agentStartedAt": 123,
                }],
            },
        }}
        state["claudeLaneVerifiedProfiles"] = {"1": {
            "digest": new_digest, "accessTokenDigest": token_digest,
            "at": now - 120.0,
        }}
        state["snapshots"]["claude"] = {"accounts": [{
            "account_id": "1", "windows": [{
                "name": "fiveHour", "used_percent": 5.0,
                "kind": "five_hour", "resets_at": now + 3600.0,
            }, {
                "name": "sevenDay", "used_percent": 5.0,
                "kind": "weekly", "resets_at": now + 86400.0,
            }], "observed_at": now - 60.0,
            "probe_succeeded_at": now - 60.0, "probe_started_at": now - 61.0,
            "probe_allowed": True, "credential_usable": True,
        }]}
        self.daemon.CONFIG_PATH.write_text(json.dumps({
            "enforce": True,
            "watcher": {"resumeMode": "enforce", "nudgeMode": "enforce"},
            "claude": {"homes": [home_id], "lanes": [home_id], "laneMode": "enforce"},
        }), encoding="utf-8")
        inventory = {"77": {
            "argv": ["claude", "--resume", self.SESSION_ID], "executable": "claude",
            "environment": ["CLAUDE_CONFIG_DIR=" + home_id],
            "parent": "1", "start_time": 123,
        }}
        self.daemon.STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        self.daemon.atomic_write(self.daemon.STATE_PATH, json.dumps(state) + "\n")
        sent_text = {"value": ""}

        def command(arguments, **_kwargs):
            if arguments[0:2] == ["tmux", "display-message"]:
                return 0, f"{self.PANE}\t77\tclaude\t400\t0\n", ""
            if arguments[0:2] == ["tmux", "capture-pane"]:
                if sent_text["value"]:
                    return 0, capture.replace(
                        "❯\n  Opus 5", "❯ " + sent_text["value"] + "\n  Opus 5",
                    ), ""
                return 0, capture, ""
            if arguments[0:2] == ["tmux", "send-keys"]:
                if "-l" in arguments:
                    sent_text["value"] = arguments[-1]
                return 0, "", ""
            raise AssertionError(arguments)

        # The final same-PID authority rechecks provider freshness against its
        # own wall clock. Keep that clock aligned with this fixture's explicit
        # recovery epoch rather than the test runner's date.
        with patch.object(self.daemon, "run_command", side_effect=command), \
             patch.object(self.daemon.time, "time", return_value=now):
            acted = self.daemon.nudge_expired_claude_panes(
                [candidate], {"watcher": {"nudgeMode": "enforce"}}, state,
                now, True, self.log, inventory_source=lambda: inventory,
            )
        self.assertEqual([self.PANE], acted)

    def test_unresolved_nudge_identity_is_counted_and_retried_next_tick(self):
        state = self.daemon.default_state()
        candidate = {
            "pane": self.PANE, "pid": "77", "claudePid": "77",
            "agentPid": "77", "agentStartedAt": 123, "home": self.HOME,
            "pids": ["77"], "session": "known-session", "sessionId": "",
            "fingerprint": "wall", "resetsAt": 1.0, "postResetNudge": True,
        }
        self.daemon.STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        self.daemon.atomic_write(self.daemon.STATE_PATH, json.dumps(state) + "\n")
        inventory = {"77": dict(self.inventory["77"], argv=["claude"], open_paths=[])}
        for now in (2.0, 3.0):
            self.assertEqual([], self.daemon.nudge_expired_claude_panes(
                [candidate], {"watcher": {"nudgeMode": "enforce"}}, state,
                now, True, self.log, inventory_source=lambda: inventory,
            ))
        self.assertEqual(2, state["operationalCounters"]["nudge_identity_incomplete"])
        self.assertEqual({}, state["claudeNudgeReservations"])

    def _nudge_commands(self, capture):
        sent_text = {"value": ""}

        def command(arguments, **_kwargs):
            if arguments[0:2] == ["tmux", "display-message"]:
                return 0, f"{self.PANE}\t77\tclaude\t400\t0\n", ""
            if arguments[0:2] == ["tmux", "capture-pane"]:
                if sent_text["value"]:
                    return 0, capture.rstrip("\n") + "\n❯ " + sent_text["value"] + "\n", ""
                return 0, capture, ""
            if arguments[0:2] == ["tmux", "send-keys"]:
                if "-l" in arguments:
                    sent_text["value"] = arguments[-1]
                return 0, "", ""
            raise AssertionError(arguments)
        return command

    def test_handoff_invalidated_slots_bypass_phase_for_next_direct_probe(self):
        home = self.config_root / "handoff-direct-home"
        home.mkdir(mode=0o700)
        credential = home / ".credentials.json"
        credential.write_text(json.dumps({"claudeAiOauth": {
            "accessToken": "fixture-landed-token",
        }}))
        credential.chmod(0o600)
        state = self.daemon.default_state()
        state["claudeTelemetry"] = {"at": 1000.0, "payload": {
            "activeAccountNumber": 1,
            "accounts": [{
                "number": 1, "usageStatus": "missing",
                "email": "landed@example.test", "organizationUuid": "landed-org",
            }],
        }}
        state["probeLedger"]["claude"]["1"] = {
            "cache_identity": self.daemon._identity_digest("landed-org|landed@example.test"),
            "handoff_generation": 1, "handoff_at": 1000.0,
        }
        clock = FakeSchedulerClock(1001.0, 1001.0, "handoff-probe")
        config = {
            "pollSeconds": 60,
            "probing": {"directMinIntervalSeconds": 900},
            "claude": {"homes": [str(home)], "lanes": [str(home)]},
        }
        mode, slots = self.daemon.claude_collection_mode(
            config, state, 1001.0, clock=clock,
        )
        self.assertEqual(("direct", ("1",)), (mode, slots))

    def test_dialog_answer_is_two_then_enter_once_never_free_text(self):
        state, hits, candidates = self._scan()
        candidate = next(item for item in candidates if item.get("wallKind") == "usage-limit-dialog")
        self.assertTrue(candidate.get("fingerprint"), repr(candidate))
        commands = []

        def command(arguments, **_kwargs):
            commands.append(list(arguments))
            if arguments[0:2] == ["tmux", "display-message"]:
                return 0, f"{self.PANE}\t77\tclaude\t400\t0\n", ""
            if arguments[0:2] == ["tmux", "capture-pane"]:
                return 0, self.capture, ""
            if arguments[0:2] == ["tmux", "send-keys"]:
                return 0, "", ""
            raise AssertionError(arguments)

        self.daemon.STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        self.daemon.atomic_write(self.daemon.STATE_PATH, json.dumps(state) + "\n")
        with patch.object(self.daemon, "run_command", side_effect=command):
            acted = self.daemon.nudge_expired_claude_panes(
                [candidate], {"watcher": {"nudgeMode": "enforce"}}, state,
                1_788_745_600.0, True, self.log,
                inventory_source=lambda: self.inventory,
                resume_panes=[self.PANE],
            )
        sent = [item for item in commands if item[:2] == ["tmux", "send-keys"]]
        self.assertEqual([self.PANE], acted, str(commands))
        self.assertEqual([["tmux", "send-keys", "-t", self.PANE, "-l", "2"],
                          ["tmux", "send-keys", "-t", self.PANE, "Enter"]], sent)
        self.assertNotIn(self.daemon.DEFAULT_CLAUDE_NUDGE_TEXT, str(sent))
        self.assertEqual(1, state["operationalCounters"]["wall_dialog_answered"])

    def test_continuing_shortly_is_capacity_wait_and_retains_wall_lifecycle(self):
        state = self.daemon.default_state()
        state["incidents"][self.daemon.incident_id("claude", self.HOME, "walled-account")] = {
            "provider": "claude", "subject": self.HOME,
            "kind": "walled-account", "status": "open",
        }
        waiting = "  ⚠ Usage limit reached · continuing shortly · esc to cancel\n"
        state, hits, _candidates = self._scan(waiting, state)
        # A current native wait is retained as account-owned wall evidence;
        # it is a non-destructive capacity boundary, not an automatically
        # resumable replacement candidate.
        self.assertEqual(1, len(hits))
        self.assertTrue(hits[0]["nativeWait"])
        self.assertEqual("usage", hits[0]["wallKind"])
        self.assertIn(self.HOME, state["claudeDialogWaitingHomes"])
        self.assertIn(self.PANE, state["claudeQuotaWaits"])
        self.assertEqual("open", next(iter(state["incidents"].values()))["status"])

    def test_dated_native_wait_keeps_one_incident_open_across_ticks(self):
        state = self.daemon.default_state()
        waiting = "  ⚠ Usage limit reached · continuing automatically at Sep 25, 12pm · esc to cancel\n"
        now = datetime(2026, 9, 23, 18, 49, tzinfo=timezone.utc).timestamp()
        for tick in range(3):
            at = now + tick * 60
            state, hits, _ = self._scan(waiting, state, now=at)
            self.assertTrue(hits[0]["nativeWait"])
            self.assertIsNone(hits[0]["resetsAt"])
            self.assertIn(self.HOME, state["claudeDialogWaitingHomes"])
            self.daemon.evaluate_wall_incidents(
                state, self.daemon.claude_wall_incident_hits(state, hits, at),
                [], at, self.log, False,
            )
            iid = self.daemon.incident_id("claude", self.HOME, "walled-account")
            self.assertEqual("open", state["incidents"][iid]["status"])
        log = self.log.path.read_text()
        self.assertEqual(1, log.count("event=OPEN"), log)
        self.assertEqual(0, log.count("event=RESOLVE"), log)

    def test_native_wait_with_explicit_zone_uses_banner_clock(self):
        now = datetime(2026, 9, 23, 18, 49, tzinfo=timezone.utc).timestamp()
        waiting = (
            "  ⚠ Usage limit reached · continuing automatically at "
            "Sep 25, 12pm (Europe/Berlin) · esc to cancel\n"
        )
        _state, hits, _ = self._scan(waiting, now=now)
        self.assertEqual(datetime(2026, 9, 25, 10, tzinfo=timezone.utc).timestamp(),
                         hits[0]["resetsAt"])
        # A clock-only footer with an explicit zone uses the adjacent reset,
        # even when that local minute has just elapsed.
        waiting = (
            "  ⚠ Usage limit reached · continuing automatically at "
            "12pm (Europe/Berlin) · esc to cancel\n"
        )
        reset_at = self.daemon._claude_post_reset_at(
            self.daemon._claude_native_wait_match(waiting), now,
        )
        self.assertEqual(datetime(2026, 9, 23, 10, tzinfo=timezone.utc).timestamp(),
                         reset_at)

    def test_dated_native_wait_resolves_after_footer_disappears_and_progress(self):
        state = self.daemon.default_state()
        waiting = "  ⚠ Usage limit reached · continuing automatically at Sep 25, 12pm · esc to cancel\n"
        now = datetime(2026, 9, 23, 18, 49, tzinfo=timezone.utc).timestamp()
        iid = self.daemon.incident_id("claude", self.HOME, "walled-account")
        for at in (now, now + 3600, now + 7200):
            state, hits, _ = self._scan(waiting, state, now=at)
            self.daemon.evaluate_wall_incidents(
                state, self.daemon.claude_wall_incident_hits(state, hits, at),
                [], at, self.log, False,
            )
            self.assertEqual("open", state["incidents"][iid]["status"])
            self.assertIsNone(state["incidents"][iid]["resetAt"])
        # The same holder produces a real post-wall answer after the footer
        # disappears. Reconciliation must close the clockless incident.
        latch = {
            "accountId": "1", "observedAt": now, "reason": "provider-wall",
            "fingerprint": hits[0]["fingerprint"], "wallKind": "usage",
            "wallStatus": hits[0]["wallStatus"], "session": self.SESSION_ID,
            "agentPid": "77", "agentStartedAt": 123,
        }
        state["providers"]["claude"]["walled"][self.HOME] = latch
        at = now + 10800
        with patch.object(self.daemon, "_claude_transcript_evidence", return_value={
            "wallAt": now, "progressAt": at, "progress": True,
        }), patch.object(self.daemon, "_proc_start_epoch", return_value=123):
            state, cleared_hits, _ = self._scan(
                "● Continued work and answered.\n✻ Done\n❯\u00a0\n", state, now=at,
            )
        self.assertEqual([], cleared_hits)
        self.assertNotIn(self.HOME, state["claudeDialogWaitingHomes"])
        pane = state["claudePanes"][self.PANE]
        self.assertEqual(at, pane["wallProgressTimestamp"])
        snapshot = self.daemon.ProviderSnapshot("claude", "1", (
            self.daemon.AccountSnapshot("1", (), at),
        ))
        self.daemon._reconcile_claude_wall_latches(snapshot, state, at, self.log)
        self.assertNotIn(self.HOME, state["providers"]["claude"]["walled"])
        self.assertEqual("resolved", state["incidents"][iid]["status"])
        log = self.log.path.read_text()
        self.assertEqual(1, log.count("event=OPEN"), log)
        self.assertEqual(1, len(state["incidents"]))

    def test_undated_shortly_wait_resolves_on_first_tick(self):
        state = self.daemon.default_state()
        waiting = "  ⚠ Usage limit reached · continuing shortly · esc to cancel\n"
        now = datetime(2026, 9, 23, 18, 49, tzinfo=timezone.utc).timestamp()
        iid = self.daemon.incident_id("claude", self.HOME, "walled-account")
        state, hits, _ = self._scan(waiting, state, now=now)
        self.daemon.evaluate_wall_incidents(
            state, self.daemon.claude_wall_incident_hits(state, hits, now),
            [], now, self.log, False,
        )
        self.assertEqual("resolved", state["incidents"][iid]["status"])
        for hour in (1, 2, 3):
            at = now + hour * 3600
            state, hits, _ = self._scan("❯\u00a0\n", state, now=at)
            self.daemon.evaluate_wall_incidents(
                state, self.daemon.claude_wall_incident_hits(state, hits, at),
                [], at, self.log, False,
            )
        self.assertEqual("resolved", state["incidents"][iid]["status"])


class ClaudePostResetRecovery0910Tests(SubswitchdTestCase):
    """Replay the receipt-backed post-reset path without a live tmux pane."""

    def setUp(self):
        super().setUp()
        self.fixture = json.loads((
            FIXTURE_DIR / "claude-post-reset-recovery-0910.json"
        ).read_text(encoding="utf-8"))
        self.home = str((Path(self.tempdir.name) / "claude-4").resolve())
        self.now = datetime(2026, 9, 10, 2, 21, tzinfo=timezone.utc).timestamp()
        self.pid = str(self.fixture["pid"])
        self.receipt = dict(self.fixture["receipt"])
        self.receipt["pid"] = int(self.pid)
        # Dispatches are authorized against the persisted action gate, not
        # the transient unit-call dictionary.
        self.config_root.mkdir(parents=True, exist_ok=True)
        self.daemon.CONFIG_PATH.write_text(json.dumps({
            "enforce": True,
            "watcher": {"resumeMode": "enforce", "nudgeMode": "enforce"},
            "claude": {"homes": [self.home], "laneMode": "enforce"},
        }), encoding="utf-8")
        self.transcript = (
            Path(self.home) / "projects" / "recovery" /
            (self.receipt["sessionId"] + ".jsonl")
        )
        self.transcript.parent.mkdir(parents=True)
        self.transcript.write_text("", encoding="utf-8")
        self.inventory = {
            self.pid: {
                "argv": ["claude"], "executable": "claude",
                "environment": ["CLAUDE_CONFIG_DIR=" + self.home],
                "parent": "1", "start_time": float(self.receipt["procStart"]),
                "pidDomain": self.receipt["pidDomain"],
                "sessionRecordHome": self.home,
                "sessionRecord": self.receipt,
                "open_paths": [],
            }
        }

    def _append_progress_receipt(self, text="The guarded result is complete."):
        """Append a real exact-session assistant event after dispatch."""

        event = {
            "type": "assistant",
            "sessionId": self.receipt["sessionId"],
            "timestamp": "2026-09-10T02:21:00.500000+00:00",
            "message": {
                "role": "assistant", "model": "claude-opus-4-5",
                "id": "msg_recovery_progress",
                "content": [{"type": "text", "text": text}],
            },
        }
        with self.transcript.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(event) + "\n")

    def _listing(self, pid=None):
        return "\t".join((
            self.fixture["pane"], str(pid or self.pid), "claude", "400",
            self.fixture["session"], self.fixture["window"], "/work",
            self.fixture["windowId"], "$fixture", "forge-shell fixture",
        )) + "\n"

    def _scan_command(self, capture, pid=None):
        def command(arguments, **_kwargs):
            if arguments[0:2] == ["tmux", "list-panes"]:
                return 0, self._listing(pid), ""
            if arguments[0:2] == ["tmux", "capture-pane"]:
                return 0, capture, ""
            raise AssertionError(arguments)
        return command

    def test_real_path_receipt_drives_wall_to_dispatch_to_observed_progress(self):
        """A valid receipt avoids registry dependence and confirms continuation."""

        state = self.daemon.default_state()
        candidates = []
        with patch.object(
            self.daemon, "run_command",
            side_effect=self._scan_command(self.fixture["wallCapture"]),
        ), patch.object(self.daemon, "refresh_forge_registry") as refreshed:
            hits = self.daemon.scan_claude_panes(
                state, self.now, self.log,
                inventory_source=lambda: self.inventory,
                config={"homes": [self.home]}, pane_inventory=candidates,
            )

        self.assertEqual([], hits)  # first wall sample has not latched yet
        self.assertEqual(1, len(candidates))
        candidate = candidates[0]
        self.assertTrue(candidate["postResetNudge"])
        self.assertEqual(self.receipt["sessionId"], candidate["sessionId"])
        self.assertEqual("session-record", candidate["sessionIdSource"])
        refreshed.assert_called_once()

        sent = []
        draft = {"value": "", "submitted": False}

        def nudge_command(arguments, **_kwargs):
            if arguments[0:2] == ["tmux", "display-message"]:
                return 0, "%s\t%s\tclaude\t400\t0\n" % (
                    self.fixture["pane"], self.pid,
                ), ""
            if arguments[0:2] == ["tmux", "capture-pane"]:
                if draft["value"] and not draft["submitted"]:
                    return 0, self.fixture["wallCapture"].rstrip("\n") + \
                        "\n❯ " + draft["value"] + "\n", ""
                return 0, self.fixture["wallCapture"], ""
            if arguments[0:2] == ["tmux", "send-keys"]:
                sent.append(list(arguments))
                if "-l" in arguments:
                    draft["value"] = arguments[-1]
                elif arguments[-1] == "Enter":
                    draft["submitted"] = True
                return 0, "", ""
            raise AssertionError(arguments)

        self.daemon.STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        self.daemon.atomic_write(self.daemon.STATE_PATH, json.dumps(state) + "\n")
        with patch.object(self.daemon, "run_command", side_effect=nudge_command):
            acted = self.daemon.nudge_expired_claude_panes(
                [candidate], {"watcher": {"nudgeMode": "enforce"}}, state,
                self.now, True, self.log, inventory_source=lambda: self.inventory,
            )
        self.assertEqual([self.fixture["pane"]], acted)
        self.assertEqual(2, len(sent))
        self.assertEqual(1, state["operationalCounters"]["nudges_sent"])
        self.assertEqual(0, state["operationalCounters"]["nudge_progress_observed"])
        dispatched = state["claudePanes"][self.fixture["pane"]]
        self.assertEqual(self.receipt["sessionId"], dispatched["nudgeDispatchSessionId"])
        self.assertEqual(self.pid, dispatched["nudgeDispatchAgentPid"])
        self.assertEqual(
            float(self.receipt["procStart"]),
            dispatched["nudgeDispatchAgentStartedAt"],
        )

        self._append_progress_receipt()

        with patch.object(
            self.daemon, "run_command",
            side_effect=self._scan_command(self.fixture["progressCapture"]),
        ), patch.object(self.daemon, "refresh_forge_registry"):
            self.assertEqual([], self.daemon.scan_claude_panes(
                state, self.now + 1.0, self.log,
                inventory_source=lambda: self.inventory,
                config={"homes": [self.home]},
            ))
        self.assertEqual(1, state["operationalCounters"]["nudge_progress_observed"])
        pane_state = state["claudePanes"][self.fixture["pane"]]
        self.assertEqual(self.now + 1.0, pane_state["nudgeProgressAt"])
        reservation = next(iter(state["claudeNudgeReservations"].values()))
        self.assertEqual(self.now + 1.0, reservation["progressObservedAt"])
        self.assertEqual("transcript:real-assistant", reservation["progressReason"])
        with patch.object(
            self.daemon, "run_command",
            side_effect=self._scan_command(self.fixture["progressCapture"]),
        ), patch.object(self.daemon, "refresh_forge_registry"):
            self.daemon.scan_claude_panes(
                state, self.now + 2.0, self.log,
                inventory_source=lambda: self.inventory,
                config={"homes": [self.home]},
            )
        self.assertEqual(1, state["operationalCounters"]["nudge_progress_observed"])

    def _sent_nudge_state(self):
        """Seed one already-dispatched, exact-holder nudge for scan-only checks."""

        state = self.daemon.default_state()
        digest = self.daemon.hashlib.sha256(
            self.fixture["wallCapture"].encode("utf-8")
        ).hexdigest()
        attempt_id = "nudge-attempt"
        identity = self.receipt["sessionId"]
        state["claudePanes"][self.fixture["pane"]] = {
            "nudgeStatus": "sent", "nudgeAttemptId": attempt_id,
            "nudgeIdentity": identity, "lastNudgeAt": self.now,
            "nudgeDispatchCaptureDigest": digest,
            "nudgeDispatchSessionId": self.receipt["sessionId"],
            "nudgeDispatchAgentPid": self.pid,
            "nudgeDispatchAgentStartedAt": float(self.receipt["procStart"]),
        }
        state["claudeNudgeReservations"] = {"nudge": {
            "status": "sent", "pane": self.fixture["pane"],
            "attemptId": attempt_id, "identity": identity,
            "outcomeAt": self.now,
        }}
        return state

    def _scan_progress(self, state, capture, now, inventory=None, pid=None):
        with patch.object(
            self.daemon, "run_command",
            side_effect=self._scan_command(capture, pid),
        ), patch.object(self.daemon, "refresh_forge_registry"):
            return self.daemon.scan_claude_panes(
                state, now, self.log,
                inventory_source=lambda: inventory or self.inventory,
                config={"homes": [self.home]},
            )

    def test_progress_rejects_chrome_drafts_errors_and_current_walls(self):
        """Only a closed parser proof, not a changed screen, credits a nudge."""

        state = self._sent_nudge_state()
        chrome = "❯\n  Claude Opus 4.5 | ctx: 1% | /rc\n"
        remote_notice = '● Monitor "control" stream ended\n❯\n'
        draft = "❯ continue the task\n"
        error = "✻ Something went wrong\n❯\n"
        waiting_for_provider = "✻ Thinking… (1s)\n❯\n"
        current_wall = self.fixture["wallCapture"].replace("4:20am", "4:25am")
        for offset, capture in enumerate(
            (chrome, remote_notice, draft, error, waiting_for_provider, current_wall), start=1,
        ):
            with self.subTest(capture=capture):
                self._scan_progress(state, capture, self.now + offset)
                self.assertEqual(
                    0, state["operationalCounters"]["nudge_progress_observed"],
                )
                self.assertNotIn(
                    "nudgeProgressAt", state["claudePanes"][self.fixture["pane"]],
                )

        self._append_progress_receipt()
        self.assertEqual([], self._scan_progress(
            state, self.fixture["progressCapture"], self.now + 10.0,
        ))
        self.assertEqual(1, state["operationalCounters"]["nudge_progress_observed"])
        self.assertEqual(
            "transcript:real-assistant",
            state["claudePanes"][self.fixture["pane"]]["nudgeProgressReason"],
        )

    def test_progress_rejects_a_spinner_after_a_historical_wall_without_output(self):
        state = self._sent_nudge_state()
        spinner_only = self.fixture["wallCapture"] + "✻ Thinking… (1s)\n❯\n"
        self.assertEqual([], self._scan_progress(state, spinner_only, self.now + 1.0))
        self.assertEqual(0, state["operationalCounters"]["nudge_progress_observed"])
        self.assertNotIn("nudgeProgressAt", state["claudePanes"][self.fixture["pane"]])

    def test_progress_rejects_pid_or_session_replacement(self):
        """A same-pane progress frame cannot credit a replacement holder."""

        for kind in ("pid", "session"):
            with self.subTest(kind=kind):
                state = self._sent_nudge_state()
                inventory = dict(self.inventory)
                pid = self.pid
                receipt = dict(self.receipt)
                if kind == "pid":
                    pid = "637836"
                    receipt.update(pid=int(pid), procStart="96814440")
                    inventory = {
                        pid: dict(self.inventory[self.pid], start_time=96814440.0,
                                  sessionRecord=receipt),
                    }
                else:
                    receipt["sessionId"] = "123e4567-d482-4ffa-82a8-915363221093"
                    inventory[self.pid] = dict(
                        self.inventory[self.pid], sessionRecord=receipt,
                    )
                self.assertEqual([], self._scan_progress(
                    state, self.fixture["progressCapture"], self.now + 1.0,
                    inventory, pid,
                ))
                self.assertEqual(
                    0, state["operationalCounters"]["nudge_progress_observed"],
                )
                self.assertNotIn(
                    "nudgeProgressAt", state["claudePanes"][self.fixture["pane"]],
                )

    def test_progress_accepts_closed_assistant_reply(self):
        """The same shared history parser admits a completed assistant reply."""

        state = self._sent_nudge_state()
        assistant_reply = (
            self.fixture["wallCapture"]
            + "❯ continue the task\n"
            + "● The task continued after the reset.\n"
            + "  The guarded result is complete.\n"
            + "❯\n"
        )
        self.assertEqual([], self._scan_progress(
            state, assistant_reply, self.now + 1.0,
        ))
        self._append_progress_receipt("The task continued after the reset.")
        self.assertEqual([], self._scan_progress(
            state, assistant_reply, self.now + 1.0,
        ))
        self.assertEqual(1, state["operationalCounters"]["nudge_progress_observed"])
        self.assertEqual(
            "transcript:real-assistant",
            state["claudePanes"][self.fixture["pane"]]["nudgeProgressReason"],
        )

    def test_progress_survives_post_collection_control_merge(self):
        state = self._sent_nudge_state()
        persisted_dispatch = json.loads(json.dumps(state))
        self._append_progress_receipt()
        self._scan_progress(state, self.fixture["progressCapture"], self.now + 1.0)
        self.daemon._merge_control_nudge_reservations(state, persisted_dispatch)
        attempt = state["claudeNudgeReservations"]["nudge"]
        self.assertEqual(self.now + 1.0, attempt["progressObservedAt"])
        self.assertEqual(self.now + 1.0, attempt["outcomeAt"])

    def test_owner_lease_begins_after_receipt_inventory_and_rejects_pid_reuse(self):
        """Slow inventory cannot age the lease; forged process ownership cannot pass."""

        moment = {"value": 10.0}

        def delayed_inventory():
            moment["value"] += 0.75
            return self.inventory

        expected = {
            "paneId": self.fixture["pane"], "panePid": self.pid,
            "agentPid": self.pid,
            "agentStartedAt": float(self.receipt["procStart"]),
            "home": self.home, "sessionId": self.receipt["sessionId"],
            "session": self.fixture["session"],
            "windowId": self.fixture["windowId"],
        }
        with patch.object(
            self.daemon, "run_command",
            side_effect=lambda arguments, **_kwargs: (
                (0, "%s\t%s\tclaude\t400\t0\n" % (
                    self.fixture["pane"], self.pid), "")
                if arguments[0:2] == ["tmux", "display-message"] else
                (0, self.fixture["wallCapture"], "")
                if arguments[0:2] == ["tmux", "capture-pane"] else
                (_ for _ in ()).throw(AssertionError(arguments))
            )), patch.object(self.daemon.time, "monotonic", side_effect=lambda: moment["value"]):
            authorization = self.daemon._authorize_claude_action(
                self.fixture["pane"],
                "You've hit your session limit · resets 4:20am (Europe/Berlin)",
                "nudge-claim", expected=expected,
                inventory_source=delayed_inventory,
            )
        self.assertTrue(authorization.authorized, authorization.reason)
        self.assertTrue(authorization.readiness.ready)
        self.assertEqual(10.75, authorization.captured_at)

        forged = dict(self.inventory)
        forged[self.pid] = dict(
            self.inventory[self.pid],
            sessionRecord={**self.receipt, "procStart": "96814440"},
        )
        source, session_id = self.daemon.claude_live_uuid(
            {
                "pane": self.fixture["pane"], "claudePid": self.pid,
                "pids": [self.pid], "home": self.home,
                "session": self.fixture["session"],
                "windowId": self.fixture["windowId"],
            }, self.log, inventory_source=lambda: forged,
        )
        self.assertEqual("invalid-session-record", source)
        self.assertIsNone(session_id)


class DurableRecovery0911Tests(SubswitchdTestCase):
    UUID = "123e4567-e89b-12d3-a456-426614174000"

    def test_node_wrapper_prefers_native_codex_over_wrapper_and_keeps_mcp_live(self):
        home = Path(self.tempdir.name) / "codex-source"
        home.mkdir()
        transcript = home / "sessions" / "2026" / "09" / "11" / (
            "rollout-2026-09-11T08-03-32-" + self.UUID + ".jsonl"
        )
        transcript.parent.mkdir(parents=True)
        transcript.write_text("{}\n")
        inventory = {
            "900": {"argv": ["bash"], "executable": "/bin/bash"},
            "902": {
                "argv": ["node", "/opt/node_modules/@openai/codex/bin/codex.js"],
                "executable": "/usr/bin/node", "parent": "900",
            },
            "903": {
                "argv": ["codex-aarch64-apple-darwin"],
                "executable": "/opt/codex-aarch64-apple-darwin", "parent": "902",
                "environment": ["CODEX_HOME=%s" % home],
                "open_paths": [str(transcript)],
            },
            "904": {
                "argv": ["node", "/tmp/context7-mcp/server.js"],
                "executable": "/usr/bin/node", "parent": "903",
            },
        }
        with patch.object(self.daemon, "run_command", side_effect=(
            (0, "%913\tnode\t900\t10\twork\n", ""),
            (0, "ERROR: You've hit your usage limit\n", ""),
        )):
            hits = self.daemon.scan_codex_panes(
                self.daemon.default_state(), 1000.0, self.log,
                inventory_source=lambda: inventory,
            )
        self.assertEqual(["%913"], [hit["pane"] for hit in hits])
        self.assertEqual("903", hits[0]["agentPid"])
        self.assertEqual(str(home.resolve()), hits[0]["home"])
        self.assertFalse(self.daemon._codex_pane_resume_ready(
            hits[0], {}, self.daemon.default_state(), 1000.0, self.log, inventory,
        ))

    def test_unrelated_node_pane_is_not_codex(self):
        inventory = {"900": {
            "argv": ["node", "worker.js"], "executable": "/usr/bin/node",
        }}
        with patch.object(self.daemon, "run_command", return_value=(
            0, "%1645\tnode\t900\t10\twork\n", "",
        )) as command:
            self.assertEqual([], self.daemon.scan_codex_panes(
                self.daemon.default_state(), 1000.0, self.log,
                inventory_source=lambda: inventory,
            ))
        self.assertEqual(1, command.call_count)

    def test_tail_and_less_that_mention_codex_are_not_codex_panes(self):
        inventory = {
            "900": {
                "argv": ["tail", "-f", "~/.codex/log/codex-tui.log"],
                "executable": "/usr/bin/tail",
            },
            "901": {
                "argv": ["less", "codex_plan.md"], "executable": "/usr/bin/less",
            },
        }
        with patch.object(self.daemon, "run_command", return_value=(
            0, "%1\ttail\t900\t10\tlogs\n%2\tless\t901\t10\tplans\n", "",
        )) as command:
            self.assertEqual([], self.daemon.scan_codex_panes(
                self.daemon.default_state(), 1000.0, self.log,
                inventory_source=lambda: inventory,
            ))
        self.assertEqual(1, command.call_count)

    def test_mcp_named_child_and_task_child_both_require_lifecycle_proof(self):
        base = {"42": {"argv": ["codex"], "executable": "/usr/bin/codex"}}
        mcp = {**base, "43": {
            "argv": ["node", "/tmp/context7-mcp/server.js"],
            "executable": "/usr/bin/node", "parent": "42",
        }}
        task = {**base, "43": {
            "argv": ["node", "build.js"], "executable": "/usr/bin/node", "parent": "42",
        }}
        hit = {"pane": "%1", "agentPid": "42", "screenCapture": "❯\n"}
        self.assertFalse(self.daemon._codex_pane_resume_ready(
            hit, {}, self.daemon.default_state(), 1000.0, self.log, mcp,
        ))
        self.assertFalse(self.daemon._codex_pane_resume_ready(
            hit, {}, self.daemon.default_state(), 1000.0, self.log, task,
        ))

    def test_equal_target_symlink_is_not_an_isolated_transcript(self):
        source, target = Path(self.tempdir.name) / 'source', Path(self.tempdir.name) / 'target'
        relative = Path('sessions') / ('rollout-2026-09-11T06-00-00-' + self.UUID + '.jsonl')
        transcript, destination = source / relative, target / relative
        transcript.parent.mkdir(parents=True)
        destination.parent.mkdir(parents=True)
        transcript.write_text('{}\n')
        destination.symlink_to(transcript)
        self.assertFalse(self.daemon._copy_codex_rollout_transcript(str(transcript), str(source), str(target), self.UUID))
        self.assertTrue(destination.is_symlink())

    def test_exact_rollout_transfer_is_idempotent_and_refuses_mismatch(self):
        source = Path(self.tempdir.name) / "codex-source"
        target = Path(self.tempdir.name) / "codex-target"
        transcript = source / "sessions" / "2026" / "09" / "11" / ("rollout-2026-09-11T08-03-32-" + self.UUID + ".jsonl")
        transcript.parent.mkdir(parents=True)
        transcript.write_text('{"exact":"conversation"}\n')
        self.assertTrue(self.daemon._copy_codex_rollout_transcript(
            str(transcript), str(source), str(target), self.UUID,
        ))
        copied = target / "sessions" / transcript.relative_to(source / "sessions")
        self.assertEqual(transcript.read_bytes(), copied.read_bytes())
        self.assertTrue(self.daemon._copy_codex_rollout_transcript(
            str(transcript), str(source), str(target), self.UUID,
        ))
        copied.write_text('{"different":"conversation"}\n')
        self.assertFalse(self.daemon._copy_codex_rollout_transcript(
            str(transcript), str(source), str(target), self.UUID,
        ))
        self.assertFalse(self.daemon._copy_codex_rollout_transcript(
            str(transcript), str(source), str(target), self.UUID,
            allow_stale_prefix_replace=True,
        ))

    def test_exact_rollout_transfer_advances_an_unheld_prefix_for_a_to_b_to_a(self):
        first = Path(self.tempdir.name) / "codex-a"
        second = Path(self.tempdir.name) / "codex-b"
        relative = Path("sessions/2026/09/11") / (
            "rollout-2026-09-11T08-03-32-" + self.UUID + ".jsonl"
        )
        first_transcript = first / relative
        first_transcript.parent.mkdir(parents=True)
        first_transcript.write_bytes(b'{"turn":"A"}\n')
        self.assertTrue(self.daemon._copy_codex_rollout_transcript(
            str(first_transcript), str(first), str(second), self.UUID,
        ))
        second_transcript = second / relative
        second_transcript.write_bytes(second_transcript.read_bytes() + b'{"turn":"B"}\n')
        self.assertTrue(self.daemon._copy_codex_rollout_transcript(
            str(second_transcript), str(second), str(first), self.UUID,
            allow_stale_prefix_replace=True,
        ))
        self.assertEqual(second_transcript.read_bytes(), first_transcript.read_bytes())

    def test_changed_prefix_is_preserved_instead_of_overwritten(self):
        source = Path(self.tempdir.name) / "source"
        target = Path(self.tempdir.name) / "target"
        relative = Path("sessions") / ("rollout-2026-09-11T06-00-00-" + self.UUID + ".jsonl")
        incoming, destination = source / relative, target / relative
        incoming.parent.mkdir(parents=True)
        destination.parent.mkdir(parents=True)
        incoming.write_bytes(b'A\nB\n')
        destination.write_bytes(b'A\n')
        copy = self.daemon.shutil.copyfileobj
        def concurrent_write(*args, **kwargs):
            copy(*args, **kwargs)
            destination.write_bytes(b'Other conversation update\n')
        with patch.object(self.daemon.shutil, 'copyfileobj', side_effect=concurrent_write):
            self.assertFalse(self.daemon._copy_codex_rollout_transcript(
                str(incoming), str(source), str(target), self.UUID,
                allow_stale_prefix_replace=True))
        self.assertEqual(b'Other conversation update\n', destination.read_bytes())
        self.assertTrue(list(destination.parent.glob('.subswitch-rollout-prior-*/prior.jsonl')))

    def test_codex_package_path_as_node_application_argument_is_not_identity(self):
        self.assertFalse(self.daemon._codex_identity(
            ['node', 'worker.js', '/opt/@openai/codex/bin/codex.js'], '/usr/bin/node'))

    def test_timestamped_held_rollout_is_discovered(self):
        home = Path(self.tempdir.name) / "codex"
        path = home / "sessions" / ("rollout-2026-09-11T08-03-32-" + self.UUID + ".jsonl")
        path.parent.mkdir(parents=True)
        path.write_text("{}\n")
        inventory = {"42": {"argv": ["codex"], "open_paths": [str(path)]}}
        self.assertEqual(str(path), self.daemon._codex_rollout_transcript_path(
            "42", self.UUID, str(home), inventory))

    def test_scoped_claude_scan_does_not_clear_waiting_observation(self):
        state = self.daemon.default_state()
        state["claudeQuotaWaits"] = {"%1": {"observedAt": 900.0, "home": "/claude-a"}}
        with patch.object(self.daemon, "run_command", return_value=(
            0, "%2\t77\tclaude\t10\tother\twindow\t/work\t@1\t$1\tcmd\n", "",
        )):
            self.daemon.scan_claude_panes(
                state, 1000.0, self.log, config={"_resumeSubject": "only-this"},
            )
        self.assertIn("%1", state["claudeQuotaWaits"])


class Rc5bRc10aRegressionTests(SubswitchdTestCase):
    def test_claude_resume_target_home_accepts_windows_executable_from_argv(self):
        """argv identifies Claude despite native executable suffixes."""

        target_home = Path(self.tempdir.name) / "target-home"
        target_home.mkdir(mode=0o700)
        executable = Path(self.tempdir.name) / "bin" / "claude.exe"
        for suffix in ("", " (deleted)"):
            with self.subTest(suffix=suffix):
                inventory = {
                    "42": {
                        "argv": ["/usr/bin/claude"],
                        "executable": str(executable) + suffix,
                        "environment": ["CLAUDE_CONFIG_DIR=%s" % target_home],
                        "parent": "10",
                    },
                }
                readiness = self.d._claude_resume_readiness(
                    "\u276f\n", "10", False, str(target_home), "", inventory,
                    agent_pid="42",
                )
                self.assertTrue(readiness.target_home_exact)

    def test_stored_target_refresh_borrows_real_control_lock(self):
        """An expired stored preflight token refreshes under the tick owner."""

        store = self.config_root / "claude-store"
        store.mkdir(parents=True, mode=0o700)
        digest = self.d.account_digest("stored-org", "stored@example.test")
        record = store / (digest + ".json")
        record.write_text(json.dumps({
            "schemaVersion": 1, "digest": digest,
            "organizationUuid": "stored-org", "email": "stored@example.test",
            "claudeAiOauth": {
                "accessToken": "expired-fixture", "refreshToken": "fixture-refresh",
                "expiresAt": 1,
            },
        }))
        record.chmod(0o600)
        lanes = [Path(self.tempdir.name) / name for name in ("lane-a", "lane-b")]
        for lane in lanes:
            lane.mkdir(mode=0o700)
        config = {
            "lanes": [str(lane) for lane in lanes],
            "laneMode": "enforce",
        }
        state = self.d.default_state()
        account = {"digest": digest, "location": "store"}
        state["claudeLaneAccounts"] = {digest: account}
        owner = self.d.acquire_control_lock()
        try:
            with patch.object(self.d.urllib.request, "urlopen", return_value=Response({
                    "access_token": "refreshed-fixture", "refresh_token": "new-fixture",
                    "expires_in": 28800})):
                token = self.d._stored_claude_access_token(
                    config, state, account, 1000.0, self.log, control_lock=owner,
                )
            self.assertEqual("refreshed-fixture", token)
            self.assertTrue(owner.is_held())
            self.assertEqual("refreshed", state["claudeStoreKeepalives"][digest]["status"])
        finally:
            owner.release()
        self.assertEqual({}, self.d._CONTROL_LOCK_REGISTRY)


if __name__ == "__main__":
    unittest.main()
