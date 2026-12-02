#!/usr/bin/env python3
"""Regression proof for fold 37: an idle Claude window is known zero usage."""

import hashlib
import json
from pathlib import Path
from unittest.mock import patch

from tests.test_subswitchd_unit import FakeSchedulerClock, SubswitchdTestCase


FIXTURE = (
    Path(__file__).resolve().parent
    / "fixtures"
    / "claude-idle-five-hour-usage.json"
)
LIVE_NULL_RESETS_FIXTURE = (
    Path(__file__).resolve().parent / "fixtures" / "hi-usage-null-resets.json"
)


class ClaudeIdleWindowEvidenceTests(SubswitchdTestCase):
    NOW = 1_788_438_000.0

    class Response:
        def __init__(self, payload):
            self.payload = json.dumps(payload).encode("utf-8")

        def read(self):
            return self.payload

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    def _direct_windows(self, payload):
        state = self.daemon.default_state()
        with patch.object(
            self.daemon.urllib.request,
            "urlopen",
            return_value=self.Response(payload),
        ):
            return self.daemon._claude_direct_windows(
                "token",
                state,
                "4",
                self.NOW,
                {},
                self.log,
                force=True,
                clock=FakeSchedulerClock(self.NOW, self.NOW),
            )

    def _collect_gus_snapshot(self, fixture=FIXTURE):
        direct_payload = json.loads(fixture.read_text(encoding="utf-8"))
        homes = []
        for slot in range(1, 5):
            home = Path(self.tempdir.name) / ("claude-%s" % slot)
            home.mkdir(mode=0o700)
            credential = home / ".credentials.json"
            credential.write_text(json.dumps({
                "claudeAiOauth": {"accessToken": "token-%s" % slot}
            }), encoding="utf-8")
            credential.chmod(0o600)
            homes.append(home)
        roster = {
            "activeAccountNumber": 1,
            "accounts": [
                {
                    "number": 1,
                    "email": "active@example.test",
                    "usageStatus": "ok",
                    "usageAgeSeconds": 0,
                    "usage": {
                        "fiveHour": {
                            "pct": 96.0,
                            "resetsAt": "2026-09-03T18:00:00+00:00",
                        },
                        "sevenDay": {
                            "pct": 40.0,
                            "resetsAt": "2026-09-05T10:59:59+00:00",
                        },
                    },
                },
                {
                    "number": 4,
                    "email": "owner@example.com",
                    "usageStatus": "unavailable",
                    "usageAgeSeconds": 901,
                },
            ],
        }
        state = self.daemon.default_state()
        # The active roster reading must identify the credential that produced
        # it. The selected idle peer obtains its proof from /profile below.
        active_digest = hashlib.sha256(b"token-1").hexdigest()
        roster["accounts"][0].update({
            "organizationUuid": "org-active", "accessTokenDigest": active_digest,
        })
        state["claudeVerifiedProfiles"] = {"1": {
            "email": "active@example.test", "organizationUuid": "org-active",
            "accessTokenDigest": active_digest,
        }}
        state["claudeTelemetry"] = {"at": self.NOW, "payload": roster}

        def transport(request, timeout=10):
            self.assertEqual("Bearer token-4", request.get_header("Authorization"))
            if request.full_url.endswith("/profile"):
                return self.Response({"account": {
                    "email": "owner@example.com", "organizationUuid": "org-gus",
                }})
            self.assertTrue(request.full_url.endswith("/usage"))
            return self.Response(direct_payload)

        with patch.object(
            self.daemon.urllib.request,
            "urlopen",
            side_effect=transport,
        ):
            snapshot = self.daemon.collect_claude(
                {
                    "homes": [str(home) for home in homes],
                    "directFallback": True,
                    "identityGuard": False,
                    "planGuard": False,
                },
                self.NOW,
                self.log,
                state,
                telemetry=False,
                runtime_config={},
                probe_slots=("4",),
                clock=FakeSchedulerClock(self.NOW, self.NOW),
            )
        return state, snapshot

    def test_gus_idle_session_is_complete_eligible_and_not_invisible(self):
        state, snapshot = self._collect_gus_snapshot()
        account = next(a for a in snapshot.accounts if a.account_id == "4")

        self.assertTrue(account.reset_evidence_complete)
        self.assertTrue(account.valid_observation)
        self.assertEqual(
            {"fiveHour": 0.0, "sevenDay": 42.0, "scoped:Fable": 48.0},
            {window.name: window.used_percent for window in account.windows},
        )
        evaluation = self.daemon.evaluate_account(
            account, self.daemon.PolicyConfig(), self.NOW
        )
        self.assertTrue(evaluation.known)
        result = self.daemon.evaluate(
            snapshot,
            self.daemon.PolicyState(),
            self.daemon.PolicyConfig(harvest_enabled=False),
            self.NOW,
        )
        switches = [
            decision
            for decision in result.decisions
            if isinstance(decision, self.daemon.SwitchDecision)
        ]
        self.assertEqual(["4"], [decision.to_account_id for decision in switches])

        state["claudeInvisible"]["4"] = {"since": self.NOW - 600.0}
        with patch.object(self.daemon, "notify") as notify:
            self.daemon.scan_invisible_claude_accounts(
                {"invisibleThresholdSeconds": 300},
                state,
                snapshot,
                self.NOW,
                self.log,
            )
        notify.assert_not_called()
        self.assertNotIn("4", state["claudeInvisible"])
        self.assertFalse(any(
            entry.get("kind") == "account-unusable"
            for entry in state["incidents"].values()
        ))
        log_text = self.log.path.read_text(encoding="utf-8")
        self.assertNotIn("direct fallback incomplete", log_text)
        self.assertNotIn("INVISIBLE CLAUDE ACCOUNT", log_text)

    def test_saved_live_zero_null_windows_are_complete_and_fable_admissible(self):
        state, snapshot = self._collect_gus_snapshot(LIVE_NULL_RESETS_FIXTURE)
        account = next(a for a in snapshot.accounts if a.account_id == "4")

        self.assertTrue(account.reset_evidence_complete)
        self.assertTrue(account.valid_observation)
        self.assertEqual(
            {
                "fiveHour": (0.0, None),
                "sevenDay": (0.0, None),
                "scoped:Fable": (0.0, None),
            },
            {
                window.name: (window.used_percent, window.resets_at)
                for window in account.windows
            },
        )
        evaluation = self.daemon.evaluate_account(
            account, self.daemon.PolicyConfig(), self.NOW
        )
        self.assertTrue(evaluation.known)
        self.assertTrue(evaluation.healthy)
        self.assertEqual(100.0, self.daemon.fable_headroom_percent(evaluation))
        result = self.daemon.evaluate(
            snapshot,
            self.daemon.PolicyState(),
            self.daemon.PolicyConfig(harvest_enabled=False),
            self.NOW,
        )
        _headroom, admissible = self.daemon.fable_reserve(result)
        self.assertIn("4", admissible)
        state["claudeInvisible"]["4"] = {"since": self.NOW - 600.0}
        self.daemon.scan_invisible_claude_accounts(
            {"invisibleThresholdSeconds": 300},
            state,
            snapshot,
            self.NOW,
            self.log,
        )
        self.assertNotIn("4", state["claudeInvisible"])

    def test_positive_window_without_reset_is_unknown_for_every_window_class(self):
        cases = {
            "session": [
                {"kind": "session", "percent": 1.0, "resets_at": None},
                {"kind": "weekly_all", "percent": 2.0, "resets_at": "2030-01-01T00:00:00Z"},
            ],
            "weekly": [
                {"kind": "session", "percent": 0.0, "resets_at": None},
                {"kind": "weekly_all", "percent": 2.0, "resets_at": None},
                {
                    "kind": "weekly_scoped",
                    "percent": 3.0,
                    "resets_at": "2030-01-01T00:00:00Z",
                    "is_active": True,
                    "scope": {"model": {"display_name": "Fable"}},
                },
            ],
            "scoped": [
                {"kind": "session", "percent": 0.0, "resets_at": None},
                {"kind": "weekly_all", "percent": 2.0, "resets_at": "2030-01-01T00:00:00Z"},
                {
                    "kind": "weekly_scoped",
                    "percent": 3.0,
                    "resets_at": None,
                    "is_active": True,
                    "scope": {"model": {"display_name": "Fable"}},
                },
            ],
        }
        for name, limits in cases.items():
            with self.subTest(window=name):
                self.assertEqual(tuple(), self._direct_windows({"limits": limits}))

    def test_complete_observation_silently_resolves_delivered_unusable_incident(self):
        state, snapshot = self._collect_gus_snapshot()
        iid = self.daemon.incident_id("claude", "4", "account-unusable")
        state["claudeInvisible"]["4"] = {
            "since": self.NOW - 600.0,
            "notifiedAt": self.NOW - 300.0,
        }
        state["incidents"][iid] = {
            "id": iid,
            "provider": "claude",
            "subject": "4",
            "kind": "account-unusable",
            "class": "unknown",
            "status": "open",
            "generation": 1,
            "openSent": True,
            "detail": "unavailable despite direct fallback",
        }

        with patch.object(self.daemon, "notify") as notify:
            self.daemon.scan_invisible_claude_accounts(
                {"invisibleThresholdSeconds": 300},
                state,
                snapshot,
                self.NOW,
                self.log,
                notifications_enabled=True,
            )

        notify.assert_not_called()
        self.assertEqual("resolved", state["incidents"][iid]["status"])
        self.assertEqual(self.NOW, state["incidents"][iid]["resolvedAt"])
        self.assertNotIn("event=RESOLVE", self.log.path.read_text(encoding="utf-8"))
