"""Real September 30 wall captures at the v2 move boundary."""
import json
import hashlib
from datetime import datetime, timezone
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "daemon"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import subswitchd as d
import test_v2_wall_fallback as fallback

UUID = fallback.UUID

CAPTURES = Path(__file__).parent / "fixtures" / "v2-drill-0930"


class DrillDefects(unittest.TestCase):
    def setUp(self):
        self.fx = fallback.V2WallFallback("test_healthy_busy_pane_is_never_cut_over")
        self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)

    def capture(self, name):
        return (CAPTURES / (name + ".txt")).read_text()

    def test_dialog_hidden_footer_fallback_uses_pid_footer_then_new_pid_argv(self):
        capture = self.capture("dialog")
        hit = self.fx.hit(capture)
        info = (["/usr/bin/claude", "--resume", UUID, "--model", "claude-sonnet-5-5",
                 "--permission-mode", "manual"], str(self.fx.source))
        self.fx.info = info
        state = {"claudePanes": {hit["pane"]: {
            "lastFooterPermission": "bypassPermissions",
            "lastFooterModel": "claude-sonnet-5-5",
            "lastFooterObservedAt": 990.0,
            "lastFooterAgentPid": "77", "lastFooterAgentStartedAt": 900.0}}}
        moved, reservation, action = self.fx.start(hit, state)
        self.assertTrue(moved)
        self.assertEqual("wall-fallback-cutover", action.call_args.args[3])
        self.assertIn("--model claude-sonnet-5-5", reservation["inplaceCommand"])
        self.assertIn("--permission-mode bypassPermissions", reservation["inplaceCommand"])

        state["claudePanes"][hit["pane"]]["lastFooterAgentStartedAt"] = 899.0
        moved, reservation, _ = self.fx.start(hit, state)
        self.assertTrue(moved)
        self.assertIn("--permission-mode manual", reservation["inplaceCommand"])

        state["claudePanes"][hit["pane"]]["lastFooterAgentPid"] = "78"
        moved, reservation, _ = self.fx.start(hit, state)
        self.assertTrue(moved)
        self.assertIn("--permission-mode manual", reservation["inplaceCommand"])

        self.fx.info = (["/usr/bin/claude", "--resume", UUID, "--model",
                         "claude-sonnet-5-5", "--dangerously-skip-permissions"],
                        str(self.fx.source))
        # 2026-11-10 drill %3999: an unproved bypass is no longer relaunched in
        # default mode; the dialog is closed with Esc and the next scan reads
        # the real footer (test_weekly_wall_moves_1110).
        # The same-tick re-read still sees the dialog: leave it for next tick.
        with patch.object(d, "run_command", return_value=(0, capture, "")), \
             patch.object(d.time, "sleep"):
            moved, reservation, action = self.fx.start(hit, state)
        self.assertFalse(moved)
        self.assertEqual("wall-usage-dialog-dismiss", action.call_args.args[3])
        self.assertEqual(["tmux", "send-keys", "-t", hit["pane"], "Escape"],
                         action.call_args.args[0])

    def test_implicit_default_permission_without_footer(self):
        hit = self.fx.hit(self.capture("dialog"))
        info = (["/usr/bin/claude", "--resume", UUID, "--model", "claude-sonnet-5-5"],
                str(self.fx.source))
        self.fx.info = info
        state = {}
        moved, reservation, _ = self.fx.start(hit, state)
        self.assertTrue(moved)
        self.assertIn("--permission-mode default", reservation["inplaceCommand"])

    def test_visible_unrecognized_permission_does_not_borrow_cached_mode(self):
        capture = self.capture("native-wait").replace(
            "⏵⏵ bypass permissions on", "⏵⏵ unknown permission on")
        hit = self.fx.hit(capture)
        state = {"claudePanes": {hit["pane"]: {
            "lastFooterPermission": "bypassPermissions",
            "lastFooterModel": "claude-opus-5-5",
            "lastFooterAgentPid": "77", "lastFooterAgentStartedAt": 900.0}}}
        moved, _, _ = self.fx.start(hit, state)
        self.assertFalse(moved)
        self.assertEqual("source-argv-unrecoverable",
                         state["claudePanes"][hit["pane"]]["resumeDeferredReason"])

    def test_native_wait_wrapped_banner_fingerprint_and_reset(self):
        capture = self.capture("native-wait")
        wall = d._claude_wall_match(capture)
        self.assertIsNotNone(wall)
        self.assertIn("limit resets Oct 1, 4pm", wall.banner)
        self.assertEqual(d.claude_limit_fingerprint(capture, 100, 1790754480),
                         d.claude_limit_fingerprint(capture, 100, 1790754540))
        # 2026-11-10: the zone-less footer takes the zone of the rejection
        # banner above it with the same date and clock (Oct 1, 4pm Berlin).
        self.assertEqual(datetime(2026, 10, 1, 14, tzinfo=timezone.utc).timestamp(),
                         d.claude_limit_reset_at(capture, 1790754480))

    def test_native_wait_reset_and_continuation_must_agree(self):
        capture = self.capture("native-wait").replace(
            "Continuing automatically at Oct 1, 4pm",
            "Continuing automatically at Oct 2, 4pm")
        self.assertIsNone(d._claude_native_wait_match(capture))

    def test_resume_routes_three_real_captures_to_safe_owner(self):
        real_start = d._start_claude_inplace_move
        for name in ("idle", "dialog", "native-wait"):
            with self.subTest(name=name):
                hit = self.fx.hit(self.capture(name))
                state = d.default_state()
                dispatched = []
                state["claudePanes"][hit["pane"]] = {
                    "wallFallbackFirstObserved": {"sessionId": UUID, "at": 819.0}}
                if name == "dialog":
                    # 2026-11-10: a footer receipt for this exact process proves
                    # its permission under the dialog (else Esc comes first).
                    state["claudePanes"][hit["pane"]].update({
                        "lastFooterPermission": "bypassPermissions",
                        "lastFooterModel": "claude-opus-5-5",
                        "lastFooterObservedAt": 990.0,
                        "lastFooterAgentPid": "77", "lastFooterAgentStartedAt": 900.0})
                if name == "idle":
                    # The capture has a rejected turn above the empty editor;
                    # the scan supplies this exact transcript fact in life.
                    hit.update(proactiveWalled=True,
                               transcriptRejection={"at": 990.0})
                    state.setdefault("claudeLaneBindings", {})[str(self.fx.source)] = {"digest": "source-digest"}
                    state["providers"]["claude"]["walled"][str(self.fx.source)] = {
                        "accountDigest": "source-digest", "resetAt": 4000.0,
                        "wallKind": "usage"}
                def dispatch(move_hit, _target, fallback_due):
                    self.assertEqual(name != "idle", fallback_due)
                    with patch.object(d, "_start_claude_inplace_move", real_start):
                        did_move, _, action = self.fx.start(
                            move_hit, state, fallback=fallback_due)
                    if did_move:
                        dispatched.append(action.call_args.args[3])
                    return did_move
                moved, calls, _ = self.fx.resume([hit], state, move=dispatch)
                self.assertEqual(1, len(moved))
                self.assertEqual([name != "idle"],
                                 [fallback for _, _, fallback in calls])
                self.assertEqual(["wall-fallback-cutover" if name != "idle"
                                  else "stuck-cutover"], dispatched)

    def test_fresh_structured_signal_routes_matching_holder_only(self):
        hit = self.fx.hit("busy screen without a wall")
        hit["wallStatus"] = ""
        signal_root = self.fx.root / "config"
        signal_dir = signal_root / "signals"
        signal_dir.mkdir(parents=True)
        home = str(self.fx.source)
        slug = self.fx.source.name.replace(".", "-") + "-" + hashlib.sha256(home.encode()).hexdigest()[:12]
        path = signal_dir / (UUID + "__" + slug + ".json")
        record = {"session_id": UUID, "CLAUDE_CONFIG_DIR": home, "claude_pid": "77",
                  "claude_pid_start_time": 900.0, "usage_observed_at": 990.0,
                  "rate_limits": {"seven_day": {"used_percentage": 100,
                                                 "resets_at": 4000.0}}}
        with patch.object(d, "CONFIG_ROOT", signal_root):
            path.write_text(json.dumps(record))
            moved, calls, _ = self.fx.resume(
                [hit], move=lambda _hit, _target, fallback_due: fallback_due)
            self.assertEqual([], moved)
            self.assertEqual([False], [fallback for _, _, fallback in calls])
            state = d.default_state()
            state["claudePanes"][hit["pane"]] = {
                "wallFallbackFirstObserved": {"sessionId": UUID, "at": 819.0}}
            moved, calls, _ = self.fx.resume([hit], state)
            self.assertEqual(1, len(moved))
            self.assertEqual([True], [fallback for _, _, fallback in calls])
            with patch.object(d.time, "time", return_value=1000.0):
                moved, _, action = self.fx.start(dict(hit, structuredWall=True))
            self.assertTrue(moved)
            self.assertEqual("wall-fallback-cutover", action.call_args.args[3])
            for changed in ({"usage_observed_at": 0}, {"claude_pid": "78"},
                            {"claude_pid_start_time": 899.0}):
                with self.subTest(changed=changed):
                    path.write_text(json.dumps({**record, **changed}))
                    moved, calls, _ = self.fx.resume([hit])
                    self.assertEqual(([], []), (moved, calls))

    def test_scanner_emits_signal_only_wall_and_remembers_visible_footer(self):
        source = str(self.fx.source)
        signal_root = self.fx.root / "config"
        signal_dir = signal_root / "signals"
        signal_dir.mkdir(parents=True)
        slug = self.fx.source.name.replace(".", "-") + "-" + hashlib.sha256(source.encode()).hexdigest()[:12]
        (signal_dir / (UUID + "__" + slug + ".json")).write_text(json.dumps({
            "session_id": UUID, "CLAUDE_CONFIG_DIR": source,
            "claude_pid": "77", "claude_pid_start_time": 900.0,
            "usage_observed_at": 990.0,
            "rate_limits": {"five_hour": {"used_percentage": 100,
                                           "resets_at": 4000.0}}}))
        pane_line = "%4313\t77\tclaude\t40\tprogram\twork\t/work\t@1\t$1\tclaude\n"
        inventory = {"77": {"start_time": 900.0, "argv": self.fx.info[0]}}
        state = d.default_state()
        with patch.object(d, "CONFIG_ROOT", signal_root), \
             patch.object(d, "run_command", side_effect=[
                 (0, pane_line, ""), (0, self.capture("idle"), ""),
                 (0, pane_line, ""), (0, "busy screen without a wall", "")]), \
             patch.object(d, "_pane_claude_info", return_value={
                 "claudePid": "77", "home": source}), \
             patch.object(d, "claude_live_uuid", return_value=("argv", UUID)), \
             patch.object(d, "refresh_forge_registry"):
            d.scan_claude_panes(state, 995.0, Mock(), lambda: inventory)
            remembered = state["claudePanes"]["%4313"]
            self.assertEqual("bypassPermissions", remembered["lastFooterPermission"])
            self.assertEqual("claude-opus-5-5", remembered["lastFooterModel"])
            self.assertEqual(995.0, remembered["lastFooterObservedAt"])
            self.assertEqual(900.0, remembered["lastFooterAgentStartedAt"])
            hits = d.scan_claude_panes(state, 1000.0, Mock(), lambda: inventory)
        self.assertEqual(1, len(hits))
        self.assertTrue(hits[0]["structuredWall"])
        self.assertEqual(UUID, hits[0]["sessionId"])


if __name__ == "__main__":
    unittest.main()
