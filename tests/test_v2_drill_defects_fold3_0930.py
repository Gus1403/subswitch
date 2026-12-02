"""Round-three regressions for the Step 7 recovery drill."""
import json
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "daemon"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import subswitchd as d
import test_v2_wall_fallback as fallback
import test_v2_drill_defects_0930 as drill
import test_v2_drill_defects_fold1_0930 as fold1


def setUpModule():
    # Never the live ~/.config/subswitch: these tests persist and lock through the path globals.
    import tempfile
    from unittest.mock import patch
    global _ISOLATED_CONFIG, _ISOLATED_PATCHES
    _ISOLATED_CONFIG = tempfile.TemporaryDirectory()
    _ISOLATED_PATCHES = [patch.object(d, name, value)
                         for name, value in d.subswitch_paths(_ISOLATED_CONFIG.name).items()]
    for isolated in _ISOLATED_PATCHES:
        isolated.start()


def tearDownModule():
    for isolated in reversed(_ISOLATED_PATCHES):
        isolated.stop()
    _ISOLATED_CONFIG.cleanup()


class DrillReviewFold3(unittest.TestCase):
    def setUp(self):
        self.fx = fallback.V2WallFallback("test_healthy_busy_pane_is_never_cut_over")
        self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)

    signal = fold1.DrillReviewFold1.signal

    def scan(self, capture, state):
        source = str(self.fx.source)
        pane_line = "%4313\t77\tclaude\t40\tprogram\twork\t/work\t@1\t$1\tclaude\n"
        inventory = {"77": {"start_time": 900.0, "argv": self.fx.info[0]}}
        with patch.object(d, "run_command", side_effect=[
                 (0, pane_line, ""), (0, capture, "")]), \
             patch.object(d, "_pane_claude_info", return_value={
                 "claudePid": "77", "home": source}), \
             patch.object(d, "claude_live_uuid", return_value=("argv", fallback.UUID)), \
             patch.object(d, "refresh_forge_registry"):
            return d.scan_claude_panes(state, 1000.0, Mock(), lambda: inventory)

    def test_unknown_visible_model_blocks_hidden_footer_recovery_with_name(self):
        visible = drill.CAPTURES.joinpath("idle.txt").read_text().replace(
            "Opus 5.5 | ctx:", "Future 7 | ctx:")
        state = d.default_state()
        self.scan(visible, state)
        remembered = state["claudePanes"]["%4313"]
        self.assertIn("Future 7", remembered["lastFooterModelRaw"])
        hit = self.fx.hit(drill.CAPTURES.joinpath("dialog.txt").read_text())
        moved, _, action = self.fx.start(hit, state)
        self.assertFalse(moved)
        action.assert_not_called()
        self.assertTrue(remembered["resumeDeferredReason"].startswith("source-model-unknown"))
        self.assertIn("Future 7", remembered["resumeDeferredReason"])

    def test_hidden_footer_permission_uses_pid_when_birth_is_temporarily_missing(self):
        hit = self.fx.hit(drill.CAPTURES.joinpath("dialog.txt").read_text())
        hit["agentStartedAt"] = None
        self.fx.info = (["/usr/bin/claude", "--resume", fallback.UUID,
                         "--model", "claude-opus-5-5",
                         "--dangerously-skip-permissions"], str(self.fx.source))
        state = {"claudePanes": {hit["pane"]: {
            "lastFooterPermission": "manual", "lastFooterModel": "claude-opus-5-5",
            "lastFooterObservedAt": 990.0, "lastFooterAgentPid": "77",
            "lastFooterAgentStartedAt": 900.0}}}
        proc_root = self.fx.root / "proc"
        stat = proc_root / "77" / "stat"
        stat.parent.mkdir(parents=True, exist_ok=True)
        stat.write_text("77 (claude) " + " ".join(["S", *(["0"] * 18), "900"]) + "\n")
        with patch.object(d, "CLAUDE_PROC_ROOT", proc_root):
            moved, reservation, _ = self.fx.start(hit, state)
        self.assertTrue(moved)
        self.assertIn("--permission-mode manual", reservation["inplaceCommand"])
        self.assertNotIn("bypassPermissions", reservation["inplaceCommand"])

    def test_signal_uses_latest_saturated_window_reset(self):
        root = self.signal()
        path = next((root / "signals").glob("*.json"))
        record = json.loads(path.read_text())
        record["rate_limits"]["five_hour"]["resets_at"] = 8200.0
        record["rate_limits"]["seven_day"] = {
            "used_percentage": 100, "resets_at": 260200.0}
        path.write_text(json.dumps(record))
        hit = self.fx.hit("busy screen without a wall")
        with patch.object(d, "CONFIG_ROOT", root):
            self.assertEqual(("seven_day", 260200.0, 990.0),
                             d._claude_signal_wall(hit, 1000.0, d.default_state()))

    def test_scanner_rejects_signal_after_exact_session_progress(self):
        root = self.signal()
        state = d.default_state()
        pane = state["claudePanes"].setdefault("%4313", {})
        pane.update(wallProgressSessionId=fallback.UUID, wallProgressAgentPid="77",
                    wallProgressAgentStartedAt=900.0, wallProgressTimestamp=995.0)
        with patch.object(d, "CONFIG_ROOT", root):
            self.assertEqual([], self.scan("busy screen without a wall", state))
            self.assertNotIn("messageFingerprint", pane)
            self.assertNotIn("wallResetsAt", pane)
            self.assertEqual(0, state["operationalCounters"].get("wall_dialog_seen", 0))
            pane["wallProgressTimestamp"] = 985.0
            hits = self.scan("busy screen without a wall", state)
        self.assertEqual(1, len(hits))
        self.assertTrue(hits[0]["structuredWall"])
        self.assertEqual(4000.0, pane["wallResetsAt"])

    def test_native_wait_allows_blank_row_before_credits(self):
        capture = ("  ⚠ Usage limit reached · continuing automatically at 8:30am · esc to cancel\n"
                   "\n  ⚠ /usage-credits to continue now\n"
                   "  Opus 5.5 | ctx: 1k/1000k | main\n"
                   "  ⏵⏵ bypass permissions on")
        self.assertTrue(d._claude_usage_limit_waiting(capture))
        self.assertIsNotNone(d._claude_native_wait_match(capture))

    def test_scanner_does_not_persist_unused_capture_history(self):
        state = d.default_state()
        self.scan(drill.CAPTURES.joinpath("idle.txt").read_text(), state)
        self.scan("busy screen without a wall", state)
        pane = state["claudePanes"]["%4313"]
        unused = ("firstHiddenFooterAt", "firstHiddenFooterPriorCaptureAt",
                  "firstHiddenFooterAgentPid", "firstHiddenFooterAgentStartedAt",
                  "lastCaptureAgentPid", "lastCaptureAgentStartedAt",
                  "lastFooterAt", "lastSubmittedPromptAt")
        self.assertEqual([], [key for key in unused if key in pane])

    def test_structured_refusal_keeps_specific_permission_or_model_reason(self):
        hit = self.fx.hit("busy screen without a wall")
        hit["structuredWall"] = True
        for reason in ("source-permission-changed", "source-model-changed"):
            with self.subTest(reason=reason):
                state = d.default_state()
                reservation = {"attemptId": "a" * 32, "sessionId": fallback.UUID,
                               "originalPaneId": hit["pane"], "fingerprint": "wall-1"}
                active = "✳ Working on request…\n❯ running tool"
                with patch.object(d, "CONFIG_ROOT", self.signal()), \
                     patch.object(d.time, "time", return_value=1000.0), \
                     patch.object(d, "_claim_claude_resume", return_value=(reservation, "")), \
                     patch.object(d, "_persist_claude_replacement_reservations"), \
                     patch.object(d, "_inventory_claude_process_argv", return_value=self.fx.info), \
                     patch.object(d, "_claude_permission_settings_match", return_value=True), \
                     patch.object(d, "_claude_source_process_still_alive", return_value=True), \
                     patch.object(d, "_claude_inplace_placeholder", return_value=False), \
                     patch.object(d, "_run_authorized_claude_action", return_value=(
                         None, Mock(reason=reason, capture=active))):
                    moved = d._start_claude_inplace_move(
                        hit, fallback.UUID, str(self.fx.target),
                        {"watcher": {"resumeMode": "enforce"}}, state, 1000.0,
                        Mock(), lambda: {}, fallback=True)
                self.assertFalse(moved)
                self.assertEqual(reason, state["claudePanes"][hit["pane"]]["resumeDeferredReason"])

    def test_new_year_dated_reset_keeps_elapsed_previous_year(self):
        cases = (
            (datetime(2027, 1, 1, 10, tzinfo=timezone.utc), "Dec 31, 4pm (UTC)",
             datetime(2026, 12, 31, 16, tzinfo=timezone.utc)),
            (datetime(2026, 12, 30, 12, tzinfo=timezone.utc),
             "Jan 2, 12pm (Europe/Berlin)",
             datetime(2027, 1, 2, 11, tzinfo=timezone.utc)),
        )
        for now, date_text, expected in cases:
            with self.subTest(date_text=date_text):
                match = d.ClaudeWallMatch(
                    "Usage limit reached · limit resets " + date_text, "", "usage", 0)
                self.assertEqual(expected.timestamp(),
                                 d._claude_post_reset_at(match, now.timestamp()))


if __name__ == "__main__":
    unittest.main()
