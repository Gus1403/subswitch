"""Unserviceable plans must be excluded without moving lifecycle-owned work."""

import base64
import hashlib
import io
import json
import os
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tests.test_codex_authfail_0926 import AuthFailureFixtures
from tests.test_inc45_fold56 import Fold56ResumeTestCase
from tests.test_subswitchd_unit import Response, SubswitchdTestCase


SUBSCRIPTION = (
    "Claude Code can't use your Claude subscription, usually because a payment "
    "is past due · Pay or renew at https://claude.ai/settings/billing"
)


def token(plan, now):
    claims = {
        "iat": int(now - 60), "exp": int(now + 3600),
        "https://api.openai.com/auth": {"chatgpt_plan_type": plan},
    }
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return "x.%s.x" % body


class AccountUnusableTests(AuthFailureFixtures, SubswitchdTestCase):
    def capture(self, text):
        return "● %s\n────────────────────────\n❯\u00a0\n────────────────────────\n  Fable 5 | ctx: 10/100 (10%%) | master\n" % text

    def test_subscription_requires_latest_synthetic_api_error(self):
        d = self.d
        path = Path(self.tempdir.name) / "transcript.jsonl"
        session = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        def event(model, error=None):
            row = {"type": "assistant", "sessionId": session,
                   "timestamp": "2026-11-04T20:00:00.000Z",
                   "message": {"role": "assistant", "model": model,
                               "content": [{"type": "text", "text": SUBSCRIPTION}]}}
            if error:
                row.update(isApiErrorMessage=True, error=error)
            return row
        quoted = event("claude-opus-4-1")
        for text in (
            "Claude Code can't use your Claude subscription, usually because a payment is past due — that is exactly what customer-a showed; I moved it to ~/.claude.",
            "Claude Code can't use your Claude subscription (the payment banner) is what the customer saw.",
        ):
            quoted["message"]["content"][0]["text"] = text
            path.write_text(json.dumps(quoted) + "\n")
            self.assertEqual({}, d._claude_subscription_error_evidence(
                {"jsonlPath": str(path), "sessionId": session, "agentStartEpoch": 1793800000}))
        for code in ("oauth_org_not_allowed", "account_on_hold", "billing_error"):
            with self.subTest(code=code):
                good = event("<synthetic>", code)
                path.write_text(json.dumps(quoted) + "\n" + json.dumps(good) + "\n")
                self.assertEqual(code, d._claude_subscription_error_evidence(
                    {"jsonlPath": str(path), "sessionId": session, "agentStartEpoch": 1793800000})["error"])
        record_model = event("", "billing_error")
        record_model["model"] = "<synthetic>"
        path.write_text(json.dumps(record_model) + "\n")
        self.assertEqual("billing_error", d._claude_subscription_error_evidence(
            {"jsonlPath": str(path), "sessionId": session, "agentStartEpoch": 1793800000})["error"])
        later_non_error = event("<synthetic>")
        path.write_text(path.read_text() + json.dumps(later_non_error) + "\n")
        self.assertNotIn("error", d._claude_subscription_error_evidence(
            {"jsonlPath": str(path), "sessionId": session, "agentStartEpoch": 1793800000}))
        path.write_text(json.dumps(record_model) + "\n")
        path.write_text(path.read_text() + json.dumps(quoted) + "\n")
        self.assertNotIn("error", d._claude_subscription_error_evidence(
            {"jsonlPath": str(path), "sessionId": session, "agentStartEpoch": 1793800000}))
        for code in ("rate_limit", "overloaded", "server_error", "authentication_failed"):
            path.write_text(json.dumps(event("<synthetic>", code)) + "\n")
            self.assertNotIn("error", d._claude_subscription_error_evidence(
                {"jsonlPath": str(path), "sessionId": session, "agentStartEpoch": 1793800000}))
        self.assertEqual({}, d._claude_subscription_error_evidence(
            {"jsonlPath": "", "sessionId": session, "agentStartEpoch": 1793800000}))

    def test_subscription_error_is_bound_to_current_process(self):
        d = self.d
        path = Path(self.tempdir.name) / "session.jsonl"
        session = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        error_at = 1793822400.0
        row = {"type": "assistant", "sessionId": session,
               "timestamp": "2026-11-04T20:00:00.000Z", "isApiErrorMessage": True,
               "error": "billing_error", "message": {"model": "<synthetic>",
               "content": [{"type": "text", "text": SUBSCRIPTION}]}}
        path.write_text(json.dumps(row) + "\n")
        hit = {"jsonlPath": str(path), "sessionId": session,
               "agentStartEpoch": error_at - 1}
        self.assertEqual("billing_error", d._claude_subscription_error_evidence(hit)["error"])
        self.assertEqual({}, d._claude_subscription_error_evidence(
            {**hit, "agentStartEpoch": error_at + 1}))
        answer = {**row, "timestamp": "2026-11-04T20:01:00.000Z",
                  "message": {"model": "claude-opus-4-1",
                              "content": [{"type": "text", "text": "Working"}]}}
        answer.pop("error")
        answer.pop("isApiErrorMessage")
        path.write_text(path.read_text() + json.dumps(answer) + "\n")
        self.assertEqual({}, d._claude_subscription_error_evidence(hit))
        self.assertIn("realAfterErrorAt", d._claude_subscription_error_evidence(
            {**hit, "agentStartEpoch": error_at + 1}))

    def test_unchanged_subscription_tail_is_parsed_once(self):
        d = self.d
        path = Path(self.tempdir.name) / "cached.jsonl"
        session = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
        row = {"type": "assistant", "sessionId": session,
               "timestamp": "2026-11-04T20:00:00.000Z", "isApiErrorMessage": True,
               "error": "billing_error", "message": {"model": "<synthetic>",
               "content": [{"type": "text", "text": SUBSCRIPTION}]}}
        path.write_text(json.dumps(row) + "\n")
        hit = {"jsonlPath": str(path), "sessionId": session,
               "agentStartEpoch": 1793800000}
        original = d.json.loads
        with patch.object(d.json, "loads", wraps=original) as parse:
            self.assertIn("error", d._claude_subscription_error_evidence(hit))
            first = parse.call_count
            self.assertIn("error", d._claude_subscription_error_evidence(hit))
            self.assertEqual(first, parse.call_count)

    def test_subscription_tail_reads_no_more_than_snapshot_limit(self):
        d = self.d
        session = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
        row = {"type": "assistant", "sessionId": session,
               "timestamp": "2026-11-04T20:00:00.000Z", "isApiErrorMessage": True,
               "error": "billing_error", "message": {"model": "<synthetic>",
               "content": [{"type": "text", "text": SUBSCRIPTION}]}}
        data = b"x" * (4 * 1024 * 1024) + b"\n" + json.dumps(row).encode() + b"\n"
        class TrackedFile(io.BytesIO):
            def __init__(self, payload):
                super().__init__(payload)
                self.max_read = 0
            def fileno(self):
                return 99
            def read(self, size=-1):
                if size < 0:
                    raise AssertionError("unbounded transcript read")
                self.max_read = max(self.max_read, size)
                return super().read(size)
        source = TrackedFile(data)
        with patch.object(Path, "open", return_value=source), patch.object(
            d.os, "fstat", return_value=SimpleNamespace(st_size=len(data), st_mtime_ns=1)):
            self.assertEqual("billing_error", d._claude_subscription_error_evidence({
                "jsonlPath": "/fixture/large.jsonl", "sessionId": session,
                "agentStartEpoch": 1793800000})["error"])
        self.assertLessEqual(source.max_read, 4 * 1024 * 1024)

    def test_non_subscription_screen_does_not_read_transcript(self):
        d = self.d
        home = str(Path(self.tempdir.name) / "claude-1")
        listing = "%1\t901\tclaude\t0\twork\t0\t/tmp\t@1\t$1\tclaude\n"
        def command(arguments, **_kwargs):
            if arguments[1] == "list-panes":
                return 0, listing, ""
            if arguments[1] == "capture-pane":
                return 0, self.capture("Working on the task"), ""
            return 0, "", ""
        with patch.object(d, "run_command", side_effect=command), patch.object(
            d, "_pane_claude_info", return_value={"home": home, "claudePid": "901",
                                                  "pids": ["901"], "directChildPids": []}), patch.object(
            d, "claude_live_uuid", return_value=("argv", "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")), patch.object(
            d, "_claude_subscription_error_evidence", side_effect=AssertionError("unnecessary tail read")):
            d.scan_claude_panes(d.default_state(), time.time(), self.log,
                                inventory_source=lambda: {"901": {"start_time": 1000}},
                                config={"homes": [home]})

    def test_quoted_banner_in_pane_does_not_latch_account(self):
        d = self.d
        session = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        home = str(Path(self.tempdir.name) / "claude-1")
        transcript = Path(self.tempdir.name) / "session.jsonl"
        captured = self.capture(
            "Claude Code can't use your Claude subscription (the payment banner) is what the customer saw.")
        listing = "%1\t901\tclaude\t0\twork\t0\t/tmp\t@1\t$1\tclaude\n"
        def command(arguments, **_kwargs):
            if arguments[1] == "list-panes":
                return 0, listing, ""
            if arguments[1] == "capture-pane":
                return 0, captured, ""
            return 0, "", ""
        def write_record(model, error=None):
            # Inside the fake process lifetime (age 1,000,000 s): a fixed
            # 2026-11-04 date predates that start once the wall clock passes
            # Nov 15, and the guard then rightly discards the error.
            stamp = datetime.fromtimestamp(time.time() - 60, timezone.utc)
            record = {"type": "assistant", "sessionId": session,
                      "timestamp": stamp.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                      "message": {"role": "assistant", "model": model,
                                  "content": [{"type": "text", "text": SUBSCRIPTION}]}}
            if error:
                record.update(isApiErrorMessage=True, error=error)
            transcript.write_text(json.dumps(record) + "\n")
        def scan():
            state = d.default_state()
            inventory = []
            with patch.object(d, "run_command", side_effect=command), patch.object(
                d, "_pane_claude_info", return_value={"home": home, "claudePid": "901",
                                                    "pids": ["901"], "directChildPids": []}), patch.object(
                d, "claude_live_uuid", return_value=("argv", session)), patch.object(
                d, "_claude_exact_transcript", return_value=transcript):
                hits = d.scan_claude_panes(state, time.time(), self.log,
                                           inventory_source=lambda: {"901": {"start_time": 1000, "age_seconds": 1000000}},
                                           config={"homes": [home]}, pane_inventory=inventory)
            return hits, inventory
        write_record("claude-opus-4-1")
        _hits, inventory = scan()
        self.assertFalse(any(hit.get("authDead") for hit in inventory))
        write_record("<synthetic>", "billing_error")
        _hits, inventory = scan()
        self.assertTrue(any(hit.get("subscriptionUnusable") for hit in inventory))

    def test_login_signatures_keep_linux_port_prompt_behavior(self):
        for prompt in ("❯\u00a0", "❯ /login", "❯ continue", '❯ Try "refactor auth.py"'):
            with self.subTest(prompt=prompt):
                capture = self.capture("Please run /login").replace("❯\u00a0", prompt)
                self.assertIsNotNone(self.d._claude_auth_dead_match(
                    capture, self.d.DEFAULT_CLAUDE_AUTH_DEAD_SIGNATURES))

    def test_authentication_failed_transcript_uses_login_path(self):
        d = self.d
        home = str(Path(self.tempdir.name) / "claude-1")
        session = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
        path = Path(self.tempdir.name) / "login.jsonl"
        listing = "%1\t901\tclaude\t0\twork\t0\t/tmp\t@1\t$1\tclaude\n"
        for status in ("Login expired · Please run /login",
                       "Please run /login · API Error: 401",
                       "Please run /login · API Error: 403 Access to this model requires an access grant"):
            with self.subTest(status=status):
                row = {"type": "assistant", "sessionId": session,
                       "timestamp": "2026-11-04T20:00:00.000Z",
                       "isApiErrorMessage": True, "error": "authentication_failed",
                       "message": {"model": "<synthetic>", "content": [
                           {"type": "text", "text": status}]}}
                path.write_text(json.dumps(row) + "\n")
                def command(arguments, **_kwargs):
                    if arguments[1] == "list-panes":
                        return 0, listing, ""
                    if arguments[1] == "capture-pane":
                        return 0, self.capture(status), ""
                    return 0, "", ""
                now = time.time()
                inventory = []
                with patch.object(d, "run_command", side_effect=command), patch.object(
                    d, "_pane_claude_info", return_value={"home": home, "claudePid": "901",
                                                          "pids": ["901"], "directChildPids": []}), patch.object(
                    d, "claude_live_uuid", return_value=("argv", session)), patch.object(
                    d, "_claude_exact_transcript", return_value=path):
                    hits = d.scan_claude_panes(d.default_state(), now, self.log,
                        inventory_source=lambda: {"901": {"start_time": 1000,
                                                          "age_seconds": now - 1793800000}},
                        config={"homes": [home]}, pane_inventory=inventory)
                if status == "Login expired · Please run /login":
                    self.assertTrue(any(hit.get("authDead") for hit in hits))
                self.assertFalse(any(hit.get("subscriptionUnusable") for hit in inventory))

    def test_subscription_shadow_survives_refresh_and_blocks_race(self):
        d = self.d
        home = Path(self.tempdir.name) / "claude-1"
        home.mkdir()
        credential = home / ".credentials.json"
        def write_token(value):
            credential.write_text(json.dumps({"claudeAiOauth": {"accessToken": value,
                                                                  "expiresAt": 9e12}}))
            credential.chmod(0o600)
        write_token("old")
        old_digest = hashlib.sha256(b"old").hexdigest()
        state = d.default_state()
        state.setdefault("claudeVerifiedProfiles", {})["1"] = {
            "digest": "a" * 64, "accessTokenDigest": old_digest}
        config = {"homes": [str(home)]}
        snapshot = d.ProviderSnapshot("claude", "1", (d.AccountSnapshot(
            "1", (d.Window("fiveHour", 10, d.WindowKind.FIVE_HOUR, 200000),),
            100000, None, credential_usable=True, valid_observation=True),))
        hit = {"pane": "%1", "session": "program-1", "home": str(home),
               "accountId": "1", "authDead": True, "subscriptionUnusable": True,
               "subscriptionErrorAt": 99999, "scannedAt": 100000,
               "fingerprint": "synthetic"}
        d.apply_claude_auth_hits(snapshot, [hit], config, state)
        episode = state["claudeSubscriptionUnusable"]["1"]
        self.assertEqual(100000, episode["firstShadowAt"])
        self.assertFalse(d._subscription_unusable_move_allowed(hit, state, 103600, self.log))
        write_token("new")
        self.assertFalse(d._subscription_unusable_move_allowed(hit, state, 103600, self.log))
        state["claudeVerifiedProfiles"]["1"]["accessTokenDigest"] = hashlib.sha256(b"new").hexdigest()
        d.apply_claude_auth_hits(snapshot, [hit], config, state)
        self.assertEqual(100000, state["claudeSubscriptionUnusable"]["1"]["firstShadowAt"])
        self.assertTrue(d._subscription_unusable_move_allowed(hit, state, 186400, self.log))

    def test_login_hit_on_subscription_slot_is_not_shadowed(self):
        state = self.d.default_state()
        state["claudeSubscriptionUnusable"]["1"] = {
            "home": "/fixture/home", "firstShadowAt": 100000,
            "accountDigest": "a" * 64}
        hit = {"accountId": "1", "home": "/fixture/home", "authDead": True,
               "subscriptionUnusable": False}
        self.assertTrue(self.d._subscription_unusable_move_allowed(hit, state, 100001, self.log))

    def test_subscription_does_not_clear_after_new_paid_profile_and_usage_probe(self):
        d = self.d
        state = d.default_state()
        home_path = Path(self.tempdir.name) / "claude-1"
        home_path.mkdir()
        credential = home_path / ".credentials.json"
        credential.write_text(json.dumps({"claudeAiOauth": {"accessToken": "paid-token"}}))
        credential.chmod(0o600)
        current_digest = hashlib.sha256(b"paid-token").hexdigest()
        home = str(home_path)
        config = {"homes": [home]}
        state["claudeSubscriptionUnusable"]["1"] = {
            "home": home, "accountDigest": "a" * 64,
            "firstShadowAt": 100000, "errorAt": 100000}
        state.setdefault("claudeVerifiedProfiles", {})["1"] = {
            "digest": "a" * 64, "at": 100100, "accessTokenDigest": current_digest}
        state["planVerdicts"]["claude|1|paid@example.com|" + current_digest] = {
            "verdict": d.PLAN_USABLE, "at": 100100}
        snapshot = d.ProviderSnapshot("claude", "1", (d.AccountSnapshot(
            "1", (d.Window("fiveHour", 10, d.WindowKind.FIVE_HOUR, 200000),),
            100200, None, credential_usable=True, probe_succeeded_at=100200),))
        stale_hit = {"pane": "%1", "home": home, "authDead": True,
                     "subscriptionUnusable": True, "subscriptionErrorAt": 100000,
                     "scannedAt": 100000}
        overlaid = d.apply_claude_auth_hits(snapshot, [stale_hit], config, state)
        self.assertIn("1", state["claudeSubscriptionUnusable"])
        self.assertFalse(overlaid.accounts[0].credential_usable)

    def test_same_process_answer_cannot_clear_subscription_episode(self):
        d = self.d
        home = str(Path(self.tempdir.name) / "claude-1")
        session = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"
        path = Path(self.tempdir.name) / "answer.jsonl"
        error = {"type": "assistant", "sessionId": session,
                 "timestamp": "2026-11-04T20:00:00.000Z", "isApiErrorMessage": True,
                 "error": "billing_error", "message": {"model": "<synthetic>",
                 "content": [{"type": "text", "text": SUBSCRIPTION}]}}
        answer = {"type": "assistant", "sessionId": session,
                  "timestamp": "2026-11-04T20:01:00.000Z",
                  "message": {"model": "claude-opus-4-1",
                  "content": [{"type": "text", "text": "I can answer"}]}}
        path.write_text(json.dumps(error) + "\n" + json.dumps(answer) + "\n")
        state = d.default_state()
        state["claudeSubscriptionUnusable"]["1"] = {
            "home": home, "accountDigest": "a" * 64,
            "errorAt": 1793822400, "firstShadowAt": 1793822400}
        listing = "%1\t901\tclaude\t0\twork\t0\t/tmp\t@1\t$1\tclaude\n"
        def command(arguments, **_kwargs):
            if arguments[1] == "list-panes":
                return 0, listing, ""
            if arguments[1] == "capture-pane":
                return 0, self.capture("I can answer"), ""
            return 0, "", ""
        now = time.time()
        with patch.object(d, "run_command", side_effect=command), patch.object(
            d, "_pane_claude_info", return_value={"home": home, "claudePid": "901",
                                                  "pids": ["901"], "directChildPids": []}), patch.object(
            d, "claude_live_uuid", return_value=("argv", session)), patch.object(
            d, "_claude_exact_transcript", return_value=path):
            d.scan_claude_panes(state, now, self.log,
                inventory_source=lambda: {"901": {"start_time": 1000,
                                                  "age_seconds": now - 1793800000}},
                config={"homes": [home]})
            self.assertIn("1", state["claudeSubscriptionUnusable"])
            d.scan_claude_panes(state, now, self.log,
                inventory_source=lambda: {"901": {"start_time": 1001,
                                                  "age_seconds": now - 1793822430}},
                config={"homes": [home]})
        self.assertNotIn("1", state["claudeSubscriptionUnusable"])

    def test_subscription_status_forms_are_auth_dead_and_customer_words_are_not(self):
        d = self.d
        for text in (
            SUBSCRIPTION, SUBSCRIPTION.replace("can't", "can’t"),
            "Error during compaction: " + SUBSCRIPTION,
            "Error during compaction: " + SUBSCRIPTION.replace("can't", "can’t"),
            SUBSCRIPTION.replace("usually because", "usually\n  because"),
        ):
            with self.subTest(text=text):
                self.assertIsNotNone(d.claude_auth_dead_fingerprint(
                    self.capture(text), 80, d.DEFAULT_CLAUDE_AUTH_DEAD_SIGNATURES, "%1"))
        self.assertIsNone(d.claude_auth_dead_fingerprint(
            self.capture("Customer says their subscription payment is past due"),
            80, d.DEFAULT_CLAUDE_AUTH_DEAD_SIGNATURES, "%1"))

    def test_fresh_free_codex_downgrades_and_stale_free_is_unknown(self):
        now = time.time()
        fresh = {"tokens": {"id_token": token("free", now)}}
        stale = {"tokens": {"id_token": token("free", now - 7200)}}
        self.assertEqual(self.d.PLAN_DOWNGRADED,
                         self.d._codex_plan_verdict("/unused", now, fresh)[0])
        self.assertEqual(self.d.PLAN_UNKNOWN,
                         self.d._codex_plan_verdict("/unused", now, stale)[0])
        state = self.d.default_state()
        self.assertEqual(self.d.PLAN_DOWNGRADED, self.d._plan_gate(
            "codex|/unused|fixture", "Codex fixture",
            lambda: self.d._codex_plan_verdict("/unused", now, fresh),
            state, now, self.log, notifications_enabled=False,
            provider="codex", subject="/unused", incident_phase=True))
        self.assertEqual(self.d.PLAN_DOWNGRADED, self.d._plan_gate(
            "codex|/unused|fixture", "Codex fixture",
            lambda: self.fail("cached verdict should prevent another read"),
            state, now + 60, self.log, notifications_enabled=False,
            provider="codex", subject="/unused", incident_phase=True))
        self.assertEqual(1, state["operationalCounters"]["codex_plan_downgraded"])

    def test_free_codex_downgrade_survives_stale_token_same_digest(self):
        d = self.d
        state = d.default_state()
        key = "codex|/fixture/home|unchanged-auth-digest"
        now = 100000.0
        self.assertEqual(d.PLAN_DOWNGRADED, d._plan_gate(
            key, "Codex fixture", lambda: (d.PLAN_DOWNGRADED, {"fresh": True}),
            state, now, self.log, notifications_enabled=False, provider="codex"))
        self.assertEqual(d.PLAN_DOWNGRADED, d._plan_gate(
            key, "Codex fixture", lambda: (d.PLAN_UNKNOWN, {"fresh": False}),
            state, now + 90000, self.log, notifications_enabled=False,
            provider="codex"))
        self.assertEqual(d.PLAN_USABLE, d._plan_gate(
            "codex|/fixture/home|new-auth-digest", "Codex fixture",
            lambda: (d.PLAN_USABLE, {"fresh": True}), state, now + 90001,
            self.log, notifications_enabled=False, provider="codex"))

    def test_plan_cache_max_one_hour_and_refusal_preserves_timestamp(self):
        d = self.d
        state = d.default_state()
        key = "claude|1|paid@example.com|token-a"
        self.assertEqual(d.PLAN_USABLE, d._plan_gate(
            key, "Claude paid", lambda: (d.PLAN_USABLE, {}), state, 100000,
            self.log, notifications_enabled=False, provider="claude"))
        entry = state["planVerdicts"][key]
        for refusal in ("interval", "retry-after", "backoff"):
            self.assertEqual(d.PLAN_USABLE, d._plan_gate(
                key, "Claude paid", lambda r=refusal: (d.PLAN_UNKNOWN, {"refusal_reason": r}),
                state, 103600, self.log, notifications_enabled=False,
                provider="claude"))
            self.assertEqual(100000, entry["at"])
        self.assertEqual(d.PLAN_DOWNGRADED, d._plan_gate(
            key, "Claude paid", lambda: (d.PLAN_DOWNGRADED, {}), state,
            103601, self.log, notifications_enabled=False, provider="claude"))
        self.assertEqual(d.PLAN_USABLE, d._plan_gate(
            "claude|1|paid@example.com|token-b", "Claude paid",
            lambda: (d.PLAN_USABLE, {}), state, 103602, self.log,
            notifications_enabled=False, provider="claude"))

    def test_new_claude_token_preserves_downgrade_until_profile_answers(self):
        d = self.d
        state = d.default_state()
        old_key = "claude|1|free@example.com|old-token"
        new_key = "claude|1|free@example.com|new-token"
        state["planVerdicts"][old_key] = {"verdict": d.PLAN_DOWNGRADED, "at": 100000}
        result = d._plan_gate(
            new_key, "Claude free", lambda: (d.PLAN_UNKNOWN, {"refusal_reason": "interval"}),
            state, 100100, self.log, notifications_enabled=False, provider="claude")
        self.assertEqual(d.PLAN_DOWNGRADED, result)
        self.assertEqual([new_key], list(state["planVerdicts"]))

    def test_lifecycle_registry_unknown_and_released_records(self):
        d = self.d
        registry = Path(self.tempdir.name) / "lifecycle"
        with patch.object(d, "LIFECYCLE_REGISTRY_DIR", registry):
            self.assertIsNone(d._lifecycle_active_owners())
            registry.mkdir()
            (registry / "active.json").write_text(json.dumps({"session": "customer-active", "active": True}))
            (registry / "released.json").write_text(json.dumps({"session": "customer-released", "active": False}))
            (registry / "ended.json").write_text(json.dumps({"session": "customer-ended", "released_at": "now"}))
            self.assertEqual({"customer-active"}, d._lifecycle_active_owners())
            self.assertFalse(d._lifecycle_owns_session("customer-released"))
            self.assertFalse(d._lifecycle_owns_session("customer-ended"))
            (registry / "broken.json").write_text("{")
            self.assertIsNone(d._lifecycle_active_owners())
            self.assertTrue(d._lifecycle_owns_session("program-1"))

    def test_lifecycle_metadata_files_do_not_block_owners(self):
        d = self.d
        registry = Path(self.tempdir.name) / "lifecycle"
        registry.mkdir()
        (registry / "lead.json").write_text(json.dumps({"session": "customer-a", "active": True}))
        (registry / "_crm.json").write_text("{")
        (registry / "metadata.json").write_text(json.dumps({"kind": "status"}))
        (registry / "released.json").write_text(json.dumps({"session": "customer-a", "released_at": "now"}))
        with patch.object(d, "LIFECYCLE_REGISTRY_DIR", registry):
            self.assertEqual({"customer-a"}, d._lifecycle_active_owners())

    def test_lifecycle_skip_applies_only_to_subscription_resume(self):
        d = self.d
        config = {"watcher": {"autoResume": True}, "_resumeMode": "enforce"}
        result = d.PolicyResult((), d.PolicyState(), ())
        hit = {"pane": "%1", "session": "customer-a", "home": "/fixture/home",
               "fingerprint": "login", "authDead": True}
        with patch.object(d, "reconcile_claude_replacement_reservations"), patch.object(
            d, "_lifecycle_active_owners", return_value={"customer-a"}), patch.object(
            d, "_lifecycle_owns_session", return_value=True):
            login_state = d.default_state()
            d.resume_claude_panes([hit], result, config, login_state, 100000,
                                  True, self.log, inventory_source=lambda: {})
            self.assertIn("%1", login_state["claudePanes"])
            subscription_state = d.default_state()
            d.resume_claude_panes([{**hit, "subscriptionUnusable": True}], result,
                                  config, subscription_state, 100000, True,
                                  self.log, inventory_source=lambda: {})
            self.assertNotIn("%1", subscription_state["claudePanes"])

    def test_codex_resume_ignores_lifecycle_registry(self):
        d = self.d
        hit = {"pane": "%1", "session": "program-1", "home": "/old",
               "sessionId": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
               "fingerprint": "usage-limit"}
        state = d.default_state()
        with patch.object(d, "_lifecycle_owns_session", return_value=True):
            d.resume_panes([hit], "/new", {"watcher": {"autoResume": True},
                        "_resumeMode": "shadow"}, state, 100000, False, True,
                        self.log, inventory_source=lambda: {})
        self.assertIn("%1", state["panes"])


    def test_all_walled_claude_fleet_queues_owner_alert(self):
        d = self.d
        home = str(Path(self.tempdir.name) / "claude-1")
        state = d.default_state()
        snapshot = d.ProviderSnapshot("claude", "1", (d.AccountSnapshot(
            "1", (d.Window("fiveHour", 100, d.WindowKind.FIVE_HOUR, 200000),),
            100000, None),))
        intents = []
        with patch.object(d, "_claude_walled_slots", return_value={"1"}), patch.object(
            d, "_claude_fleet_confirmed_unusable", return_value=True):
            d.scan_unusable_claude_fleet(
                {"homes": [home], "invisibleThresholdSeconds": 0},
                state, snapshot, 100000, self.log, False,
                post_lock_fleet_alerts=intents)
            d.scan_unusable_claude_fleet(
                {"homes": [home], "invisibleThresholdSeconds": 0},
                state, snapshot, 100001, self.log, False,
                post_lock_fleet_alerts=intents)
        self.assertEqual(["claude", "claude"], [item["provider"] for item in intents])

    def test_codex_owner_alert_rejects_unproven_latch_and_stale_100(self):
        d = self.d
        home = self.home("codex-a", "acct-a")
        state = d.default_state()
        config = {"homes": [str(home)]}
        snapshot = d.ProviderSnapshot("codex", str(home), (d.AccountSnapshot(
            str(home), (d.Window("fiveHour", 100, d.WindowKind.FIVE_HOUR, 100000),),
            1, None),))
        with patch.object(d, "_codex_home_admissibility_reasons", return_value={str(home): "latched-unproven"}):
            self.assertFalse(d._codex_fleet_confirmed_unusable(config, state, snapshot, 100000))
        with patch.object(d, "_codex_home_admissibility_reasons", return_value={str(home): "100%"}):
            self.assertFalse(d._codex_fleet_confirmed_unusable(config, state, snapshot, 100000))

    def test_subscription_hit_overlays_healthy_telemetry_as_unusable(self):
        d = self.d
        windows = (d.Window("fiveHour", 10.0, d.WindowKind.FIVE_HOUR, 200000.0),)
        snapshot = d.ProviderSnapshot("claude", "1", (
            d.AccountSnapshot("1", windows, 100000.0, None,
                              credential_usable=True, valid_observation=True),
        ))
        home = str(Path(self.tempdir.name) / "claude-1")
        hit = {"pane": "%1", "home": home, "authDead": True,
               "subscriptionUnusable": True, "fingerprint": "banner-1",
               "scannedAt": 100000.0}
        state = d.default_state()
        overlaid = d.apply_claude_auth_hits(
            snapshot, [hit], {"homes": [home]}, state)
        self.assertFalse(overlaid.accounts[0].credential_usable)
        self.assertEqual("credentials-empty", overlaid.accounts[0].error)
        self.assertEqual(1, state["operationalCounters"]["claude_account_unusable_detected"])
        second = {**hit, "pane": "%2", "fingerprint": "banner-2"}
        d.apply_claude_auth_hits(snapshot, [second], {"homes": [home]}, state)
        self.assertEqual(1, state["operationalCounters"]["claude_account_unusable_detected"])
        retained = d.apply_claude_auth_hits(snapshot, [], {"homes": [home]}, state)
        self.assertFalse(retained.accounts[0].credential_usable)

    def test_dead_slot_sibling_keeps_subscription_shadow(self):
        d = self.d
        home = str(Path(self.tempdir.name) / "claude-1")
        state = d.default_state()
        state["claudeSubscriptionUnusable"]["1"] = {
            "home": home, "accountDigest": "a" * 64, "firstShadowAt": 100000}
        snapshot = d.ProviderSnapshot("claude", "1", (
            d.AccountSnapshot("1", tuple(), 100000, "credentials-empty"),))
        result = d.PolicyResult((), d.PolicyState(
            auth_dead_accounts={"claude": {"1": True}}), ())
        hits = []
        d._append_dead_claude_slot_hits(
            hits, [{"pane": "%2", "session": "customer-a", "home": home}],
            snapshot, result, {"homes": [home]}, state)
        self.assertEqual(1, len(hits))
        self.assertTrue(hits[0]["subscriptionUnusable"])
        self.assertFalse(d._subscription_unusable_move_allowed(hits[0], state, 100001, self.log))

    def test_telemetry_claude_free_profile_is_cached_and_downgrades(self):
        d = self.d
        now = 100000.0
        home = Path(self.tempdir.name) / "claude-1"
        home.mkdir(mode=0o700)
        credential = home / ".credentials.json"
        credential.write_text(json.dumps({"claudeAiOauth": {
            "accessToken": "fixture-token", "expiresAt": 200000.0}}))
        credential.chmod(0o600)
        payload = self.claude_payload()
        payload["accounts"][0]["accessTokenDigest"] = hashlib.sha256(
            b"fixture-token").hexdigest()
        profile = {
            "account": {"has_claude_max": False, "has_claude_pro": False},
            "organization": {"organization_type": "claude_free",
                             "subscription_status": "canceled",
                             "rate_limit_tier": "default_claude_ai"},
        }
        state = d.default_state()
        self.seed_claude_identity(state, home)
        config = {"homes": [str(home)], "directFallback": False,
                  "planGuard": True, "identityGuard": False}
        changed_payload = json.loads(json.dumps(payload))
        changed_payload["accounts"][0]["accessTokenDigest"] = hashlib.sha256(
            b"second-token").hexdigest()
        with patch.object(d, "_run_claude_roster", side_effect=[
                (0, json.dumps(payload), ""), (0, json.dumps(payload), ""),
                (0, json.dumps(changed_payload), "")]), patch.object(
                              d.urllib.request, "urlopen", return_value=Response(profile)) as request:
            first = d.collect_claude(config, now, self.log, state, telemetry=True)
            second = d.collect_claude(config, now + 60.0, self.log, state, telemetry=True)
            credential.write_text(json.dumps({"claudeAiOauth": {
                "accessToken": "second-token", "expiresAt": 200000.0}}))
            credential.chmod(0o600)
            third = d.collect_claude(config, now + 120.0, self.log, state, telemetry=True)
        self.assertEqual(2, request.call_count)
        self.assertTrue(any(w.name == "plan-downgraded" for w in first.accounts[0].windows))
        self.assertTrue(any(w.name == "plan-downgraded" for w in second.accounts[0].windows))
        self.assertTrue(any(w.name == "plan-downgraded" for w in third.accounts[0].windows))
        self.assertEqual("canceled", next(iter(state["planVerdicts"].values()))
                         ["fields"]["subscription_status"])

    def test_telemetry_plan_profile_binds_25_hour_shadow(self):
        d = self.d
        home = Path(self.tempdir.name) / "claude-1"
        home.mkdir()
        (home / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {"accessToken": "token"}}))
        (home / ".credentials.json").chmod(0o600)
        state = d.default_state()
        config = {"homes": [str(home)]}
        data = {"account": {"email": "free@example.com", "has_claude_max": False},
                "organization": {"uuid": "org-1", "organization_type": "claude_free"}}
        with patch.object(d, "provider_call", return_value=SimpleNamespace(
                attempted=True, value=json.dumps(data).encode())):
            self.assertEqual(d.PLAN_DOWNGRADED, d._claude_plan_verdict(
                "token", state, "1", 100000, config, self.log)[0])
        self.assertTrue(state["claudeVerifiedProfiles"]["1"]["digest"])
        hit = {"pane": "%1", "session": "program-1", "home": str(home),
               "accountId": "1", "authDead": True, "subscriptionUnusable": True,
               "subscriptionErrorAt": 99999, "scannedAt": 100000,
               "fingerprint": "subscription"}
        snapshot = d.ProviderSnapshot("claude", "1", (d.AccountSnapshot(
            "1", (d.Window("fiveHour", 10, d.WindowKind.FIVE_HOUR, 200000),),
            100000, None, credential_usable=True, valid_observation=True),))
        d.apply_claude_auth_hits(snapshot, [hit], config, state)
        self.assertTrue(d._subscription_unusable_move_allowed(hit, state, 190000, self.log))

    def test_plan_rotate_excludes_then_auth_file_change_clears(self):
        first = self.home("codex-a", "acct-a")
        second = self.home("codex-b", "acct-b")
        self.write_fixture([first, second], first)
        code, stdout, stderr = self.run_main(
            "codex-rotate", "--exhausted", str(first), "--reason", "plan")
        self.assertEqual((0, str(second) + "\n", ""), (code, stdout, stderr))
        record = self.state()["codexAuthFailures"][str(first)]
        self.assertEqual("plan", record["reason"])
        self.assertEqual(1, self.state()["operationalCounters"]["codex_rotate_plan"])
        self.assertEqual({"admissible": False, "reason": "excluded", "resetAt": None},
                         json.loads(self.run_main("codex-home", "--check", str(first))[1]))
        auth = first / "auth.json"
        data = json.loads(auth.read_text())
        data["tokens"]["access_token"] = "relogged-token"
        auth.write_text(json.dumps(data))
        with patch.object(self.d, "_CODEX_AUTH_EPISODE", {}):
            self.assertNotIn(str(first), self.d.codex_auth_failure_exclusions(
                self.state(), [str(first)], time.time()))

    def test_plan_exclusion_counts_as_fleet_unusable_evidence(self):
        home = self.home("codex-a", "acct-a")
        now = time.time()
        state = self.d.default_state()
        config = {"homes": [str(home)]}
        with patch.object(self.d, "_write_coord_line", return_value=True):
            self.d.record_codex_auth_failure(
                config, state, str(home), now, self.log, reason="plan")
        snapshot = self.d.ProviderSnapshot("codex", str(home), (
            self.d.AccountSnapshot(str(home), tuple(), now, None),
        ))
        reasons = self.d._codex_fleet_unusable_evidence(
            config, state, snapshot, now)
        self.assertEqual({str(home): "plan-unusable"}, reasons)
        self.assertTrue(self.d._codex_fleet_confirmed_unusable(
            config, state, snapshot, now))
        auth = home / "auth.json"
        payload = json.loads(auth.read_text())
        payload["tokens"]["access_token"] = "replacement-token"
        auth.write_text(json.dumps(payload))
        self.assertFalse(self.d._codex_fleet_confirmed_unusable(
            config, state, snapshot, now + 1))

    def test_subscription_move_shadow_window_and_lifecycle_skip(self):
        d = self.d
        state = d.default_state()
        hit = {"pane": "%1", "session": "program-1", "accountId": "3",
               "home": "/fixture/claude-3", "fingerprint": "banner-1", "authDead": True,
               "subscriptionUnusable": True}
        state["claudeSubscriptionUnusable"]["3"] = {
            "fingerprint": "banner-1", "home": "/fixture/claude-3",
            "accountDigest": "a" * 64, "firstShadowAt": 100000.0}
        with patch.object(d, "_claude_home_access_token_digest", return_value="token"), patch.object(
            d, "_claude_subscription_identity", return_value="a" * 64):
            state.setdefault("claudeVerifiedProfiles", {})["3"] = {
                "digest": "a" * 64, "accessTokenDigest": "token"}
            self.assertFalse(d._subscription_unusable_move_allowed(hit, state, 100000.0, self.log))
            self.assertFalse(d._subscription_unusable_move_allowed(hit, state, 100000.0 + 86399, self.log))
            self.assertEqual(1, state["operationalCounters"]["would_move_unusable"])
            self.assertTrue(d._subscription_unusable_move_allowed(hit, state, 100000.0 + 86400, self.log))
        with patch.object(d, "reconcile_claude_replacement_reservations"), patch.object(
            d, "run_command", side_effect=AssertionError("must not move")):
            self.assertEqual([], d.resume_claude_panes(
                [hit], None,
                {"watcher": {"autoResume": True}, "_resumeMode": "enforce"},
                state, 100000.0 + 86399, True, self.log))
        registry = Path(self.tempdir.name) / "registry"
        registry.mkdir()
        (registry / "lead.json").write_text(json.dumps({"session": "customer-a"}))
        with patch.object(d, "LIFECYCLE_REGISTRY_DIR", registry):
            self.assertTrue(d._lifecycle_owns_session("customer-a"))
            self.assertFalse(d._lifecycle_owns_session("program-1"))
            lifecycle_hit = {**hit, "session": "customer-a"}
            with patch.object(d, "reconcile_claude_replacement_reservations"), patch.object(
                d, "run_command", side_effect=AssertionError("must not move")):
                self.assertEqual([], d.resume_claude_panes(
                    [lifecycle_hit], None,
                    {"watcher": {"autoResume": True}, "_resumeMode": "enforce"},
                    state, 100000.0 + 86401, True, self.log))

    def test_owner_fleet_alert_is_once_per_episode(self):
        state = self.d.default_state()
        tracked = state["claudeFleetUnusable"]
        with patch.dict(os.environ, {"SUBSWITCH_TEST_SUITE": ""}), patch.object(
            self.d, "run_command", return_value=(0, "", "")) as command:
            self.d._notify_owner_fleet_exhausted("claude", tracked, 100.0,
                                                    self.log, True)
            self.d._notify_owner_fleet_exhausted("claude", tracked, 200.0,
                                                    self.log, True)
            self.assertEqual(1, command.call_count)
            self.assertEqual("/home/owner/.agents/bin/owner-notify",
                             command.call_args.args[0][0])
            self.assertNotIn("--file", command.call_args.args[0])
            tracked.clear()
            self.d._notify_owner_fleet_exhausted("claude", tracked, 300.0,
                                                    self.log, True)
            self.assertEqual(2, command.call_count)

    def test_owner_alert_failed_delivery_retries_after_fifteen_minutes(self):
        d = self.d
        tracked = d.default_state()["claudeFleetUnusable"]
        with patch.dict(os.environ, {"SUBSWITCH_TEST_SUITE": ""}), patch.object(
            d, "run_command", side_effect=[(1, "", "failed"), (0, "", "")]) as command:
            d._notify_owner_fleet_exhausted("claude", tracked, 1000, self.log, True)
            self.assertNotIn("ownerNotifiedAt", tracked)
            d._notify_owner_fleet_exhausted("claude", tracked, 1899, self.log, True)
            self.assertEqual(1, command.call_count)
            d._notify_owner_fleet_exhausted("claude", tracked, 1900, self.log, True)
            self.assertEqual(2, command.call_count)
            self.assertEqual(1900, tracked["ownerNotifiedAt"])

    def test_owner_alert_timeout_is_at_most_once(self):
        d = self.d
        tracked = d.default_state()["claudeFleetUnusable"]
        with patch.dict(os.environ, {"SUBSWITCH_TEST_SUITE": ""}), patch.object(
            d, "run_command", side_effect=subprocess.TimeoutExpired("owner-notify", 30)) as command:
            d._notify_owner_fleet_exhausted("claude", tracked, 1000, self.log, True)
            persisted = d.load_json(d.STATE_PATH, {})["claudeFleetUnusable"]
            self.assertEqual("unknown", persisted["ownerAttemptOutcome"])
            d._notify_owner_fleet_exhausted("claude", persisted, 2000, self.log, True)
            self.assertEqual(1, command.call_count)

    def test_claude_fleet_alert_requires_positive_unusable_evidence(self):
        d = self.d
        config = {"homes": [str(Path(self.tempdir.name) / "claude-1")]}
        state = d.default_state()
        now = 100000.0
        empty = d.ProviderSnapshot("claude", "1", tuple())
        unknown = d.ProviderSnapshot("claude", "1", (
            d.AccountSnapshot("1", tuple(), now, "no usage reading"),
        ))
        unusable = d.ProviderSnapshot("claude", "1", (
            d.AccountSnapshot("1", (
                d.Window("plan-downgraded", 100.0, d.WindowKind.FIVE_HOUR, None),
            ), now, None),
        ))
        self.assertFalse(d._claude_fleet_confirmed_unusable(config, state, empty, now))
        self.assertFalse(d._claude_fleet_confirmed_unusable(config, state, unknown, now))
        self.assertTrue(d._claude_fleet_confirmed_unusable(config, state, unusable, now))

    def test_status_exposes_unusable_counters(self):
        self.d.atomic_write(self.d.STATE_PATH, json.dumps(self.d.default_state()))
        code, stdout, _stderr = self.run_main("--status")
        self.assertEqual(0, code)
        counters = json.loads(stdout)["operationalCounters"]
        for name in ("claude_account_unusable_detected", "would_move_unusable",
                     "moved_unusable", "codex_plan_downgraded", "codex_rotate_plan"):
            self.assertEqual(0, counters[name])


class SubscriptionResumeAcceptance(Fold56ResumeTestCase):
    def test_shadow_does_not_dispatch_then_exact_resume_after_24_hours(self):
        original_default = self.daemon.default_state

        def run(first_shadow_at):
            initial = original_default()
            initial["claudeSubscriptionUnusable"]["1"] = {
                "home": str(self.old_home), "accountDigest": "a" * 64,
                "firstShadowAt": first_shadow_at,
            }
            first = True

            def seeded_default():
                nonlocal first
                if first:
                    first = False
                    return initial
                return original_default()

            original_hit = self.hit
            with patch.object(self.daemon, "default_state", side_effect=seeded_default), patch.object(
                self.daemon, "_claude_home_access_token_digest", return_value="token"), patch.object(
                self.daemon, "_lifecycle_active_owners", return_value=set()), patch.object(
                self, "hit", side_effect=lambda: {**original_hit(), "subscriptionUnusable": True}):
                initial.setdefault("claudeVerifiedProfiles", {})["1"] = {
                    "digest": "a" * 64, "accessTokenDigest": "token"}
                return self._run(0)

        _clock, shadow_calls, shadow_moved, shadow_state = run(1000.0)
        self.assertEqual([], shadow_moved)
        self.assertFalse(any(call[1] in ("new-window", "new-session")
                             for call in shadow_calls))
        self.assertEqual(1, shadow_state["operationalCounters"]["would_move_unusable"])

        _clock, calls, moved, state = run(1000.0 - 86400)
        self.assertEqual(1, len(moved))
        self.assertTrue(any(call[1] in ("new-window", "new-session") for call in calls))
        self.assertEqual(1, state["operationalCounters"]["moved_unusable"])
