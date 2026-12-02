"""Round-two regressions at the Step 7 wall recovery boundary."""
import hashlib
import json
import sys
import textwrap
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


class DrillReviewFold2(unittest.TestCase):
    def setUp(self):
        self.fx = fallback.V2WallFallback("test_healthy_busy_pane_is_never_cut_over")
        self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)

    signal = fold1.DrillReviewFold1.signal

    def _cached_footer(self):
        return {"lastFooterPermission": "bypassPermissions",
                "lastFooterModel": "claude-sonnet-5-5",
                "lastFooterObservedAt": 100.0,
                "lastFooterAgentPid": "77", "lastFooterAgentStartedAt": 900.0,
                "lastSubmittedPromptAt": 995.0}

    def test_submitted_prompt_after_idle_footer_still_recovers_dialog(self):
        hit = self.fx.hit(drill.CAPTURES.joinpath("dialog.txt").read_text())
        state = {"claudePanes": {hit["pane"]: self._cached_footer()}}
        self.fx.info = (["/usr/bin/claude", "--resume", fallback.UUID,
                         "--model", "claude-sonnet-5-5", "--permission-mode", "manual"],
                        str(self.fx.source))
        moved, reservation, _ = self.fx.start(hit, state)
        self.assertTrue(moved)
        self.assertIn("--permission-mode bypassPermissions", reservation["inplaceCommand"])

    def test_final_visible_permission_change_refuses_cached_bypass(self):
        hit = self.fx.hit(drill.CAPTURES.joinpath("dialog.txt").read_text())
        state = {"claudePanes": {hit["pane"]: self._cached_footer()}}
        state["claudePanes"][hit["pane"]].update({
            "lastFooterObservedAt": 990.0,
            "firstHiddenFooterAt": 1000.0,
            "firstHiddenFooterPriorCaptureAt": 990.0,
            "firstHiddenFooterAgentPid": "77",
            "firstHiddenFooterAgentStartedAt": 900.0,
            "lastSubmittedPromptAt": 990.0,
        })
        final = drill.CAPTURES.joinpath("native-wait.txt").read_text().replace(
            "  Opus 5.5 | ctx:", "  Sonnet 5.5 | ctx:").replace(
            "  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents",
            "  ⏸ manual mode on · ← for agents")
        with patch.object(d, "_claude_source_process_still_alive", return_value=True), \
             patch.object(d, "_claude_inplace_placeholder", return_value=False):
            moved, reservation, _ = self.fx.start(hit, state, final_capture=final)
        self.assertFalse(moved)
        self.assertIn("--permission-mode bypassPermissions", reservation["inplaceCommand"])
        self.assertEqual("source-permission-changed",
                         state["claudePanes"][hit["pane"]]["resumeDeferredReason"])

    def test_signal_idle_prompt_respects_later_exact_session_progress(self):
        hit = self.fx.hit(drill.CAPTURES.joinpath("idle.txt").read_text())
        hit.update(wallStatus="", structuredWall=True)
        state = d.default_state()
        pane = state["claudePanes"].setdefault(hit["pane"], {})
        pane["wallProgressSessionId"] = fallback.UUID
        pane["wallProgressAgentPid"] = "77"
        pane["wallProgressAgentStartedAt"] = 900.0
        with patch.object(d, "CONFIG_ROOT", self.signal(observed=990.0)), \
             patch.object(d.time, "time", return_value=1000.0):
            pane["wallProgressTimestamp"] = 995.0
            moved, _, action = self.fx.start(hit, state)
            self.assertFalse(moved)
            action.assert_not_called()
            self.assertEqual("structured-wall-stale", pane["resumeDeferredReason"])
            pane["wallProgressTimestamp"] = 985.0
            moved, _, _ = self.fx.start(hit, state)
            self.assertTrue(moved)

    def test_signal_idle_prompt_rejects_later_transcript_answer(self):
        hit = self.fx.hit(drill.CAPTURES.joinpath("idle.txt").read_text())
        hit.update(wallStatus="", structuredWall=True)
        self.fx.transcript.write_text(json.dumps({
            "sessionId": fallback.UUID, "type": "assistant",
            "timestamp": "1970-01-01T00:16:35Z",
            "message": {"role": "assistant", "model": "claude-opus-5-5",
                        "id": "msg_answer", "content": [
                            {"type": "text", "text": "Work completed"}]},
        }) + "\n")
        state = d.default_state()
        with patch.object(d, "CONFIG_ROOT", self.signal(observed=990.0)):
            moved, _, action = self.fx.start(hit, state)
        self.assertFalse(moved)
        action.assert_not_called()
        self.assertEqual("structured-wall-stale",
                         state["claudePanes"][hit["pane"]]["resumeDeferredReason"])

    def test_dated_reset_rolls_year_only_outside_elapsed_window(self):
        cases = (
            (datetime(2026, 12, 30, 12, tzinfo=timezone.utc),
             "Jan 2, 12pm (Europe/Berlin)", datetime(2027, 1, 2, 11, tzinfo=timezone.utc)),
            (datetime(2026, 12, 31, 12, tzinfo=timezone.utc),
             "Jan 1, 4pm (UTC)", datetime(2027, 1, 1, 16, tzinfo=timezone.utc)),
            (datetime(2026, 10, 1, 14, 1, tzinfo=timezone.utc),
             "Oct 1, 4pm (Europe/Berlin)", datetime(2026, 10, 1, 14, tzinfo=timezone.utc)),
        )
        for now, date_text, expected in cases:
            with self.subTest(date_text=date_text):
                banner = "Usage limit reached · limit resets " + date_text
                match = d.ClaudeWallMatch(banner, "", "usage", 0)
                self.assertEqual(expected.timestamp(), d._claude_post_reset_at(
                    match, now.timestamp()))

    def test_native_wait_rewraps_at_every_width(self):
        capture = drill.CAPTURES.joinpath("native-wait.txt").read_text()
        first = capture.index("  ⚠ Usage limit reached")
        last = capture.index("  Opus 5.5 | ctx:", first)
        banner = ("⚠ Usage limit reached · limit resets Oct 1, 4pm · "
                  "Continuing automatically at Oct 1, 4pm · esc to cancel · "
                  "/usage-credits to continue now")
        for width in (61, 80, 120, 200):
            with self.subTest(width=width):
                wrapped = "\n".join("  " + row for row in textwrap.wrap(
                    banner, width=width - 2, break_long_words=True)) + "\n"
                current = capture[:first] + wrapped + capture[last:]
                self.assertTrue(d._claude_usage_limit_waiting(current))
                self.assertIsNotNone(d._claude_wall_match(current))
                pane_line = "%4313\t77\tclaude\t40\tprogram\twork\t/work\t@1\t$1\tclaude\n"
                inventory = {"77": {"start_time": 900.0, "argv": self.fx.info[0]}}
                with patch.object(d, "run_command", side_effect=[
                         (0, pane_line, ""), (0, current, "")]), \
                     patch.object(d, "_pane_claude_info", return_value={
                         "claudePid": "77", "home": str(self.fx.source)}), \
                     patch.object(d, "claude_live_uuid", return_value=("argv", fallback.UUID)), \
                     patch.object(d, "refresh_forge_registry"):
                    # 2026-11-10: the footer's "Oct 1, 4pm" now takes the zone of
                    # the banner above it; scan at the drill's own time.
                    hits = d.scan_claude_panes(d.default_state(), 1790754480.0, Mock(),
                                               lambda: inventory)
                self.assertEqual(1, len(hits))
                self.assertTrue(hits[0]["nativeWait"])
                self.assertTrue(hits[0]["dialogWaiting"])

    def test_signal_without_credential_change_timestamp_is_current(self):
        hit = self.fx.hit("busy screen without a wall")
        hit["wallStatus"] = ""
        state = d.default_state()
        state.setdefault("claudeLaneBindings", {})[str(self.fx.source)] = {"digest": "same-account"}
        with patch.object(d, "CONFIG_ROOT", self.signal()):
            moved, calls, _ = self.fx.resume([hit], state)
        self.assertEqual(1, len(moved))
        self.assertEqual([False], [fallback_due for _, _, fallback_due in calls])

    def test_rebalance_reads_same_no_change_signal_generation(self):
        hit = self.fx.hit("busy screen without a wall")
        state = d.default_state()
        state.setdefault("claudeLaneBindings", {})[str(self.fx.source)] = {
            "digest": "same-account"}
        evaluation = d.AccountEvaluation(
            "1", True, 0.1, 20.0, False,
            five_hour_percent=20.0, weekly_percent=20.0)
        snapshot = d.ProviderSnapshot("claude", "1", (
            d.AccountSnapshot("1", (d.Window(
                "5h", 20.0, d.WindowKind.FIVE_HOUR, 4000.0),),
                observed_at=980.0, probe_succeeded_at=980.0,
                credential_usable=True),))
        with patch.object(d, "CONFIG_ROOT", self.signal(observed=990.0)):
            self.assertEqual((100.0, 20.0), d._rebalance_usage(
                str(self.fx.source), evaluation, snapshot, [hit], state, 1000.0))
        late = d.dataclasses.replace(snapshot, accounts=(
            d.dataclasses.replace(snapshot.accounts[0], observed_at=-80.0),
        ))
        self.assertEqual((20.0, 20.0), d._rebalance_usage(
            str(self.fx.source), evaluation, late, [], state, 1000.0, 1200.0))

    def test_structured_wall_log_once_until_state_changes(self):
        hit = self.fx.hit("busy screen without a wall")
        hit["wallStatus"] = ""
        state = d.default_state()
        log = Mock()
        with patch.object(d, "CONFIG_ROOT", self.signal()), \
             patch.object(fallback, "Mock", return_value=log):
            self.fx.resume([hit], state)
            self.fx.resume([hit], state)
            self.signal(observed=990.0)
            path = next((self.fx.root / "config" / "signals").glob("*.json"))
            record = json.loads(path.read_text())
            record["rate_limits"]["five_hour"]["resets_at"] = 5000.0
            path.write_text(json.dumps(record))
            self.fx.resume([hit], state)
        structured = [call for call in log.write.call_args_list
                      if call.args and call.args[0].startswith("Claude wall structured")]
        self.assertEqual(2, len(structured))


if __name__ == "__main__":
    unittest.main()
