#!/usr/bin/env python3
"""Warn 24 h and 6 h before a home's refresh token family expires.

Live on internal-workflow, 2026-10-07: ~/.claude-3's refresh token family expired at
03:21Z with no warning; keepalive refreshes failed from 04:35Z and the claude
CLI blanked the credentials at 10:29Z, leaving two live sessions on a dead home.
"""

import json
from pathlib import Path

from tests.test_subswitchd_unit import SubswitchdTestCase


class RefreshFamilyExpiryWarnTests(SubswitchdTestCase):
    NOW = 1_791_350_000.0

    def setUp(self):
        super().setUp()
        self.home = str((Path(self.tempdir.name) / ".claude-3").resolve())
        Path(self.home).mkdir()
        self.state = self.daemon.default_state()

    def _family_expires_in(self, seconds):
        path = Path(self.home) / ".credentials.json"
        path.write_text(json.dumps({"claudeAiOauth": {
            "accessToken": "a", "refreshToken": "r", "expiresAt": int((self.NOW + 3600) * 1000),
            "refreshTokenExpiresAt": int((self.NOW + seconds) * 1000),
        }}) + "\n", encoding="utf-8")
        path.chmod(0o600)

    def _warn(self, sessions=None, now=None):
        self.daemon.warn_refresh_family_expiry(
            self.state, [self.home], {self.home: sessions or []},
            self.NOW if now is None else now, self.log, False,
        )

    def _incident(self, hours):
        return (self.state.get("incidents") or {}).get(
            self.daemon.incident_id("claude", self.home, "refresh-expiring-%dh" % hours)
        ) or {}

    def test_24h_line_opens_once_and_names_the_sessions(self):
        self._family_expires_in(20 * 3600)
        self._warn(["general-issues", "login-logout"])
        self._warn(["general-issues", "login-logout"], now=self.NOW + 60)

        opened = self._incident(24)
        self.assertEqual("open", opened.get("status"))
        self.assertEqual(1, opened.get("generation"))
        self.assertIn("general-issues,login-logout", opened.get("detail"))
        self.assertIn("CLAUDE_CONFIG_DIR=%s claude auth login" % self.home, opened.get("operatorCommand"))
        self.assertEqual({}, self._incident(6))

    def test_under_6h_both_lines_are_open(self):
        self._family_expires_in(5 * 3600)
        self._warn()
        self.assertEqual("open", self._incident(24).get("status"))
        self.assertEqual("open", self._incident(6).get("status"))
        self.assertIn("sessions on this home: none", self._incident(6).get("detail"))

    def test_relogin_resolves_both_lines(self):
        self._family_expires_in(5 * 3600)
        self._warn()
        self._family_expires_in(30 * 24 * 3600)
        self._warn(now=self.NOW + 120)
        self.assertEqual("resolved", self._incident(24).get("status"))
        self.assertEqual("resolved", self._incident(6).get("status"))

    def test_an_expired_family_opens_nothing(self):
        self._family_expires_in(-3600)
        self._warn(["general-issues"])
        self.assertEqual({}, self._incident(24))
        self.assertEqual({}, self._incident(6))

    def test_sessions_are_mapped_from_the_pane_inventory_home(self):
        inventory = {"4242": {
            "argv": ["claude", "--resume", "x"], "executable": "/usr/bin/claude",
            "environment": ["CLAUDE_CONFIG_DIR=%s" % self.home],
        }}
        sessions = self.daemon.claude_sessions_by_home([
            {"pane": "%4500", "session": "general-issues", "agentPid": "4242", "resumeInventory": inventory},
            {"pane": "%4500", "session": "general-issues", "agentPid": "4242", "resumeInventory": inventory},
        ])
        self.assertEqual({self.home: ["general-issues"]}, sessions)


def load_tests(loader, tests, pattern):
    return loader.loadTestsFromTestCase(RefreshFamilyExpiryWarnTests)
