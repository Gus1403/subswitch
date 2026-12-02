"""Regressions for the first Step 7 drill review fold."""
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "daemon"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import subswitchd as d
import test_v2_wall_fallback as fallback
import test_v2_drill_defects_0930 as drill


class DrillReviewFold1(unittest.TestCase):
    def setUp(self):
        self.fx = fallback.V2WallFallback("test_healthy_busy_pane_is_never_cut_over")
        self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)

    def signal(self, observed=990.0):
        home = str(self.fx.source)
        root = self.fx.root / "config"
        directory = root / "signals"
        directory.mkdir(parents=True, exist_ok=True)
        slug = self.fx.source.name.replace(".", "-") + "-" + hashlib.sha256(home.encode()).hexdigest()[:12]
        (directory / (fallback.UUID + "__" + slug + ".json")).write_text(json.dumps({
            "session_id": fallback.UUID, "CLAUDE_CONFIG_DIR": home,
            "claude_pid": "77", "claude_pid_start_time": 900.0,
            "usage_observed_at": observed,
            "rate_limits": {"five_hour": {"used_percentage": 100, "resets_at": 4000.0}},
        }))
        return root

    def test_hidden_footer_uses_last_observation_for_same_holder(self):
        hit = self.fx.hit(drill.CAPTURES.joinpath("dialog.txt").read_text())
        pane = hit["pane"]
        prior = {"lastFooterPermission": "bypassPermissions", "lastFooterModel": "claude-opus-5-5",
                 "lastFooterObservedAt": 940.0, "lastFooterAgentPid": "77",
                 "lastFooterAgentStartedAt": 900.0}
        state = {"claudePanes": {pane: prior}}
        moved, reservation, _ = self.fx.start(hit, state)
        self.assertTrue(moved)
        self.assertIn("--permission-mode bypassPermissions", reservation["inplaceCommand"])
        prior["lastFooterObservedAt"] = 990.0
        moved, reservation, _ = self.fx.start(hit, state)
        self.assertTrue(moved)
        self.assertIn("--permission-mode bypassPermissions", reservation["inplaceCommand"])
        prior["lastSubmittedPromptAt"] = 995.0
        moved, reservation, _ = self.fx.start(hit, state)
        self.assertTrue(moved)
        self.assertIn("--permission-mode bypassPermissions", reservation["inplaceCommand"])

    def test_launch_flag_only_when_no_footer_seen_for_holder(self):
        hit = self.fx.hit(drill.CAPTURES.joinpath("dialog.txt").read_text())
        pane = hit["pane"]
        state = {"claudePanes": {pane: {"lastFooterAgentPid": "77",
                                           "lastFooterAgentStartedAt": 900.0,
                                           "lastFooterObservedAt": 900.0}}}
        moved, _, _ = self.fx.start(hit, state)
        self.assertFalse(moved)
        self.assertEqual("source-permission-unknown", state["claudePanes"][pane]["resumeDeferredReason"])
        # 2026-11-10 (d649b7f): an argv bypass this process never confirmed in
        # a footer is no longer relaunched in default mode: the dialog is
        # closed with Esc and the next scan reads the real footer.
        for change in (("lastFooterAgentStartedAt", 899.0), ("lastFooterAgentPid", "78")):
            state["claudePanes"][pane][change[0]] = change[1]
            state["claudePanes"][pane].pop("usageDialogEsc", None)
            moved, _, action = self.fx.start(hit, state)
            self.assertFalse(moved)
            self.assertEqual("wall-usage-dialog-dismiss", action.call_args.args[3])

    def test_structured_final_authorization_refuses_active_capture(self):
        hit = self.fx.hit("busy screen without a wall")
        hit["structuredWall"] = True
        root = self.signal()
        active = "✳ Working on request…\n❯ running tool"
        state = d.default_state()
        reservation = {"attemptId": "a" * 32, "sessionId": fallback.UUID,
                       "originalPaneId": hit["pane"], "fingerprint": "wall-1"}
        def action(*_args, **kwargs):
            self.assertFalse(kwargs["expected"]["wallLatchCurrent"](active))
            return None, Mock(reason="owner refused predicates=wall-or-walled-home", capture=active)
        with patch.object(d, "CONFIG_ROOT", root), \
             patch.object(d.time, "time", return_value=1000.0), \
             patch.object(d, "_claim_claude_resume", return_value=(reservation, "")), \
             patch.object(d, "_persist_claude_replacement_reservations"), \
             patch.object(d, "_inventory_claude_process_argv", return_value=self.fx.info), \
             patch.object(d, "_claude_permission_settings_match", return_value=True), \
             patch.object(d, "_claude_source_process_still_alive", return_value=True), \
             patch.object(d, "_claude_inplace_placeholder", return_value=False), \
             patch.object(d, "_run_authorized_claude_action", side_effect=action):
            moved = d._start_claude_inplace_move(
                hit, fallback.UUID, str(self.fx.target),
                {"watcher": {"resumeMode": "enforce"}}, state, 1000.0,
                Mock(), lambda: {}, fallback=True)
        self.assertFalse(moved)
        self.assertEqual("structured-wall-but-active",
                         state["claudePanes"][hit["pane"]]["resumeDeferredReason"])

    def test_structured_wall_waits_for_fallback_budget(self):
        hit = self.fx.hit("busy screen without a wall")
        hit["wallStatus"] = ""
        state = d.default_state()
        with patch.object(d, "CONFIG_ROOT", self.signal()):
            moved, calls, state = self.fx.resume(
                [hit], state, move=lambda _hit, _target, fallback_due: fallback_due)
            self.assertEqual([], moved)
            self.assertEqual([False], [fallback for _, _, fallback in calls])
            self.assertEqual(1000.0, state["claudePanes"][hit["pane"]]["wallFallbackFirstObserved"]["at"])

    def test_signal_rejected_after_latest_identity_change(self):
        hit = self.fx.hit("busy screen without a wall")
        hit["wallStatus"] = ""
        state = d.default_state()
        state.setdefault("claudeLaneBindings", {})[str(self.fx.source)] = {
            "credentialChangedAt": 980.0, "accountIdentityChangedAt": 995.0}
        with patch.object(d, "CONFIG_ROOT", self.signal()):
            moved, calls, _ = self.fx.resume([hit], state)
        self.assertEqual(([], []), (moved, calls))

    def test_native_wait_elapsed_reset_and_scrollback_zone(self):
        current = drill.CAPTURES.joinpath("native-wait.txt").read_text()
        current = current.replace("limit resets Oct 1, 4pm\n",
                                  "limit resets Oct 1, 4pm (Europe/Berlin)\n").replace(
            "Continuing automatically at Oct 1, 4pm ·",
            "Continuing automatically at Oct 1, 4pm (Europe/Berlin) ·")
        reset = datetime(2026, 10, 1, 14, tzinfo=timezone.utc).timestamp()
        self.assertEqual(reset, d.claude_limit_reset_at(current, reset + 60))
        # An old scrollback rejection cannot lend its zone to a bare current clock.
        bare = "old rejection resets 4pm (UTC)\n" + drill.CAPTURES.joinpath(
            "native-wait.txt").read_text().replace(
            "limit resets Oct 1, 4pm", "limit resets 4pm").replace(
            "Continuing automatically at Oct 1, 4pm", "Continuing automatically at 4pm")
        self.assertIsNone(d.claude_limit_reset_at(bare, reset - 60))

    def test_signal_only_scan_records_wall_progress_and_episode_input(self):
        source = str(self.fx.source)
        pane_line = "%4313\t77\tclaude\t40\tprogram\twork\t/work\t@1\t$1\tclaude\n"
        state = d.default_state()
        state.setdefault("claudeLaneBindings", {})[source] = {"digest": "source-digest"}
        inventory = {"77": {"start_time": 900.0, "argv": self.fx.info[0]}}
        state["providers"]["claude"]["walled"][source] = {
            "session": fallback.UUID, "agentPid": "77", "agentStartedAt": 900.0,
            "observedAt": 995.0, "resetAt": 4000.0, "accountDigest": "source-digest"}
        with patch.object(d, "CONFIG_ROOT", self.signal()), \
             patch.object(d, "run_command", side_effect=[
                 (0, pane_line, ""), (0, "busy screen without a wall", "")]), \
             patch.object(d, "_pane_claude_info", return_value={"claudePid": "77", "home": source}), \
             patch.object(d, "claude_live_uuid", return_value=("argv", fallback.UUID)), \
             patch.object(d, "refresh_forge_registry"), \
             patch.object(d, "_record_claude_nudge_progress") as progress, \
             patch.object(d, "_record_claude_wall_progress") as wall_progress:
            hits = d.scan_claude_panes(state, 1000.0, Mock(), lambda: inventory)
        self.assertEqual(1, len(hits))
        self.assertTrue(hits[0]["structuredWall"])
        progress.assert_called_once()
        wall_progress.assert_called_once()
        self.assertEqual(hits[0]["fingerprint"], state["claudePanes"]["%4313"]["messageFingerprint"])
