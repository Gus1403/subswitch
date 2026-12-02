"""September 29 wall captures: a source with live work still has a move route."""
from pathlib import Path
import os
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "daemon"))
import subswitchd as d
from tests.fixture_claude_launcher import assume_claude_launcher

UUID = "123e4567-e89b-12d3-a456-426614174000"
FIXTURES = Path(__file__).parent / "fixtures" / "v2-wall-0929"


class V2WallFallback(unittest.TestCase):
    def setUp(self):
        assume_claude_launcher(self, d)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / "source"
        self.target = self.root / "target"
        self.source.mkdir()
        self.target.mkdir()
        self.transcript = self.source / "projects" / "-work" / (UUID + ".jsonl")
        self.transcript.parent.mkdir(parents=True)
        self.transcript.write_text('{"sessionId":"' + UUID + '","type":"user"}\n')
        self.info = (["/usr/bin/claude", "--resume", UUID, "--model", "claude-opus-5-5",
                      "--permission-mode", "bypassPermissions"], str(self.source))

    def hit(self, capture, pane="%4313", session="program"):
        wall = d._claude_wall_match(capture)
        return {"pane": pane, "pid": "77", "agentPid": "77", "claudePid": "77",
                "agentStartedAt": 900.0, "sessionId": UUID, "home": str(self.source),
                "cwd": str(self.root), "jsonlPath": str(self.transcript),
                "session": session, "window": "work", "windowId": "@1",
                "screenCapture": capture, "wallStatus": wall.banner if wall else "",
                "fingerprint": "wall-1"}

    def start(self, hit, state=None, final_capture=None, fallback=True):
        state = state if state is not None else {}
        reservation = {"attemptId": "a" * 32, "sessionId": UUID,
                       "originalPaneId": hit["pane"], "fingerprint": "wall-1"}
        def action(*_args, **kwargs):
            final = final_capture if final_capture is not None else hit["screenCapture"]
            before = kwargs.get("before_dispatch")
            if before:
                refusal = before(Mock(capture=final))
                if refusal:
                    return None, Mock(reason=refusal, capture=final)
            return (0, "", ""), Mock(reason="", capture=final)

        with patch.object(d, "_claim_claude_resume", return_value=(reservation, "")), \
             patch.object(d, "_persist_claude_replacement_reservations"), \
             patch.object(d, "_run_authorized_claude_action",
                          side_effect=action) as action_mock, \
             patch.object(d, "_finish_claude_inplace_move", return_value=True), \
             patch.object(d, "_claude_source_process_exited", return_value=True), \
             patch.object(d, "_inventory_claude_process_argv", return_value=self.info), \
             patch.object(d, "run_command", return_value=(0, hit["screenCapture"], "")), \
             patch.object(d.time, "sleep"):
            # 2026-11-10: an Esc on the usage dialog re-reads the pane in the
            # same tick; the fixture screen is unchanged, so it waits.
            moved = d._start_claude_inplace_move(
                hit, UUID, str(self.target), {"watcher": {"resumeMode": "enforce"}},
                state, 1000.0, Mock(), lambda: {}, fallback=fallback)
        return moved, reservation, action_mock

    def test_incident_capture_cutovers(self):
        for pane in (4313, 4558, 3963, 4335):
            with self.subTest(pane=pane):
                capture = (FIXTURES / f"pane-{pane}.txt").read_text()
                hit = self.hit(capture, f"%{pane}")
                if pane == 4335:
                    hit.update(proactiveWalled=True)
                    state = {"claudeLaneBindings": {str(self.source): {"digest": "source-digest"}}}
                    with patch.object(d, "_claude_home_wall_latch", return_value={
                            "accountDigest": "source-digest", "resetAt": 4000.0}):
                        moved, reservation, action = self.start(hit, state)
                else:
                    moved, reservation, action = self.start(hit)
                self.assertTrue(moved)
                self.assertEqual("wall-fallback-cutover", action.call_args.args[3])
                self.assertIn("--resume " + UUID, reservation["inplaceCommand"])
                self.assertIn("Continue the pending", reservation["handoffMessage"])
                self.assertTrue(reservation["handoffMessage"].startswith("[subswitch] "))
                self.assertIn("Background", reservation["handoffMessage"])

    def test_idle_with_shells_on_walled_home_cutovers(self):
        capture = (FIXTURES / "pane-4323.txt").read_text().replace(
            "1 shell · ← for agents", "5 shells · ← for agents")
        hit = self.hit(capture, "%3494")
        hit.update(wallStatus="", proactiveWalled=True)
        state = {"claudeLaneBindings": {str(self.source): {"digest": "source-digest"}}}
        with patch.object(d, "_claude_home_wall_latch", return_value={
                "accountDigest": "source-digest", "resetAt": 4000.0}):
            moved, _, action = self.start(hit, state)
        self.assertTrue(moved)
        self.assertEqual("wall-fallback-cutover", action.call_args.args[3])

    def test_ambiguous_draft_is_saved_0600_and_named_in_handoff(self):
        capture = "\n".join(("─" * 40, "❯ first line", "  second line",
                             "─" * 40, "⚠ Usage limit reached · continuing automatically at Oct 2",
                             "  Opus 5.5 | ctx: 1k/1000k (1%) | main",
                             "  ⏵⏵ bypass permissions on"))
        hit = self.hit(capture, session="customer-a")
        with patch.object(d, "CONFIG_ROOT", self.root / "config"):
            moved, reservation, _ = self.start(hit)
        self.assertTrue(moved)
        path = Path(reservation["inplaceDraftPath"])
        self.assertEqual(capture, path.read_text())
        self.assertEqual(0o600, path.stat().st_mode & 0o777)
        self.assertEqual("", reservation["inplaceDraft"])
        self.assertIn(str(path), reservation["handoffMessage"])
        self.assertIn("Verify the recipient before any send", reservation["handoffMessage"])

    def test_fresh_authorized_capture_wins_if_editor_changed(self):
        capture = (FIXTURES / "pane-4313.txt").read_text()
        final_capture = capture.replace("❯\u00a0", "❯ latest unsent text")
        hit = self.hit(capture)
        moved, reservation, _ = self.start(hit, final_capture=final_capture)
        self.assertTrue(moved)
        self.assertEqual("latest unsent text", reservation["inplaceDraft"])

    def test_owner_authorizes_walled_busy_source_with_children(self):
        capture = (FIXTURES / "pane-4313.txt").read_text()
        readiness = d.ClaudeResumeReadiness(
            prompt_present=False, bare_prompt=False, spinner_absent=False,
            background_pending=True, expected_wall_current=False,
            pane_pid_pinned=True, agent_pid_pinned=True, agent_start_pinned=True,
            no_direct_children=False, target_home_exact=True,
            uuid_holder_in_pane_tree=True, pane_alive=True)
        expected = {"paneId": "%4313", "panePid": "77", "agentPid": "77",
                    "agentStartedAt": 900.0, "home": str(self.source),
                    "sessionId": UUID, "cutoverDraft": ""}
        inventory = {"77": {"start_time": 900.0, "argv": self.info[0],
                            "environment": ["CLAUDE_CONFIG_DIR=" + str(self.source)]}}
        with patch.object(d, "run_command", side_effect=[
                (0, "%4313\t77\tclaude\t100\t0\n", ""), (0, capture, "")]), \
             patch.object(d, "_claude_resume_readiness", return_value=readiness):
            authority = d._authorize_claude_action(
                "%4313", None, "wall-fallback-cutover", expected=expected,
                inventory_source=lambda: inventory)
        self.assertTrue(authority.authorized, authority.reason)

    def resume(self, hits, state=None, *, peers=None, snapshots=False, move=None,
               permission_match=True, now=1000.0):
        state = state if state is not None else d.default_state()
        peers = peers or [self.target]
        for peer in peers:
            peer.mkdir(exist_ok=True)
        homes = [str(self.source)] + [str(peer) for peer in peers]
        if snapshots:
            state["claudeLaneBindings"] = {
                str(self.source): {"digest": "a" * 64}}
            for hit in hits:
                hit.setdefault("accountDigest", "a" * 64)
                hit.setdefault("accountId", "1")
        evaluations = [d.AccountEvaluation(
            str(i), True, 0.1, 100.0 if i == 1 else 20.0 + 5 * (i - 2),
            i == 1, five_hour_percent=100.0 if i == 1 else 20.0 + 5 * (i - 2))
            for i in range(1, len(homes) + 1)]
        result = d.PolicyResult((), d.PolicyState(), tuple(evaluations))
        snapshot = None
        if snapshots:
            snapshot = d.ProviderSnapshot("claude", "1", tuple(
                d.AccountSnapshot(str(i), (d.Window("5h", 20.0, d.WindowKind.FIVE_HOUR,
                                                   9000.0),), observed_at=990.0,
                                  probe_succeeded_at=990.0, credential_usable=True)
                for i in range(1, len(homes) + 1)))
        calls = []
        def action(hit, uuid, target, *_args, **kwargs):
            calls.append((hit["pane"], target, kwargs.get("fallback", False)))
            return move(hit, target, kwargs.get("fallback", False)) if move else True
        with patch.object(d, "reconcile_claude_replacement_reservations"), \
             patch.object(d, "claude_resume_uuid", side_effect=lambda hit, *_: ("argv", hit["sessionId"])), \
             patch.object(d, "_claude_permission_settings_match", return_value=permission_match), \
             patch.object(d, "_claude_automatic_replacement_home_ready", return_value=(True, "ok")), \
             patch.object(d, "_claude_resume_history_ready", return_value=True), \
             patch.object(d, "_claude_history_transfer_preflight", return_value=True), \
             patch.object(d, "_claude_resume_peer_identity", return_value=True), \
             patch.object(d, "_claude_landing_fable_headroom", return_value=(True, "ok", 80.0)), \
             patch.object(d, "_claude_handoff_capacity_refusal", return_value=None), \
             patch.object(d, "_start_claude_inplace_move", side_effect=action), \
             patch.object(d, "_authorize_claude_resume_observation", return_value=False):
            moved = d.resume_claude_panes(
                hits, result, {"homes": homes,
                               "watcher": {"autoResume": True, "resumeMode": "enforce"}},
                state, now, True, Mock(), landed_account=None if snapshots else "2",
                inventory_source=lambda: {}, selection_snapshot=snapshot)
        return moved, calls, state


    def test_permission_mismatch_is_named_as_target_deferral(self):
        hit = self.hit((FIXTURES / "pane-4313.txt").read_text())
        _, calls, state = self.resume([hit], snapshots=True, permission_match=False)
        self.assertEqual([], calls)
        self.assertEqual("target-permission-settings-differ",
                         state["claudePanes"][hit["pane"]]["resumeDeferredReason"])

    def test_resume_retries_a_refused_wall_immediately_with_fallback(self):
        hit = self.hit((FIXTURES / "pane-4313.txt").read_text())
        moved, calls, state = self.resume(
            [hit], move=lambda _hit, _target, fallback: fallback)
        self.assertEqual(1, len(moved))
        self.assertEqual([False, True], [fallback for _, _, fallback in calls])
        self.assertNotIn("resumeDeferredReason", state["claudePanes"]["%4313"])

    def test_walled_home_latch_routes_busy_goal_pane(self):
        hit = self.hit((FIXTURES / "pane-4335.txt").read_text(), "%4335")
        hit.update(wallStatus="", accountId="1", proactiveWalled=True)
        state = d.default_state()
        state["claudeLaneBindings"] = {str(self.source): {"digest": "source-digest"}}
        state["providers"]["claude"]["walled"][str(self.source)] = {
            "accountDigest": "source-digest", "resetAt": 4000.0,
            "wallKind": "usage"}
        moved, calls, _ = self.resume([hit], state)
        self.assertEqual(1, len(moved))
        self.assertEqual("%4335", calls[0][0])

    def test_180_second_budget_starts_with_fallback(self):
        hit = self.hit((FIXTURES / "pane-4313.txt").read_text())
        state = d.default_state()
        state["claudePanes"]["%4313"] = {
            "wallFallbackFirstObserved": {"sessionId": UUID, "at": 819.0}}
        moved, calls, _ = self.resume([hit], state)
        self.assertEqual(1, len(moved))
        self.assertEqual([True], [fallback for _, _, fallback in calls])

    def test_source_predicates_are_named_and_logged_only_on_change(self):
        hit = self.hit((FIXTURES / "pane-4313.txt").read_text())
        state = {}
        log = Mock()
        def refused(*_args, **_kwargs):
            return None, Mock(reason="owner refused state=busy predicates=bare-prompt,ready")
        for _ in range(2):
            reservation = {"attemptId": "a" * 32, "sessionId": UUID,
                           "originalPaneId": hit["pane"], "fingerprint": "wall-1"}
            with patch.object(d, "_claim_claude_resume", return_value=(reservation, "")), \
                 patch.object(d, "_persist_claude_replacement_reservations"), \
                 patch.object(d, "_run_authorized_claude_action", side_effect=refused), \
                 patch.object(d, "_claude_source_process_still_alive", return_value=True), \
                 patch.object(d, "_claude_inplace_placeholder", return_value=False), \
                 patch.object(d, "_release_claude_resume_attempt"), \
                 patch.object(d, "_inventory_claude_process_argv", return_value=self.info):
                self.assertFalse(d._start_claude_inplace_move(
                    hit, UUID, str(self.target), {}, state, 1000.0, log, lambda: {}))
        pane = state["claudePanes"]["%4313"]
        self.assertEqual("owner-refused-bare-prompt+ready", pane["resumeDeferredReason"])
        self.assertEqual(1, log.write.call_count)
        self.assertIn("pane=%4313 uuid=" + UUID, log.write.call_args.args[0])
        self.assertIn("predicates=bare-prompt,ready", log.write.call_args.args[0])

    def test_source_refusal_does_not_ban_target_for_24_hours(self):
        hit = self.hit((FIXTURES / "pane-4313.txt").read_text())
        state = d.default_state()
        state["claudeReplacementReservations"]["old"] = {
            "kind": "pane", "originalPaneId": "%4313", "sessionId": UUID,
            "targetHome": str(self.target), "reservedAt": 990.0,
            "status": "inplace-refused", "sourceExitError":
            "owner refused state=busy predicates=bare-prompt,ready",
            "sourceUntouched": True}
        moved, calls, state = self.resume([hit], state)
        self.assertEqual(1, len(moved))
        self.assertEqual(str(self.target), calls[0][1])

    def test_real_target_failure_keeps_24_hour_penalty(self):
        hit = self.hit((FIXTURES / "pane-4313.txt").read_text())
        state = d.default_state()
        state["claudeReplacementReservations"]["old"] = {
            "kind": "pane", "originalPaneId": "%4313", "sessionId": UUID,
            "targetHome": str(self.target), "reservedAt": 990.0,
            "status": "inplace-launch-dispatched", "readinessReason": "target not ready"}
        moved, calls, state = self.resume([hit], state)
        self.assertEqual([], moved)
        self.assertEqual([], calls)
        self.assertEqual("target-recently-tried-for-this-session",
                         state["claudePanes"]["%4313"]["resumeDeferredReason"])

    def test_same_tick_spreads_close_headroom_targets(self):
        second = self.root / "target-2"
        first_hit = self.hit((FIXTURES / "pane-4313.txt").read_text())
        second_hit = dict(first_hit, pane="%4558",
                          sessionId="223e4567-e89b-12d3-a456-426614174000")
        moved, calls, _ = self.resume([first_hit, second_hit],
                                      peers=[self.target, second], snapshots=True)
        self.assertEqual(2, len(moved))
        self.assertEqual({str(self.target), str(second)},
                         {target for _, target, _ in calls})

    def test_healthy_busy_pane_is_never_cut_over(self):
        hit = self.hit((FIXTURES / "pane-4313.txt").read_text())
        hit.update(screenCapture="busy work without usage wall", wallStatus="")
        moved, calls, _ = self.resume([hit])
        self.assertEqual([], moved)
        self.assertEqual([], calls)


if __name__ == "__main__":
    unittest.main()
