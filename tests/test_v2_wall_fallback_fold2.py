"""Review round two regressions at the wall mover boundary."""
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "daemon"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import subswitchd as d
import test_v2_wall_fallback as previous

UUID = previous.UUID
FIXTURES = previous.FIXTURES


class WallFallbackFold2(unittest.TestCase):
    def setUp(self):
        self.fx = previous.V2WallFallback("test_healthy_busy_pane_is_never_cut_over")
        self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)
        self.capture = (FIXTURES / "pane-4313.txt").read_text()
        self.hit = self.fx.hit(self.capture)

    def test_source_untouched_reservation_does_not_penalize_target(self):
        state = d.default_state()
        state["claudeReplacementReservations"]["old"] = {
            "kind": "pane", "originalPaneId": "%4313", "sessionId": UUID,
            "targetHome": str(self.fx.target), "reservedAt": 990.0,
            "status": "inplace-refused", "sourceUntouched": True,
            "sourceExitError": "draft-final-capture-save-failed"}
        moved, calls, _ = self.fx.resume([self.hit], state)
        self.assertEqual(1, len(moved))
        self.assertEqual(str(self.fx.target), calls[0][1])

        state["claudeReplacementReservations"]["old"]["sourceUntouched"] = False
        state["claudeReplacementReservations"]["old"]["sourceExitError"] = "owner refused target failure"
        moved, calls, state = self.fx.resume([self.hit], state)
        self.assertEqual([], calls)
        self.assertEqual("target-recently-tried-for-this-session",
                         state["claudePanes"]["%4313"]["resumeDeferredReason"])

    def test_unknown_live_model_refuses_with_specific_reason(self):
        self.hit["screenCapture"] = self.capture.replace(
            "Opus 5.5 | ctx:", "Sonnet 6 | ctx:")
        state = {}
        with patch.object(d, "_inventory_claude_process_argv", return_value=self.fx.info), \
             patch.object(d, "_claude_wall_move_refusal", wraps=d._claude_wall_move_refusal) as refusal:
            moved = d._start_claude_inplace_move(
                self.hit, UUID, str(self.fx.target), {}, state, 1000.0,
                Mock(), lambda: {}, fallback=True)
        self.assertFalse(moved)
        self.assertEqual("source-model-unrecognized", refusal.call_args.args[4])
        self.assertEqual("source-model-unrecognized",
                         state["claudePanes"]["%4313"]["resumeDeferredReason"])

    def test_no_model_marker_allows_documented_default(self):
        capture = "\n".join(line for line in self.capture.splitlines()
                            if "Opus 5.5 | ctx:" not in line)
        info = (["/usr/bin/claude", "--resume", UUID,
                 "--permission-mode", "bypassPermissions"], str(self.fx.source))
        with patch.object(d, "_claude_last_transcript_model", return_value=None), \
             patch.object(d, "_claude_permission_settings_match", return_value=True):
            args = d._claude_recovery_argv(
                info, UUID, capture, str(self.fx.source), str(self.fx.target),
                default_model_if_unknown=True)
        self.assertIn("claude-opus-5-5", args)

    def test_explicit_argv_model_beats_older_transcript_without_footer_model(self):
        capture = "\n".join(line for line in self.capture.splitlines()
                            if "Opus 5.5 | ctx:" not in line)
        info = (["/usr/bin/claude", "--resume", UUID,
                 "--model", "claude-fable-5-1",
                 "--permission-mode", "bypassPermissions"], str(self.fx.source))
        with patch.object(d, "_claude_last_transcript_model",
                          return_value="claude-opus-5-5"), \
             patch.object(d, "_claude_permission_settings_match", return_value=True):
            args = d._claude_recovery_argv(
                info, UUID, capture, str(self.fx.source), str(self.fx.target),
                default_model_if_unknown=True)
        self.assertEqual("claude-fable-5-1", args[args.index("--model") + 1])

    def test_final_live_model_change_refuses_before_respawn(self):
        state = {}
        reservation = {"attemptId": "a" * 32, "sessionId": UUID,
                       "originalPaneId": self.hit["pane"], "fingerprint": "wall-1"}
        final = self.capture.replace("Opus 5.5 | ctx:", "Sonnet 6 | ctx:")
        dispatched = []

        def action(*_args, **kwargs):
            refusal = kwargs["before_dispatch"](Mock(capture=final))
            if refusal:
                return None, Mock(reason=refusal, capture=final)
            dispatched.append(True)
            return (0, "", ""), Mock(reason="", capture=final)

        with patch.object(d, "_claim_claude_resume", return_value=(reservation, "")), \
             patch.object(d, "_persist_claude_replacement_reservations"), \
             patch.object(d, "_run_authorized_claude_action", side_effect=action), \
             patch.object(d, "_claude_source_process_still_alive", return_value=True), \
             patch.object(d, "_claude_inplace_placeholder", return_value=False), \
             patch.object(d, "_release_claude_resume_attempt"), \
             patch.object(d, "_inventory_claude_process_argv", return_value=self.fx.info):
            moved = d._start_claude_inplace_move(
                self.hit, UUID, str(self.fx.target), {}, state, 1000.0,
                Mock(), lambda: {}, fallback=True)
        self.assertFalse(moved)
        self.assertEqual([], dispatched)
        self.assertEqual("source-model-unrecognized",
                         state["claudePanes"]["%4313"]["resumeDeferredReason"])

    def test_unflagged_busy_hit_on_latched_home_stays_put(self):
        hit = dict(self.hit, screenCapture="busy work without usage wall",
                   wallStatus="", accountId="1", proactiveWalled=False)
        state = d.default_state()
        state["claudeLaneBindings"] = {str(self.fx.source): {"digest": "source-digest"}}
        state["providers"]["claude"]["walled"][str(self.fx.source)] = {
            "accountDigest": "source-digest", "resetAt": 4000.0, "wallKind": "usage"}
        moved, calls, _ = self.fx.resume([hit], state)
        self.assertEqual(([], []), (moved, calls))
        hit["proactiveWalled"] = True
        moved, calls, _ = self.fx.resume([hit], state)
        self.assertEqual(1, len(moved))
        self.assertEqual("%4313", calls[0][0])

    def test_auth_dead_hit_does_not_enter_inplace_wall_move(self):
        hit = dict(self.hit, authDead=True)
        _, calls, _ = self.fx.resume([hit])
        self.assertEqual([], calls)

    def test_stale_prompt_above_usage_dialog_is_not_an_unsent_draft(self):
        capture = (Path(__file__).parent / "fixtures" /
                   "claude-usage-limit-dialog-four-option-1028.txt").read_text()
        capture = "❯ /rate-limit-options\n" + capture
        hit = self.fx.hit(capture)
        with patch.object(d, "_claude_recovery_argv", return_value=self.fx.info[0]), \
             patch.object(d, "_save_claude_ambiguous_draft") as save:
            # A footer receipt for this holder (else the dialog gets Esc first).
            moved, _, _ = self.fx.start(hit, {"claudePanes": {hit["pane"]: {
            "lastFooterPermission": "bypassPermissions", "lastFooterModel": "claude-opus-5-5",
            "lastFooterObservedAt": 990.0, "lastFooterAgentPid": "77",
            "lastFooterAgentStartedAt": 900.0}}})
        self.assertTrue(moved)
        save.assert_not_called()

    def test_draft_save_failure_after_claim_keeps_target_retryable(self):
        capture = "\n".join(("─" * 40, "❯ first line", "  second line",
                             "─" * 40, "⚠ Usage limit reached · continuing automatically at Oct 2",
                             "  Opus 5.5 | ctx: 1k/1000k (1%) | main",
                             "  ⏵⏵ bypass permissions on"))
        hit = self.fx.hit(capture)
        state = {}
        reservation = {"attemptId": "a" * 32, "sessionId": UUID,
                       "originalPaneId": hit["pane"], "fingerprint": "wall-1"}
        released = []

        def release(*_args, **kwargs):
            released.append(kwargs.get("commit_replacement"))

        with patch.object(d, "_claim_claude_resume", return_value=(reservation, "")), \
             patch.object(d, "_persist_claude_replacement_reservations"), \
             patch.object(d, "_save_claude_ambiguous_draft", side_effect=OSError("full")), \
             patch.object(d, "_claude_source_process_still_alive", return_value=True), \
             patch.object(d, "_release_claude_resume_attempt", side_effect=release), \
             patch.object(d, "_inventory_claude_process_argv", return_value=self.fx.info):
            self.assertFalse(d._start_claude_inplace_move(
                hit, UUID, str(self.fx.target), {}, state, 1000.0, Mock(),
                lambda: {}, fallback=True))
        self.assertEqual([True], released)
        self.assertTrue(reservation["sourceUntouched"])
        self.assertEqual("draft-capture-save-failed",
                         state["claudePanes"]["%4313"]["resumeDeferredReason"])

    def test_draft_save_failure_with_unproven_source_is_still_untouched(self):
        capture = "\n".join(("─" * 40, "❯ first line", "  second line",
                             "─" * 40, "⚠ Usage limit reached · continuing automatically at Oct 2",
                             "  Opus 5.5 | ctx: 1k/1000k (1%) | main",
                             "  ⏵⏵ bypass permissions on"))
        hit = self.fx.hit(capture)
        state = {}
        reservation = {"attemptId": "b" * 32, "sessionId": UUID,
                       "originalPaneId": hit["pane"], "fingerprint": "wall-1"}
        released = []
        with patch.object(d, "_claim_claude_resume", return_value=(reservation, "")), \
             patch.object(d, "_persist_claude_replacement_reservations"), \
             patch.object(d, "_save_claude_ambiguous_draft", side_effect=OSError("full")), \
             patch.object(d, "_claude_source_process_still_alive", return_value=False), \
             patch.object(d, "_release_claude_resume_attempt",
                          side_effect=lambda *a, **k: released.append(True)), \
             patch.object(d, "_inventory_claude_process_argv", return_value=self.fx.info):
            self.assertFalse(d._start_claude_inplace_move(
                hit, UUID, str(self.fx.target), {}, state, 1000.0, Mock(),
                lambda: {}, fallback=True))
        self.assertEqual("inplace-refused", reservation["status"])
        self.assertTrue(reservation["sourceUntouched"])
        self.assertEqual([True], released)

    def test_failed_respawn_with_live_source_is_untouched(self):
        capture = "\n".join(("─" * 40, "❯ ", "─" * 40,
                             "⚠ Usage limit reached · continuing automatically at Oct 2",
                             "  Opus 5.5 | ctx: 1k/1000k (1%) | main",
                             "  ⏵⏵ bypass permissions on"))
        hit = self.fx.hit(capture)
        state = {}
        reservation = {"attemptId": "c" * 32, "sessionId": UUID,
                       "originalPaneId": hit["pane"], "fingerprint": "wall-1"}
        with patch.object(d, "_claim_claude_resume", return_value=(reservation, "")), \
             patch.object(d, "_persist_claude_replacement_reservations"), \
             patch.object(d, "_run_authorized_claude_action",
                          return_value=((1, "", "tmux respawn failed"), Mock(reason="", capture=capture))), \
             patch.object(d, "_claude_source_process_still_alive", return_value=True), \
             patch.object(d, "_claude_inplace_placeholder", return_value=False), \
             patch.object(d, "_release_claude_resume_attempt"), \
             patch.object(d, "_inventory_claude_process_argv", return_value=self.fx.info):
            self.assertFalse(d._start_claude_inplace_move(
                hit, UUID, str(self.fx.target), {}, state, 1000.0, Mock(),
                lambda: {}, fallback=True))
        self.assertTrue(reservation["sourceUntouched"])

    def test_ambiguous_dump_waits_for_claim_and_is_deleted_on_refusal(self):
        capture = "\n".join(("─" * 40, "❯ first line", "  second line",
                             "─" * 40, "⚠ Usage limit reached · continuing automatically at Oct 2",
                             "  Opus 5.5 | ctx: 1k/1000k (1%) | main",
                             "  ⏵⏵ bypass permissions on"))
        hit = self.fx.hit(capture)
        state = {}
        reservation = {"attemptId": "a" * 32, "sessionId": UUID,
                       "originalPaneId": hit["pane"], "fingerprint": "wall-1"}
        drafts = self.fx.root / "config" / "drafts"

        def refuse(*_args, **kwargs):
            self.assertTrue(Path(reservation["inplaceDraftPath"]).is_file())
            return None, Mock(reason="owner refused state=busy predicates=ready")

        def claim(*_args, **_kwargs):
            self.assertEqual([], list(drafts.glob("*.txt")))
            return reservation, ""

        with patch.object(d, "CONFIG_ROOT", self.fx.root / "config"), \
             patch.object(d, "_claim_claude_resume", side_effect=claim), \
             patch.object(d, "_persist_claude_replacement_reservations"), \
             patch.object(d, "_run_authorized_claude_action", side_effect=refuse), \
             patch.object(d, "_claude_source_process_still_alive", return_value=True), \
             patch.object(d, "_claude_inplace_placeholder", return_value=False), \
             patch.object(d, "_release_claude_resume_attempt"), \
             patch.object(d, "_inventory_claude_process_argv", return_value=self.fx.info):
            self.assertFalse(d._start_claude_inplace_move(
                hit, UUID, str(self.fx.target), {}, state, 1000.0, Mock(),
                lambda: {}, fallback=True))
        self.assertEqual([], list(drafts.glob("*.txt")))
        self.assertTrue(reservation["sourceUntouched"])

    def test_missing_transcript_does_not_write_ambiguous_dump(self):
        capture = "\n".join(("─" * 40, "❯ first line", "  second line",
                             "─" * 40, "⚠ Usage limit reached · continuing automatically at Oct 2",
                             "  Opus 5.5 | ctx: 1k/1000k (1%) | main",
                             "  ⏵⏵ bypass permissions on"))
        hit = self.fx.hit(capture)
        self.fx.transcript.unlink()
        with patch.object(d, "_claude_history_transfer_preflight", return_value=True), \
             patch.object(d, "_inventory_claude_process_argv", return_value=self.fx.info), \
             patch.object(d, "_save_claude_ambiguous_draft") as save:
            self.assertFalse(d._start_claude_inplace_move(
                hit, UUID, str(self.fx.target), {}, {}, 1000.0, Mock(),
                lambda: {}, fallback=True))
        save.assert_not_called()

    def test_drafts_older_than_seven_days_are_pruned(self):
        root = self.fx.root / "config"
        drafts = root / "drafts"
        drafts.mkdir(parents=True)
        old = drafts / "old.txt"
        recent = drafts / "recent.txt"
        old.write_text("old")
        recent.write_text("recent")
        import os
        os.utime(old, (time.time() - 8 * 86400, time.time() - 8 * 86400))
        with patch.object(d, "CONFIG_ROOT", root):
            saved = d._save_claude_ambiguous_draft(UUID, "current")
        self.assertFalse(old.exists())
        self.assertTrue(recent.exists())
        self.assertTrue(Path(saved).exists())


if __name__ == "__main__":
    unittest.main()
