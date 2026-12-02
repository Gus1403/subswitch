"""Focused regression coverage for the retained visibility/grammar repair."""

import copy
import hashlib
from pathlib import Path
from unittest.mock import patch

from tests.test_subswitchd_unit import SubswitchdTestCase


FIXTURE = Path(__file__).with_name("fixtures") / (
    "claude-remote-control-disconnected-wall-0910.txt"
)


class VisibilityCurrentWorkTests(SubswitchdTestCase):
    def _snapshot(self):
        window = self.daemon.Window(
            "fiveHour", 10.0, self.daemon.WindowKind.FIVE_HOUR,
        )
        return self.daemon.ProviderSnapshot("claude", "1", (
            self.daemon.AccountSnapshot("1", (window,), 1000.0, None),
            self.daemon.AccountSnapshot("2", (window,), 1000.0, None),
        ))

    def _all_walled_result(self):
        return self.daemon.PolicyResult((), self.daemon.PolicyState(), (
            self.daemon.AccountEvaluation(
                "1", True, float("inf"), 100.0, True,
                five_hour_percent=100.0, universal_blocked=True,
            ),
            self.daemon.AccountEvaluation(
                "2", True, float("inf"), 100.0, True,
                five_hour_percent=100.0, universal_blocked=True,
            ),
        ))

    def test_failed_capture_retains_warning_until_a_successful_observation(self):
        state = self.daemon.default_state()
        retained = [{"pane": "%live", "home": "/fixture"}]
        state["claudePanes"] = {"%live": {"lastCaptureAt": 900.0}}
        for now in (1000.0, 1180.0):
            state["claudePaneScan"] = {"at": now, "listed": True,
                                      "panes": ["%live"], "capturedPanes": []}
            hits = self.daemon.claude_visibility_wall_hits(state, [], retained, now)
            self.assertEqual(retained, hits)
            self.daemon.evaluate_visibility_guards(
                state, {"homes": []}, self._snapshot(), self._all_walled_result(),
                hits, False, now, self.log, False,
            )
        key = self.daemon.incident_id("claude", "fleet", "walled-no-target")
        self.assertEqual("open", state["incidents"][key]["status"])
        state["claudePanes"]["%live"]["lastCaptureAt"] = 1240.0
        state["claudePaneScan"] = {"at": 1240.0, "listed": True,
                                  "panes": ["%live"], "capturedPanes": ["%live"]}
        hits = self.daemon.claude_visibility_wall_hits(state, [], retained, 1240.0)
        self.assertEqual([], hits)
        self.daemon.evaluate_visibility_guards(
            state, {"homes": []}, self._snapshot(), self._all_walled_result(),
            hits, False, 1240.0, self.log, False,
        )
        self.assertEqual("resolved", state["incidents"][key]["status"])

    def test_removed_pane_latch_does_not_reappear_and_fresh_hits_are_not_duplicated(self):
        state = self.daemon.default_state()
        old = {"pane": "%removed", "home": "/fixture"}
        fresh = {"pane": "%live", "home": "/live"}
        state["claudePanes"] = {"%live": {"lastCaptureAt": 1000.0}}
        state["claudePaneScan"] = {"at": 1000.0, "listed": True,
                                  "panes": ["%live"], "capturedPanes": ["%live"]}
        self.assertEqual([fresh], self.daemon.claude_visibility_wall_hits(
            state, [fresh], [old, fresh], 1000.0,
        ))

    def test_completed_empty_scan_survives_incident_reporting_recreating_removed_pane(self):
        state = self.daemon.default_state()
        retained = [{"pane": "%removed", "home": "/fixture"}]
        with patch.object(self.daemon, "run_command", return_value=(0, "", "")):
            self.daemon.scan_claude_panes(state, 1000.0, self.log,
                                         inventory_source=lambda: {})
        self.daemon.evaluate_wall_incidents(state, retained, [], 1000.0,
                                            self.log, False)
        self.assertEqual({"wallIncidentSubject": "/fixture"},
                         state["claudePanes"]["%removed"])
        self.assertEqual([], self.daemon.claude_visibility_wall_hits(
            state, [], retained, 1000.0,
        ))

    def test_failed_listing_retains_uncertainty_even_when_pane_cache_is_empty(self):
        state = self.daemon.default_state()
        retained = [{"pane": "%uncertain", "home": "/fixture"}]
        with patch.object(self.daemon, "run_command", return_value=(1, "", "failed to connect")):
            self.daemon.scan_claude_panes(state, 1000.0, self.log,
                                         inventory_source=lambda: {})
        self.assertEqual({}, state["claudePanes"])
        self.assertEqual(retained, self.daemon.claude_visibility_wall_hits(
            state, [], retained, 1000.0,
        ))

    def test_scoped_scan_cannot_prove_other_panes_absent(self):
        state = self.daemon.default_state()
        retained = [{"pane": "%other", "home": "/fixture"}]
        with patch.object(self.daemon, "run_command", return_value=(0, "", "")):
            self.daemon.scan_claude_panes(
                state, 1000.0, self.log, inventory_source=lambda: {},
                config={"_resumeSubject": "%selected"},
            )
        self.assertEqual(retained, self.daemon.claude_visibility_wall_hits(
            state, [], retained, 1000.0,
        ))

    def test_persisted_quota_latch_stays_reported_but_cannot_be_current_work(self):
        state = self.daemon.default_state()
        home = str(Path(self.tempdir.name) / "quota-home")
        latch = {
            "accountId": "2", "accountDigest": "old-digest",
            "fingerprint": "old-wall", "observedAt": 900.0,
            "resetAt": 20_000.0, "pane": "%removed",
            "wallKind": "usage", "wallStatus": "weekly wall",
        }
        state["providers"]["claude"]["walled"] = {home: copy.deepcopy(latch)}
        incident_hits = self.daemon.claude_wall_incident_hits(state, [], 1000.0)
        self.assertEqual(["%removed"], [hit["pane"] for hit in incident_hits])

        for now in (1000.0, 1180.0):
            self.daemon.evaluate_visibility_guards(
                state, {"homes": []}, self._snapshot(), self._all_walled_result(),
                [], False, now, self.log, False,
            )
        visibility_id = self.daemon.incident_id(
            "claude", "fleet", "walled-no-target",
        )
        self.assertNotIn(visibility_id, state["incidents"])
        self.assertEqual(latch, state["providers"]["claude"]["walled"][home])

        fresh = [{"pane": "%live", "home": home, "scannedAt": 1180.0}]
        for now in (2000.0, 2180.0):
            self.daemon.evaluate_visibility_guards(
                state, {"homes": []}, self._snapshot(), self._all_walled_result(),
                fresh, False, now, self.log, False,
            )
        incident = state["incidents"][visibility_id]
        self.assertEqual("open", incident["status"])
        self.assertIn("%live", incident["detail"])

    def test_lane_shadow_with_healthy_candidate_keeps_visibility_and_session_debt_open(self):
        """Shadow is a visible non-landing, not evidence every target is spent."""
        source = Path(self.tempdir.name) / ".claude-6"
        healthy_target = Path(self.tempdir.name) / ".claude-4"
        source.mkdir()
        healthy_target.mkdir()
        state = self.daemon.default_state()
        session_id = "123e4567-4a8e-4373-8aa6-b7d85d6abf98"
        state["claudePanes"]["%719"] = {
            "wallRecoveryObligation": {
                "sessionId": session_id,
                "agentPid": "77",
                "agentStartedAt": 900.0,
                "hitAt": 1000.0,
                "observedAt": 1000.0,
                "reason": "confirmed-current-wall",
                "status": "open",
            },
        }
        window = self.daemon.Window(
            "fiveHour", 10.0, self.daemon.WindowKind.FIVE_HOUR,
        )
        snapshot = self.daemon.ProviderSnapshot("claude", "1", (
            self.daemon.AccountSnapshot("1", (window,), 1000.0),
            self.daemon.AccountSnapshot("2", (window,), 1000.0),
        ))
        result = self.daemon.PolicyResult((), self.daemon.PolicyState(), (
            self.daemon.AccountEvaluation(
                "1", True, float("inf"), 100.0, True,
                five_hour_percent=100.0, universal_blocked=True,
            ),
            self.daemon.AccountEvaluation(
                "2", True, 0.1, 10.0, False, five_hour_percent=10.0,
            ),
        ))
        self.assertTrue(result.accounts[1].healthy)
        self.assertFalse(result.accounts[1].fully_blocked)
        config = {
            "homes": [str(source), str(healthy_target)],
            "lanes": [str(source), str(healthy_target)],
            "laneMode": "shadow",
        }
        hits = [{"pane": "%719", "home": str(source), "sessionId": session_id}]

        for now in (1000.0, 1180.0):
            self.daemon.evaluate_visibility_guards(
                state, config, snapshot, result, hits, False, now, self.log, False,
            )

        incident_id = self.daemon.incident_id(
            "claude", "fleet", "walled-no-target",
        )
        self.assertEqual({
            "id": incident_id,
            "provider": "claude",
            "subject": "fleet",
            "kind": "walled-no-target",
            "class": "visibility",
            "status": "open",
            "generation": 1,
            "openedAt": 1180.0,
            "updatedAt": 1180.0,
            "resetAt": None,
            "operatorCommand": "cswap list --json",
            "detail": "walled panes: %719; target did not land: lane shadow",
            "attemptedAt": 1180.0,
            "openSent": False,
            "deliverySuppressed": True,
        }, state["incidents"][incident_id])
        obligation = state["claudePanes"]["%719"]["wallRecoveryObligation"]
        self.assertEqual(
            ("open", session_id, "77", 900.0),
            (obligation["status"], obligation["sessionId"], obligation["agentPid"],
             obligation["agentStartedAt"]),
        )


class RemoteControlWallGrammarTests(SubswitchdTestCase):
    def _scan(self, capture):
        state = self.daemon.default_state()
        listing = "%568\t77\tclaude\t400\twork\tlive\t/work\t@1\tforge\n"

        def command(arguments, **_kwargs):
            if arguments[0:2] == ["tmux", "list-panes"]:
                return 0, listing, ""
            if arguments[0:2] == ["tmux", "capture-pane"]:
                return 0, capture, ""
            return 0, "", ""

        info = {"home": str(Path(self.tempdir.name) / "home"), "pids": ["77"],
                "claudePid": "77", "directChildPids": []}
        inventory = []
        with patch.object(self.daemon, "run_command", side_effect=command), \
                patch.object(self.daemon, "_pane_claude_info", return_value=info), \
                patch.object(self.daemon, "claude_live_uuid", return_value=("", None)):
            hits = self.daemon.scan_claude_panes(
                state, 1000.0, self.log, inventory_source=lambda: {},
                config={"homes": [info["home"]]}, pane_inventory=inventory,
            )
        return state, hits, inventory

    def test_exact_remote_control_notice_is_recognized_but_refuses_old_wall_action(self):
        capture = FIXTURE.read_text(encoding="utf-8")
        self.assertEqual(
            "3b46c313baf89198b07e16e2cfee25634736272bfccb782a611bddb8f0fe51cb",
            hashlib.sha256(FIXTURE.read_bytes()).hexdigest(),
        )
        frame = self.daemon._claude_tui_status_walk(capture.splitlines())
        self.assertIsNotNone(frame.wall_match)
        self.assertFalse(frame.wall_is_current)
        self.assertEqual(
            "blocked:remote-control-disconnected", frame.wall_recognition_reason,
        )
        self.assertIsNone(self.daemon._claude_wall_match(capture))

        state, hits, inventory = self._scan(capture)
        self.assertEqual([], hits)
        self.assertEqual(1, len(inventory))
        self.assertFalse(inventory[0].get("postResetNudge", False))
        self.assertEqual(1, state["operationalCounters"]["wall_panes_recognized"])
        self.assertEqual(0, state["operationalCounters"]["wall_panes_unrecognized"])
        self.assertFalse(state.get("wallMissCaptures"))

    def test_completed_background_wall_disconnect_is_not_nudge_progress(self):
        capture = (
            '● Background command "gate" completed (exit code 0)\n'
            "  ⎿  You've hit your session limit · resets 12:20pm (Europe/Berlin)\n"
            "● Remote Control disconnected — signed-in claude.ai account or organization changed on this\n"
            "  machine — run /remote-control to start a session for the current account, or /login to\n"
            "  switch back, then /remote-control\n"
            "             new task? /clear to save 239.6k tokens\n❯\n"
        )
        frame = self.daemon._claude_tui_status_walk(capture.splitlines())
        self.assertFalse(frame.wall_is_current)
        self.assertEqual("blocked:remote-control-disconnected", frame.wall_recognition_reason)
        self.assertIsNone(self.daemon._claude_nudge_progress_reason(frame))

    def test_remote_control_notice_requires_the_complete_observed_grammar(self):
        capture = FIXTURE.read_text(encoding="utf-8").replace(
            "switch back, then /remote-control", "switch back later",
        )
        frame = self.daemon._claude_tui_status_walk(capture.splitlines())
        self.assertFalse(frame.wall_is_current)
        self.assertIsNone(frame.wall_recognition_reason)

    def test_remote_control_notice_never_overrides_an_unsent_draft(self):
        capture = FIXTURE.read_text(encoding="utf-8").replace(
            "❯\u00a0", "❯ preserve this unsent continue draft",
        )
        frame = self.daemon._claude_tui_status_walk(capture.splitlines())
        self.assertIn("preserve this unsent continue draft", frame.prompt)
        self.assertFalse(frame.wall_is_current)
        # Both independently refuse action: the exact account-boundary notice
        # remains non-authorizing, and the prompt still preserves the draft.
        self.assertEqual(
            "blocked:remote-control-disconnected", frame.wall_recognition_reason,
        )
        self.assertIsNone(self.daemon._claude_wall_match(capture))
