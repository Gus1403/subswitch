"""Source-first Claude wall move contracts from the September 27 incident."""

from pathlib import Path
import hashlib
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "daemon"))
import subswitchd as d


UUID = "123e4567-e89b-12d3-a456-426614174000"
NEW_WAIT = "⚠ Usage limit reached · continuing automatically at Sep 30, 3pm · esc to cancel"
OLD_WALL = "You've hit your weekly limit · resets Sep 30, 3pm (Europe/Berlin)"


def capture(wall=NEW_WAIT):
    return "\n".join(("─" * 40, "❯", "─" * 40,
                      wall, "  Opus 5.5 | ctx: 1k/1000k (1%) | main",
                      "  ⏵⏵ bypass permissions on"))


class WallAutomove0927(unittest.TestCase):
    def setUp(self):
        from tests.fixture_claude_launcher import assume_claude_launcher
        assume_claude_launcher(self, d)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / "source"
        self.target = self.root / "target"
        for home in (self.source, self.target):
            home.mkdir()
        self.transcript = self.source / "projects" / "-work" / (UUID + ".jsonl")
        self.transcript.parent.mkdir(parents=True)
        self.transcript.write_bytes(b'{"sessionId":"' + UUID.encode() + b'","type":"user"}\n')
        self.hit = {
            "pane": "%9", "pid": "77", "agentPid": "77", "claudePid": "77",
            "agentStartedAt": 900.0, "sessionId": UUID,
            "home": str(self.source), "cwd": str(self.root),
            "jsonlPath": str(self.transcript), "session": "customer-a",
            "window": "work", "windowId": "@1", "tmuxSessionId": "$1",
            "screenCapture": capture(), "wallStatus": NEW_WAIT.lstrip("⚠ "),
            "fingerprint": "wall-1",
        }

    def test_new_wait_and_old_weekly_are_current_walls(self):
        self.assertEqual("usage", d._claude_wall_match(capture()).kind)
        old = "\n".join(("─" * 40, "❯", "─" * 40, OLD_WALL,
                         "/usage-credits to finish what you're working on.",
                         "  Opus 5.5 | ctx: 1k/1000k (1%) | main",
                         "  ⏵⏵ bypass permissions on"))
        self.assertEqual("usage", d._claude_wall_match(old).kind)

    def test_session_id_prompt_is_not_replayed_and_default_model_is_pinned(self):
        info = (["/usr/bin/claude", "--session-id", UUID,
                 "--effort", "high", "--permission-mode", "bypassPermissions",
                 "Do the original customer task"], str(self.source))
        args = d._claude_recovery_argv(
            info, UUID, capture(), str(self.source), str(self.target))
        self.assertIsNotNone(args)
        self.assertEqual(1, args.count("--resume"))
        self.assertEqual(UUID, args[args.index("--resume") + 1])
        self.assertNotIn("--session-id", args)
        self.assertNotIn("Do the original customer task", args)
        self.assertEqual("high", args[args.index("--effort") + 1])
        self.assertEqual("claude-opus-5-5", args[args.index("--model") + 1])
        self.assertEqual("bypassPermissions", args[args.index("--permission-mode") + 1])

    def test_missing_target_history_is_admitted_read_only_then_copied_after_exit(self):
        sidecar = self.transcript.with_suffix("")
        sidecar.mkdir()
        (sidecar / "task.txt").write_bytes(b"task")
        before = list(self.target.rglob("*"))
        self.assertTrue(d._claude_history_transfer_preflight(self.hit, str(self.target)))
        self.assertEqual(before, list(self.target.rglob("*")))
        with patch.object(d, "_claude_source_process_exited", return_value=False):
            self.assertFalse(d._transfer_claude_history_post_exit(
                self.hit, str(self.target), {}))
        with patch.object(d, "_claude_source_process_exited", return_value=True):
            self.assertTrue(d._transfer_claude_history_post_exit(
                self.hit, str(self.target), {}))
        copied = self.target / "projects" / "-work" / self.transcript.name
        self.assertEqual(self.transcript.read_bytes(), copied.read_bytes())
        self.assertEqual(b"task", (copied.with_suffix("") / "task.txt").read_bytes())

    def test_hidden_footer_never_restores_stale_bypass_permission(self):
        info = (["/usr/bin/claude", "--resume", UUID,
                 "--permission-mode", "bypassPermissions"], str(self.source))
        self.assertIsNone(d._claude_recovery_argv(
            info, UUID, NEW_WAIT, str(self.source), str(self.target)))

    def test_target_prefix_is_completed_only_after_exit_and_divergence_refused(self):
        target_file = self.target / "projects" / "-work" / self.transcript.name
        target_file.parent.mkdir(parents=True)
        original = self.transcript.read_bytes()
        self.transcript.write_bytes(original + b'{"type":"assistant","sessionId":"' +
                                    UUID.encode() + b'"}\n')
        target_file.write_bytes(original)
        self.assertTrue(d._claude_history_transfer_preflight(self.hit, str(self.target)))
        with patch.object(d, "_claude_source_process_exited", return_value=False):
            self.assertFalse(d._transfer_claude_history_post_exit(
                self.hit, str(self.target), {}))
        self.assertEqual(original, target_file.read_bytes())
        with patch.object(d, "_claude_source_process_exited", return_value=True):
            self.assertTrue(d._transfer_claude_history_post_exit(
                self.hit, str(self.target), {}))
        self.assertEqual(self.transcript.read_bytes(), target_file.read_bytes())
        target_file.write_bytes(b"divergent")
        # 2026-11-10: a diverged copy is admitted read-only; the post-exit
        # transfer sets it aside (test_weekly_wall_moves_1110).
        self.assertTrue(d._claude_history_transfer_preflight(self.hit, str(self.target)))
        self.assertEqual(b"divergent", target_file.read_bytes())

    def test_wall_cutover_does_not_require_child_or_goal_predicates(self):
        predicates = d.CLAUDE_ACTION_REQUIRED_PREDICATES["wall-cutover"]
        self.assertIn("identity", predicates)
        self.assertIn("wall-current", predicates)
        self.assertIn("editor-exact", predicates)
        self.assertNotIn("no-direct-children", predicates)
        self.assertNotIn("no-goal", predicates)

    def test_current_wait_uses_owned_pane_respawn_and_customer_handoff(self):
        reservation = {"attemptId": "a" * 32, "sessionId": UUID,
                       "originalPaneId": "%9", "fingerprint": "wall-1"}
        source_info = (["/usr/bin/claude", "--session-id", UUID,
                        "--model", "claude-opus-5-5", "--effort", "high",
                        "--permission-mode", "bypassPermissions",
                        "initial prompt"], str(self.source))
        dispatched = []
        def action(argv, *_args, **_kwargs):
            dispatched.append(argv)
            return (0, "", ""), Mock(reason="")
        with patch.object(d, "_claim_claude_resume", return_value=(reservation, "")), \
             patch.object(d, "_persist_claude_replacement_reservations"), \
             patch.object(d, "_run_authorized_claude_action", side_effect=action), \
             patch.object(d, "_finish_claude_inplace_move", return_value=True), \
             patch.object(d, "_claude_source_process_exited", return_value=True), \
             patch.object(d, "_inventory_claude_process_argv", return_value=source_info):
            self.assertTrue(d._start_claude_inplace_move(
                self.hit, UUID, str(self.target), {}, {}, 1000.0,
                Mock(), lambda: {}))
        self.assertEqual(["tmux", "respawn-pane", "-k", "-t", "%9"], dispatched[0][:5])
        self.assertIn("--resume", reservation["inplaceCommand"])
        self.assertNotIn("initial prompt", reservation["inplaceCommand"])
        self.assertIn("Verify the recipient before any send", reservation["handoffMessage"])
        self.assertTrue(reservation["handoffMessage"].startswith("[subswitch] "))

    def test_single_line_draft_is_saved_and_respawn_works_with_remain_on_exit(self):
        hit = dict(self.hit, screenCapture=capture().replace("❯\n", "❯ unsent draft\n"))
        reservation = {"attemptId": "d" * 32, "sessionId": UUID,
                       "originalPaneId": "%9", "fingerprint": "wall-1"}
        source_info = (["/usr/bin/claude", "--resume", UUID,
                        "--model", "claude-opus-5-5",
                        "--permission-mode", "bypassPermissions"], str(self.source))
        with patch.object(d, "_claim_claude_resume", return_value=(reservation, "")), \
             patch.object(d, "_persist_claude_replacement_reservations"), \
             patch.object(d, "_run_authorized_claude_action",
                          return_value=((0, "", ""), Mock(reason=""))), \
             patch.object(d, "_finish_claude_inplace_move", return_value=True), \
             patch.object(d, "_claude_source_process_exited", return_value=True), \
             patch.object(d, "_inventory_claude_process_argv", return_value=source_info):
            self.assertTrue(d._start_claude_inplace_move(
                hit, UUID, str(self.target), {}, {}, 1000.0,
                Mock(), lambda: {}))
        self.assertEqual("unsent draft", reservation["inplaceDraft"])
        self.assertEqual(["tmux", "respawn-pane", "-k", "-t", "%9"],
                         d.tmux_argv_inplace_respawn("%9", str(self.root), "echo ready")[:5])

    def test_quiesced_source_transfers_before_target_launch_in_same_pane(self):
        marker = "subswitch-wall-" + "b" * 32
        reservation = {
            "status": "inplace-source-exit-pending", "sessionId": UUID,
            "originalPaneId": "%9", "targetHome": str(self.target),
            "targetDigest": "target-digest", "inplaceMarker": marker,
            "inplaceSourceHit": dict(self.hit), "inplaceCommand":
                "env CLAUDE_CONFIG_DIR=%s /usr/bin/claude --resume %s --model claude-opus-5-5"
                % (self.target, UUID),
            "inplaceCwd": str(self.root), "handoffMessage": "Continue the wall turn.",
        }
        token = "fixture-token"
        credential_path = self.target / ".credentials.json"
        credential_path.write_text(json.dumps({
            "claudeAiOauth": {"accessToken": token}}))
        credential_path.chmod(0o600)
        state = {"claudeLaneBindings": {str(self.target): {
                     "digest": "target-digest",
                     "accessTokenDigest": hashlib.sha256(token.encode()).hexdigest()}},
                 "claudeReplacementReservations": {"b" * 32: reservation}}
        actions = []
        def run(argv, **_kwargs):
            actions.append(argv)
            return 0, "", ""
        with patch.object(d, "_claude_source_process_exited", return_value=True), \
             patch.object(d, "_live_claude_processes_with_uuid", return_value=[]), \
             patch.object(d, "_claude_inplace_placeholder", return_value=True), \
             patch.object(d, "_load_json_object_strict", return_value={
                 "enforce": True, "watcher": {"resumeMode": "enforce"}}), \
             patch.object(d, "_claude_home_wall_latch", return_value=None), \
             patch.object(d, "_persist_claude_replacement_reservations"), \
             patch.object(d, "_verify_claude_replacement", return_value=(True, "ready")), \
             patch.object(d, "_claude_prompt_and_message", return_value=True), \
             patch.object(d, "run_command", side_effect=run):
            self.assertTrue(d._finish_claude_inplace_move(
                reservation, state, Mock(), lambda: {}))
        self.assertEqual(self.transcript.read_bytes(),
                         (self.target / "projects" / "-work" / self.transcript.name).read_bytes())
        self.assertEqual("respawn-pane", actions[0][1])
        self.assertIn("--resume", actions[0][-1])
        self.assertEqual("inplace-completed", reservation["status"])

    def test_idle_pane_on_walled_account_has_no_continuation_message(self):
        idle = dict(self.hit, screenCapture="\n".join(("─" * 40, "❯", "─" * 40,
                    "  Opus 5.5 | ctx: 1k/1000k (1%) | main",
                    "  ⏵⏵ bypass permissions on")), wallStatus="", proactiveWalled=True)
        reservation = {"attemptId": "c" * 32, "sessionId": UUID,
                       "originalPaneId": "%9", "fingerprint": "account-wall"}
        source_info = (["/usr/bin/claude", "--resume", UUID,
                        "--model", "claude-opus-5-5",
                        "--permission-mode", "bypassPermissions"], str(self.source))
        state = {"claudeLaneBindings": {str(self.source): {"digest": "source-digest"}}}
        with patch.object(d, "_claude_home_wall_latch", return_value={"accountDigest": "source-digest"}), \
             patch.object(d, "_claim_claude_resume", return_value=(reservation, "")), \
             patch.object(d, "_persist_claude_replacement_reservations"), \
             patch.object(d, "_run_authorized_claude_action", return_value=((0, "", ""), Mock(reason=""))), \
             patch.object(d, "_finish_claude_inplace_move", return_value=True), \
             patch.object(d, "_claude_source_process_exited", return_value=True), \
             patch.object(d, "_inventory_claude_process_argv", return_value=source_info):
            self.assertTrue(d._start_claude_inplace_move(
                idle, UUID, str(self.target), {}, state, 1000.0,
                Mock(), lambda: {}))
        self.assertEqual("", reservation["handoffMessage"])

    def test_custom_handoff_submits_exact_owned_draft(self):
        message = "The account moved. Continue the pending turn."
        reservation = {"handoffMessage": message, "rearmManifest": []}
        state = {}
        observed = []

        def authorize(_argv, _pane, _wall, _kind, *, expected, **_kwargs):
            observed.append(expected["ownedDraft"])
            return (0, "", ""), Mock(reason="")

        with patch.object(d, "_persist_claude_replacement_reservations"), \
             patch.object(d, "_run_authorized_claude_action", side_effect=authorize):
            self.assertTrue(d._submit_claude_handoff(
                "%9", Mock(), reservation, state, {}, lambda: {}))
        self.assertEqual([message], observed)

    def test_current_wall_claim_ignores_old_attempt_throttle(self):
        state = {"claudePanes": {"%9": {}},
                 "claudeReplacementReservations": {}}
        state_path = self.root / "claim-state.json"
        with patch.object(d, "STATE_PATH", state_path), \
             patch.object(d, "acquire_control_lock", return_value=None), \
             patch.object(d, "release_control_lock"), \
             patch.object(d, "_resume_attempt_allowed",
                          return_value=(False, "attempt-within-5m")):
            reservation, reason = d._claim_claude_resume(
                state, "%9", UUID, "wall-1", "pane", "customer-a", "work",
                1000.0, original=self.hit, urgent_wall=True)
        self.assertEqual("", reason)
        self.assertIsNotNone(reservation)
        self.assertEqual("reserved", reservation["status"])

    def test_failed_inplace_target_is_not_retried_in_same_day(self):
        prior = {"kind": "pane", "status": "inplace-fallback-failed",
                 "originalPaneId": "%9", "sessionId": UUID,
                 "targetHome": str(self.target), "reservedAt": 900.0}
        state = {"claudePanes": {"%9": {}},
                 "claudeReplacementReservations": {"prior": prior}}
        state_path = self.root / "prior-state.json"
        state_path.write_text(json.dumps(state))
        with patch.object(d, "STATE_PATH", state_path), \
             patch.object(d, "acquire_control_lock", return_value=None), \
             patch.object(d, "release_control_lock"), \
             patch.object(d, "_resume_attempt_allowed", return_value=(True, "ok")):
            reservation, reason = d._claim_claude_resume(
                state, "%9", UUID, "wall-1", "pane", "customer-a", "work",
                1000.0, original=self.hit, urgent_wall=True,
                urgent_target=str(self.target))
        self.assertIsNone(reservation)
        self.assertEqual("recent-inplace-target-attempted", reason)

    def test_invalid_peer_restores_owned_source_pane(self):
        reservation = {
            "sessionId": UUID, "originalPaneId": "%9",
            "inplaceSourceHit": dict(self.hit), "inplaceCwd": str(self.root),
            "inplaceFallbackCommand": "env CLAUDE_CONFIG_DIR=%s /usr/bin/claude --resume %s"
                                      % (self.source, UUID),
        }
        dispatched = []
        def run(argv, **_kwargs):
            dispatched.append(argv)
            return 0, "", ""
        with patch.object(d, "_claude_source_process_exited", return_value=True), \
             patch.object(d, "_live_claude_processes_with_uuid", return_value=[]), \
             patch.object(d, "_claude_inplace_placeholder", return_value=True), \
             patch.object(d, "_persist_claude_replacement_reservations"), \
             patch.object(d, "run_command", side_effect=run):
            self.assertTrue(d._claude_inplace_source_fallback(
                reservation, {}, Mock(), lambda: {}))
        self.assertEqual("inplace-fallback-dispatched", reservation["status"])
        self.assertEqual(["tmux", "respawn-pane", "-k", "-t", "%9"],
                         dispatched[0][:5])

    def test_idle_proactive_reconcile_does_not_send_fallback_message(self):
        reservation = {
            "status": "inplace-handoff-pending", "sessionId": UUID,
            "originalPaneId": "%9", "replacementAgentPid": "88",
            "handoffMessage": "", "inplaceDraft": "",
        }
        state = {"claudeReplacementReservations": {"a": reservation}}
        with patch.object(d, "_claude_prompt_and_message") as send, \
             patch.object(d, "_verify_claude_replacement", return_value=(True, "ready")), \
             patch.object(d, "_persist_claude_replacement_reservations"):
            d.reconcile_claude_replacement_reservations(
                state, Mock(), now=1000.0, inventory_source=lambda: {})
        send.assert_not_called()
        self.assertEqual("inplace-completed", reservation["status"])

    def test_live_placeholder_retries_target_launch_after_transport_failure(self):
        reservation = {"status": "inplace-launch-dispatched",
                       "originalPaneId": "%9", "sessionId": UUID}
        state = {"claudeReplacementReservations": {"a": reservation}}
        with patch.object(d, "_claude_inplace_placeholder", return_value=True), \
             patch.object(d, "_finish_claude_inplace_move", return_value=True) as finish, \
             patch.object(d, "_verify_claude_replacement") as verify, \
             patch.object(d, "_persist_claude_replacement_reservations"):
            d.reconcile_claude_replacement_reservations(
                state, Mock(), now=1000.0, inventory_source=lambda: {})
        finish.assert_called_once()
        verify.assert_not_called()
        self.assertEqual("inplace-source-exit-pending", reservation["status"])

    def test_live_placeholder_retries_source_fallback_after_transport_failure(self):
        reservation = {"status": "inplace-fallback-dispatched",
                       "originalPaneId": "%9", "sessionId": UUID}
        state = {"claudeReplacementReservations": {"a": reservation}}
        with patch.object(d, "_claude_inplace_placeholder", return_value=True), \
             patch.object(d, "_claude_inplace_source_fallback", return_value=True) as fallback, \
             patch.object(d, "_persist_claude_replacement_reservations"):
            d.reconcile_claude_replacement_reservations(
                state, Mock(), now=1000.0, inventory_source=lambda: {})
        fallback.assert_called_once()

    def test_expired_handoff_releases_claim_without_retyping(self):
        reservation = {"status": "inplace-handoff-pending", "sessionId": UUID,
                       "originalPaneId": "%9", "replacementAgentPid": "88",
                       "handoffMessage": "Continue the pending turn.",
                       "launchDispatchedAt": 1.0}
        state = {"claudeReplacementReservations": {"a": reservation}}
        with patch.object(d, "_claude_prompt_and_message", return_value=False), \
             patch.object(d, "_persist_claude_replacement_reservations"):
            d.reconcile_claude_replacement_reservations(
                state, Mock(), now=1000.0, inventory_source=lambda: {})
        self.assertEqual("inplace-handoff-deferred", reservation["status"])

    def test_missing_handoff_agent_releases_claim_after_deadline(self):
        reservation = {"status": "inplace-handoff-pending", "sessionId": UUID,
                       "originalPaneId": "%9", "launchDispatchedAt": 1.0}
        state = {"claudeReplacementReservations": {"a": reservation}}
        with patch.object(d, "_persist_claude_replacement_reservations"):
            d.reconcile_claude_replacement_reservations(
                state, Mock(), now=1000.0, inventory_source=lambda: {})
        self.assertEqual("inplace-handoff-deferred", reservation["status"])

    def test_live_unready_target_releases_claim_after_deadline(self):
        reservation = {"status": "inplace-launch-dispatched", "sessionId": UUID,
                       "originalPaneId": "%9", "targetHome": str(self.target),
                       "launchDispatchedAt": 1.0}
        state = {"claudeReplacementReservations": {"a": reservation}}
        with patch.object(d, "_claude_inplace_placeholder", return_value=False), \
             patch.object(d, "_verify_claude_replacement",
                          return_value=(False, "unknown-modal")), \
             patch.object(d, "_claude_inplace_dead_pane_fallback", return_value=False), \
             patch.object(d, "_live_claude_processes_with_uuid", return_value=["88"]), \
             patch.object(d, "_persist_claude_replacement_reservations"):
            d.reconcile_claude_replacement_reservations(
                state, Mock(), now=1000.0, inventory_source=lambda: {})
        self.assertEqual("inplace-target-unready", reservation["status"])

    def test_unknown_source_birth_does_not_release_uncertain_claim(self):
        reservation = {"status": "inplace-source-exit-uncertain", "sessionId": UUID,
                       "originalPaneId": "%9", "inplaceSourceHit": dict(self.hit)}
        state = {"claudeReplacementReservations": {"a": reservation}}
        with patch.object(d, "_claude_inplace_placeholder", return_value=False), \
             patch.object(d, "_claude_source_process_still_alive", return_value=False), \
             patch.object(d, "_claude_source_process_exited", return_value=False), \
             patch.object(d, "_release_claude_resume_attempt") as release, \
             patch.object(d, "_persist_claude_replacement_reservations"):
            d.reconcile_claude_replacement_reservations(
                state, Mock(), now=1000.0, inventory_source=lambda: {})
        release.assert_not_called()
        self.assertEqual("inplace-source-exit-uncertain", reservation["status"])

    def test_uncertain_respawn_reply_does_not_release_unproved_source(self):
        reservation = {"attemptId": "c" * 32, "sessionId": UUID,
                       "originalPaneId": "%9", "fingerprint": "wall-1"}
        source_info = (["/usr/bin/claude", "--resume", UUID,
                        "--model", "claude-opus-5-5",
                        "--permission-mode", "bypassPermissions"], str(self.source))
        with patch.object(d, "_claim_claude_resume", return_value=(reservation, "")), \
             patch.object(d, "_persist_claude_replacement_reservations"), \
             patch.object(d, "_run_authorized_claude_action",
                          return_value=(None, Mock(reason="transport-unknown"))), \
             patch.object(d, "_claude_source_process_exited", return_value=False), \
             patch.object(d, "_claude_source_process_still_alive", return_value=False), \
             patch.object(d, "_claude_inplace_placeholder", return_value=False), \
             patch.object(d, "_release_claude_resume_attempt") as release, \
             patch.object(d, "_inventory_claude_process_argv", return_value=source_info):
            self.assertFalse(d._start_claude_inplace_move(
                self.hit, UUID, str(self.target), {}, {}, 1000.0,
                Mock(), lambda: {}))
        self.assertEqual("inplace-source-exit-uncertain", reservation["status"])
        release.assert_not_called()

    def test_missing_or_changed_target_credential_blocks_post_exit_launch(self):
        reservation = {
            "status": "inplace-source-exit-pending", "sessionId": UUID,
            "originalPaneId": "%9", "targetHome": str(self.target),
            "inplaceSourceHit": dict(self.hit), "inplaceMarker": "marker",
            "inplaceCommand": "env CLAUDE_CONFIG_DIR=x /usr/bin/claude --resume " + UUID,
        }
        for binding, claimed, actual in (
                ({"digest": ""}, "", None),
                ({"digest": "target", "accessTokenDigest": "old"}, "target", "new")):
            with self.subTest(binding=binding):
                reservation["status"] = "inplace-source-exit-pending"
                reservation["targetDigest"] = claimed
                state = {"claudeLaneBindings": {str(self.target): binding}}
                with patch.object(d, "_claude_source_process_exited", return_value=True), \
                     patch.object(d, "_live_claude_processes_with_uuid", return_value=[]), \
                     patch.object(d, "_claude_inplace_placeholder", return_value=True), \
                     patch.object(d, "_load_json_object_strict", return_value={
                         "enforce": True, "watcher": {"resumeMode": "enforce"}}), \
                     patch.object(d, "_claude_home_wall_latch", return_value=None), \
                     patch.object(d, "_claude_home_access_token_digest", return_value=actual), \
                     patch.object(d, "_claude_inplace_source_fallback", return_value=True) as fallback, \
                     patch.object(d, "_claude_resume_history_ready", return_value=False):
                    self.assertFalse(d._finish_claude_inplace_move(
                        reservation, state, Mock(), lambda: {}))
                fallback.assert_called_once()

    def test_fable_only_latch_does_not_move_idle_opus_pane(self):
        idle = dict(self.hit, screenCapture=capture().replace(NEW_WAIT, ""),
                    wallStatus="", proactiveWalled=True)
        state = {"claudeLaneBindings": {str(self.source): {"digest": "source"}}}
        source_info = (["/usr/bin/claude", "--resume", UUID,
                        "--model", "claude-opus-5-5",
                        "--permission-mode", "bypassPermissions"], str(self.source))
        with patch.object(d, "_claude_home_wall_latch", return_value={
                 "accountDigest": "source", "wallKind": "fable"}), \
             patch.object(d, "_inventory_claude_process_argv", return_value=source_info), \
             patch.object(d, "_claim_claude_resume", return_value=(
                 {"attemptId": "c" * 32, "sessionId": UUID,
                  "originalPaneId": "%9", "fingerprint": "account-wall"}, "")) as claim, \
             patch.object(d, "_persist_claude_replacement_reservations"), \
             patch.object(d, "_run_authorized_claude_action",
                          return_value=((0, "", ""), Mock(reason=""))), \
             patch.object(d, "_finish_claude_inplace_move", return_value=True), \
             patch.object(d, "_claude_source_process_exited", return_value=True):
            self.assertFalse(d._start_claude_inplace_move(
                idle, UUID, str(self.target), {}, state, 1000.0,
                Mock(), lambda: {}))
        claim.assert_not_called()

    def test_persisted_pre_respawn_claim_releases_when_exact_source_survives(self):
        reservation = {"status": "inplace-source-exit-pending", "sessionId": UUID,
                       "originalPaneId": "%9", "inplaceSourceHit": dict(self.hit),
                       "reservedAt": 900.0}
        state = {"claudeReplacementReservations": {"a": reservation}}
        with patch.object(d, "_claude_inplace_placeholder", return_value=False), \
             patch.object(d, "_claude_source_process_still_alive", return_value=True), \
             patch.object(d, "_finish_claude_inplace_move", return_value=False), \
             patch.object(d, "_claude_inplace_dead_pane_fallback", return_value=False), \
             patch.object(d, "_release_claude_resume_attempt") as release, \
             patch.object(d, "_persist_claude_replacement_reservations"):
            d.reconcile_claude_replacement_reservations(
                state, Mock(), now=1000.0, inventory_source=lambda: {})
        release.assert_called_once_with(reservation, state)
        self.assertEqual("inplace-refused", reservation["status"])

    def test_empty_handoff_requires_live_target_before_completion(self):
        reservation = {"status": "inplace-handoff-pending", "sessionId": UUID,
                       "originalPaneId": "%9", "replacementAgentPid": "88",
                       "targetHome": str(self.target), "handoffMessage": ""}
        state = {"claudeReplacementReservations": {"a": reservation}}
        with patch.object(d, "_verify_claude_replacement",
                          return_value=(False, "target-dead")), \
             patch.object(d, "_claude_inplace_dead_pane_fallback", return_value=True) as fallback, \
             patch.object(d, "_persist_claude_replacement_reservations"):
            d.reconcile_claude_replacement_reservations(
                state, Mock(), now=1000.0, inventory_source=lambda: {})
        fallback.assert_called_once()
        self.assertNotEqual("inplace-completed", reservation["status"])


if __name__ == "__main__":
    unittest.main()
