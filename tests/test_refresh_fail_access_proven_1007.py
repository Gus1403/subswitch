#!/usr/bin/env python3
"""A dead refresh token is not an auth-dead account while its access token answers.

Live on internal-workflow, 2026-10-07 04:35Z-05:50Z: slot 2's keepalive refresh got
invalid_grant every ~6 min while the daemon's own identity and usage calls with
the current access token (valid until 10:34Z) succeeded. Each refresh failure
was stamped `auth-401` on the slot, so inc-e1257ab11d410e2f opened as auth-dead
and resolved on the next successful call, four times. The needs-login incident
already owned the dead refresh token.
"""

import json
from unittest.mock import patch

from tests.test_inc45_fold51 import ClaudeExpiryRefreshTests


class RefreshFailureAccessProvenTests(ClaudeExpiryRefreshTests):
    def _fail_refresh(self, state):
        self._persist(state)
        with patch.object(
            self.daemon, "run_command",
            return_value=(43, json.dumps({"status": "needs-login", "httpStatus": 400}), ""),
        ):
            self.daemon.execute_pending_claude_keepalive_refreshes(state, self.log, self.NOW)
        self.assertEqual("needs-login", self._record(state)["status"])

    def _calls(self, state, **reasons):
        ledger = state.setdefault("probeLedger", {}).setdefault("claude", {})
        ledger["1"] = {"call_outcomes": {
            kind: {"clock": {"wall": self.NOW + offset}, "reason": reason}
            for kind, (reason, offset) in reasons.items()
        }}

    def _apply(self, state, at):
        with patch.object(self.daemon.time, "time", return_value=at):
            return self.daemon.apply_claude_keepalive_refresh_failures(
                self.daemon.ProviderSnapshot("claude", "1", (self.daemon.AccountSnapshot("1"),)),
                self.claude_config, state,
            )

    def _auth_dead(self, snapshot, at):
        result = self.daemon.evaluate(
            snapshot, self.daemon.PolicyState(), self.daemon.PolicyConfig(), at,
        )
        return "1" in result.next_state.auth_dead_accounts.get("claude", {})

    def test_refresh_failures_with_a_proven_access_token_never_latch_auth_dead(self):
        self._credentials(3600.0)
        state = self.daemon.default_state()
        self._calls(state, identity=("success", -30.0), direct=("success", -29.0))
        for attempt in range(2):
            self._request(state, self.NOW + attempt * 400.0)
            self._fail_refresh(state)
            snapshot = self._apply(state, self.NOW + 60.0 + attempt * 400.0)

            self.assertIsNone(snapshot.accounts[0].probe_error)
            self.assertFalse(self._auth_dead(snapshot, self.NOW + 60.0 + attempt * 400.0))
            self.assertEqual("needs-login", self._record(state)["status"])
        refresh_incidents = [
            entry for entry in state["incidents"].values()
            if entry.get("kind") == "token-refresh-login"
        ]
        self.assertTrue(refresh_incidents)
        self.assertTrue(all(entry.get("status") == "open" for entry in refresh_incidents))
        self.assertNotIn(self._iid(), state["incidents"])

    def test_refresh_failure_latches_once_the_access_token_is_not_proven(self):
        cases = {
            "token expired": (dict(identity=("success", -30.0)), 3600.0 + 1.0),
            "latest call failed": (
                dict(identity=("success", -30.0), direct=("HTTP 401", -10.0)), 60.0,
            ),
            "no authenticated call": ({}, 60.0),
        }
        for name, (calls, after) in cases.items():
            with self.subTest(name):
                self._credentials(3600.0)
                state = self.daemon.default_state()
                self._calls(state, **calls)
                self._request(state)
                self._fail_refresh(state)
                snapshot = self._apply(state, self.NOW + after)

                self.assertEqual("auth-401", snapshot.accounts[0].probe_error)
                self.assertEqual("evaluated", self._record(state)["status"])
                self.assertTrue(self._auth_dead(snapshot, self.NOW + after))


def load_tests(loader, tests, pattern):
    import unittest
    return unittest.TestSuite(RefreshFailureAccessProvenTests(name) for name in (
        "test_refresh_failures_with_a_proven_access_token_never_latch_auth_dead",
        "test_refresh_failure_latches_once_the_access_token_is_not_proven",
    ))
