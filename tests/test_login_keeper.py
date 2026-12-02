#!/usr/bin/env python3
"""Fake all host, browser, mailbox and tmux boundaries for the login keeper."""
import contextlib
import fcntl
import importlib.util
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("login_keeper", Path(__file__).resolve().parents[1] / "bin/login_keeper.py")
keeper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(keeper)

HOME = "/fake/.claude-2"
EMAIL = "private@example.test"
SECRET = "SecretCallback123"


class FakeTransport:
    def __init__(self, *, fail_mac=False, mismatch=False, mail_late=False, provider="claude",
                 lane_failure=None, on_login=None):
        self.fail_mac = fail_mac
        self.mismatch = mismatch
        self.mail_late = mail_late
        self.provider = provider
        self.lane_failure = lane_failure
        self.on_login = on_login
        self.commands = []
        self.profiles = []
        self.pasted = False
        self.completed = False
        self.mail_calls = 0

    def command(self, argv, timeout=30):
        self.commands.append(tuple(argv))
        if argv[:3] == ["ssh", "example-host", "true"] and self.fail_mac:
            raise keeper.Failure("transport")
        if argv[:2] == ["tmux", "capture-pane"]:
            if self.provider == "codex":
                return ("No duplicate across homes. Safe." if self.completed else
                        "https://auth.openai.com/oauth/authorize?redirect_uri=http%3A%2F%2Flocalhost%3A1455%2Fauth%2Fcallback")
            return "Login successful." if self.pasted else "https://claude.com/cai/oauth/authorize?x=private"
        if argv[:2] == ["tmux", "send-keys"]:
            self.pasted = True
        if argv[-2:] == ["list", "--json"]:
            return json.dumps({"accounts": [{"number": 2, "email": EMAIL, "usageStatus": "ok"}]})
        if argv[:2] == ["scp", "-q"] and argv[2].endswith("/code"):
            Path(argv[3]).write_text(SECRET)
        return ""

    def lane(self, macdir, provider, profile):
        self.profiles.append(profile)
        if self.mismatch:
            raise keeper.Failure("mismatch")
        if self.lane_failure:
            raise keeper.Failure(self.lane_failure)
        self.completed = True
        if self.on_login:
            self.on_login()
        return "ok"

    def mail(self, since, deadline, expected, stop=None):
        self.mail_calls += 1
        if self.mail_late:
            raise keeper.Failure("mail-late")
        return "https://claude.ai/magic-link?private"


class LoginKeeperTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.target = {"provider": "claude", "home": HOME, "number": 2,
                       "email": EMAIL, "reason": ["missing-access-token"], "status": "missing-access-token"}
        self.root = Path(self.tmp.name)
        (self.root / "bin").mkdir()
        (self.root / "bin/claude-relogin.sh").write_text("#!/bin/sh\n")

    def attempt(self, fake):
        # Cleanup commands are fake as well; no real Mac or tmux is reached.
        with patch.object(keeper, "run", return_value=None) as cleanup, patch.object(keeper.time, "sleep"):
            keeper.attempt(self.target, fake, self.root)
        self.assertTrue(any(call.args[0][:2] == ["tmux", "delete-buffer"]
                            for call in cleanup.call_args_list))

    def test_success_hands_callback_to_own_tmux_session_and_keeps_logs_private(self):
        fake = FakeTransport()
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            self.attempt(fake)
        self.assertTrue(fake.pasted)
        self.assertTrue(any(c[:2] == ("tmux", "load-buffer") for c in fake.commands))
        self.assertNotIn(SECRET, output.getvalue())
        self.assertNotIn(EMAIL, output.getvalue())
        self.assertNotIn("magic-link", output.getvalue())

    def test_mac_unreachable_retries_and_then_succeeds(self):
        state = {}
        now = 1000
        with self.assertRaises(keeper.Failure):
            self.attempt(FakeTransport(fail_mac=True))
        keeper.update_state(state, self.target, now, "mac-unreachable")
        self.assertFalse(keeper.due(self.target, state, now + 599))
        self.assertTrue(keeper.due(self.target, state, now + 600))
        keeper.update_state(state, self.target, now + 600, "mac-unreachable")
        self.assertEqual(now + 1200, state["homes"][HOME]["nextAt"])
        self.attempt(FakeTransport())
        keeper.update_state(state, self.target, now + 1200, None)
        self.assertEqual(1, state["renewed"])

    def test_mismatch_aborts_without_logout_or_callback_paste(self):
        fake = FakeTransport(mismatch=True)
        with self.assertRaisesRegex(keeper.Failure, "mismatch"):
            self.attempt(fake)
        self.assertFalse(fake.pasted)
        self.assertFalse(any("logout" in " ".join(c).lower() or "sign out" in " ".join(c).lower()
                             for c in fake.commands))

    def test_brief_allows_claude_sign_out_only_in_the_dedicated_profile(self):
        # Live 2026-11-19: the clean profile was still signed in to claude.ai as
        # the previous account (gus@), so admin@ hit MISMATCH and timed out as
        # mail-late. Signing out there is safe; the owner's profile never is.
        brief = keeper._brief("/tmp/fake", "claude", "Project Prod Verify 2026-08-14")
        self.assertIn("never the owner profile", brief)
        self.assertIn("https://claude.ai/logout", brief)
        self.assertIn("Never use the owner profile", brief)

    def test_late_mail_retries_next_attempt(self):
        state = {}
        with self.assertRaisesRegex(keeper.Failure, "mail-late"):
            self.attempt(FakeTransport(mail_late=True))
        keeper.update_state(state, self.target, 1000, "mail-late")
        self.assertEqual(1600, state["homes"][HOME]["nextAt"])
        self.attempt(FakeTransport())
        keeper.update_state(state, self.target, 1600, None)
        self.assertEqual(2, state["attempts"])

    def test_pane_success_without_fresh_usable_roster_is_not_renewal(self):
        fake = FakeTransport()
        original = fake.command
        def command(argv, timeout=30):
            if argv[-2:] == ["list", "--json"]:
                return json.dumps({"accounts": [{"number": 2, "email": EMAIL,
                                                   "usageStatus": "invalid-credential"}]})
            return original(argv, timeout)
        fake.command = command
        with self.assertRaisesRegex(keeper.Failure, "verify-usage"):
            self.attempt(fake)

    def test_flock_refuses_parallel_main_run(self):
        config = {"claude": {"homes": ["/fake/.claude-1", HOME]}}
        (self.root / "config.json").write_text(json.dumps(config))
        roster = {"accounts": [{"number": 2, "email": EMAIL, "usageStatus": "invalid-credential"}]}
        lockpath = self.root / "login-keeper.lock"
        with lockpath.open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch.dict(os.environ, {"SUBSWITCH_CONFIG_HOME": str(self.root), "SUBSWITCH_NETWORK_GUARD": "0"}, clear=False), \
                    patch("sys.argv", ["login-keeper"]), \
                    patch.object(keeper, "run", return_value=type("Result", (), {"returncode": 0, "stdout": json.dumps(roster)})()), \
                    patch.object(keeper, "attempt") as attempt:
                self.assertEqual(0, keeper.main())
                attempt.assert_not_called()

    def test_idle_keeper_uses_cached_roster_without_usage_requests(self):
        (self.root / "config.json").write_text(json.dumps({
            "claude": {"homes": [HOME]}, "loginKeeper": {"enabled": True}}))
        roster = {"accounts": [{"number": 1, "email": EMAIL, "usageStatus": "ok"}]}
        result = type("Result", (), {"returncode": 0, "stdout": json.dumps(roster)})()
        with patch.dict(os.environ, {"SUBSWITCH_CONFIG_HOME": str(self.root),
                                      "SUBSWITCH_NETWORK_GUARD": "0"}, clear=False), \
             patch("sys.argv", ["login-keeper"]), \
             patch.object(keeper, "run", return_value=result) as calls, \
             patch.object(keeper, "attempt") as attempt:
            self.assertEqual(0, keeper.main())
        self.assertEqual("roster", calls.call_args.args[0][1])
        attempt.assert_not_called()

    def test_backoff_caps_and_owner_retry_is_next_day(self):
        state = {}
        for number, seconds in enumerate((600, 1200, 2400, 3600, 3600), 1):
            keeper.update_state(state, self.target, 1000 * number, "lane")
            self.assertEqual(1000 * number + seconds, state["homes"][HOME]["nextAt"])
        keeper.update_state(state, self.target, 6000, "needs-owner")
        self.assertEqual(6000 + 86400, state["homes"][HOME]["nextAt"])

    def test_roster_requires_known_email_and_explicit_codex_home(self):
        config = {"claude": {"homes": ["/fake/.claude-1", HOME]},
                  "codex": {"homes": ["/fake/.codex-3", "/fake/.codex-4"]},
                  "loginKeeper": {"codexHomes": [{"home": "/fake/.codex-3", "email": EMAIL},
                                                 {"home": "/fake/.codex-4", "email": EMAIL}]}}
        roster = {"accounts": [{"number": 1, "usageStatus": "invalid-credential"},
                               {"number": 2, "email": EMAIL, "usageStatus": "invalid-credential"}]}
        daemon = {"incidents": {"a": {"provider": "codex", "subject": "/fake/.codex-3", "kind": "auth-dead", "status": "open"},
                                "b": {"provider": "codex", "subject": "/fake/.codex-4", "kind": "auth-dead", "status": "open"}}}
        homes = keeper.account_homes(config, roster, daemon, {}, 0)
        self.assertEqual([HOME, "/fake/.codex-4"], [x["home"] for x in homes])
        daemon["incidents"]["b"]["status"] = "resolved"
        self.assertEqual([HOME], [x["home"] for x in keeper.account_homes(config, roster, daemon, {}, 0)])

    def test_unknown_roster_only_needs_login_without_a_proved_credential(self):
        config = {"claude": {"homes": ["/fake/.claude-1", HOME]}}
        roster = {"accounts": [{"number": 2, "email": EMAIL, "usageStatus": "unknown"}]}
        no_login = {"claudeLaneBindings": {}}
        target = keeper.account_homes(config, roster, no_login, {}, 0)
        self.assertEqual(["missing-login"], target[0]["reason"])
        transient = {"claudeLaneBindings": {HOME: {"digest": "a" * 64,
                    "accessTokenDigest": "b" * 64}}}
        self.assertEqual([], keeper.account_homes(config, roster, transient, {}, 0))

    def test_account_domain_uses_matching_profile_only(self):
        fake = FakeTransport(provider="codex")
        keeper._try_routes(fake, "/tmp/fake", "codex", "owner@example.com")
        self.assertEqual(["example.com"], fake.profiles)

    def test_explicit_codex_home_uses_callback_tunnel_and_no_code_paste(self):
        target = {"provider": "codex", "home": "/fake/.codex-4", "email": EMAIL,
                  "reason": ["auth-dead"], "status": "auth-dead"}
        (self.root / "bin/codex-relogin.sh").write_text("#!/bin/sh\n")
        (self.root / "config.json").write_text(json.dumps({"loginKeeper": {"codexHomes": [
            {"home": target["home"], "email": EMAIL}]}}))
        dead = {"incidents": {"one": {"provider": "codex", "subject": target["home"],
                                      "kind": "auth-dead", "status": "open"}}}
        state_path = self.root / "state.json"
        state_path.write_text(json.dumps(dead))
        def record_usage():
            state_path.write_text(json.dumps({**dead,
                "codexIdentities": {target["home"]: {"email": EMAIL, "accountId": "one"}},
                "snapshots": {"codex": {"accounts": [{"account_id": target["home"],
                    "credential_usable": True, "valid_observation": True,
                    "probe_succeeded_at": 1001, "windows": [{"name": "weekly"}]}]}}}))
        class Tunnel:
            stopped = False
            def poll(self): return None
            def terminate(self): self.stopped = True
            def wait(self, timeout=None): return 0
        tunnel = Tunnel()
        fake = FakeTransport(provider="codex", on_login=record_usage)
        with patch.object(keeper, "run", return_value=None), \
                patch.object(keeper.subprocess, "Popen", return_value=tunnel) as popen, \
                patch.object(keeper.time, "sleep"), patch.object(keeper.time, "time", return_value=1000):
            keeper.attempt(target, fake, self.root, state_path)
        self.assertIn("127.0.0.1:1455:127.0.0.1:1455", popen.call_args.args[0])
        self.assertIn("-R", popen.call_args.args[0])
        self.assertTrue(tunnel.stopped)
        self.assertEqual(["Project Prod Verify 2026-08-14"], fake.profiles)
        self.assertFalse(any(c[:2] == ("tmux", "paste-buffer") for c in fake.commands))

        # The same observable boundary handles mismatch, owner prompts and
        # a terminal success lacking a fresh daemon usage observation.
        for failure, expected in (("mismatch", "mismatch"), ("needs-owner", "needs-owner"),
                                  (None, "verify-usage")):
            with self.subTest(failure=failure):
                state_path.write_text(json.dumps(dead))
                tunnel = Tunnel()
                fake = FakeTransport(provider="codex", lane_failure=failure)
                with patch.object(keeper, "run", return_value=None), \
                        patch.object(keeper.subprocess, "Popen", return_value=tunnel), \
                        patch.object(keeper.time, "sleep"), patch.object(keeper.time, "time", return_value=1000):
                    with self.assertRaisesRegex(keeper.Failure, expected):
                        keeper.attempt(target, fake, self.root, state_path)
                self.assertTrue(tunnel.stopped)

        target["reason"] = ["refresh-expiring-24h"]
        with patch.object(keeper.subprocess, "Popen") as popen:
            with self.assertRaisesRegex(keeper.Failure, "codex-not-auth-dead"):
                keeper.attempt(target, FakeTransport(provider="codex"), self.root, state_path)
            popen.assert_not_called()


if __name__ == "__main__":
    unittest.main()
