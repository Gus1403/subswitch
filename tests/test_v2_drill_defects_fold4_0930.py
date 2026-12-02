"""Round-four regressions for hidden-footer recovery and structured resets."""
import json
import sys
import unittest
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


class DrillReviewFold4(unittest.TestCase):
    def setUp(self):
        self.fx = fallback.V2WallFallback("test_healthy_busy_pane_is_never_cut_over")
        self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)

    def proc_stat(self, start_tick):
        root = self.fx.root / "proc"
        stat = root / "77" / "stat"
        stat.parent.mkdir(parents=True, exist_ok=True)
        stat.write_text("77 (claude) " + " ".join(
            ["S", *(["0"] * 18), str(start_tick)]) + "\n")
        return root

    def test_no_footer_launch_bypass_downgrades_and_records_ledger_event(self):
        hit = self.fx.hit(drill.CAPTURES.joinpath("dialog.txt").read_text())
        for bypass_args in (("--dangerously-skip-permissions",),
                            ("--permission-mode", "bypassPermissions")):
            with self.subTest(bypass_args=bypass_args):
                self.fx.info = (["/usr/bin/claude", "--resume", fallback.UUID,
                                 "--model", "claude-opus-5-5", *bypass_args],
                                str(self.fx.source))
                state = {"claudePanes": {hit["pane"]: {"wallEpisode": {
                    "key": "episode", "pane": hit["pane"], "session": hit["session"],
                    "uuid": fallback.UUID, "sourceHome": str(self.fx.source),
                    "seenAt": 900.0}}}}
                with patch.object(d, "_wall_event") as event:
                    moved, reservation, _ = self.fx.start(hit, state)
                # 2026-11-10 (d649b7f): no downgrade any more. The dialog is
                # closed with Esc; the next scan reads the real footer.
                self.assertFalse(moved)
                self.assertNotIn("inplaceCommand", reservation)
                self.assertFalse([call for call in event.call_args_list
                                  if call.args[1] == "permission-downgraded"])
                self.assertEqual("usage-limit-dialog-dismissed",
                                 state["claudePanes"][hit["pane"]]["resumeDeferredReason"])

    def test_no_footer_non_bypass_modes_are_preserved(self):
        hit = self.fx.hit(drill.CAPTURES.joinpath("dialog.txt").read_text())
        for mode in ("acceptEdits", "plan", "default"):
            with self.subTest(mode=mode):
                self.fx.info = (["/usr/bin/claude", "--resume", fallback.UUID,
                                 "--model", "claude-opus-5-5", "--permission-mode", mode],
                                str(self.fx.source))
                state = {}
                with patch.object(d, "_wall_event") as event:
                    moved, reservation, _ = self.fx.start(hit, state)
                self.assertTrue(moved)
                self.assertIn("--permission-mode " + mode, reservation["inplaceCommand"])
                self.assertFalse([call for call in event.call_args_list
                                  if call.args[1] == "permission-downgraded"])

    def test_model_scoped_hidden_dialog_without_model_refuses_whatever_permission(self):
        # Review r5 P1: knowing the permission says nothing about the model.
        hit = self.fx.hit(drill.CAPTURES.joinpath("dialog.txt").read_text())
        hit["wallKind"] = "usage-limit-dialog-fable"
        for permission_args in (("--dangerously-skip-permissions",),
                                ("--permission-mode", "bypassPermissions"),
                                ("--permission-mode", "acceptEdits")):
            with self.subTest(permission_args=permission_args):
                self.fx.info = (["/usr/bin/claude", "--resume", fallback.UUID,
                                 *permission_args], str(self.fx.source))
                state = {}
                moved, _, _ = self.fx.start(hit, state)
                self.assertFalse(moved)
                # 2026-11-10 (d649b7f): an unconfirmed bypass gets the Esc first,
                # which also reveals the model in the footer.
                self.assertEqual(
                    "source-model-unknown" if "acceptEdits" in permission_args
                    else "usage-limit-dialog-dismissed",
                    state["claudePanes"][hit["pane"]]["resumeDeferredReason"])

    def test_scanner_records_footer_with_proc_birth_when_inventory_has_none(self):
        capture = drill.CAPTURES.joinpath("idle.txt").read_text()
        pane_line = "%4313\t77\tclaude\t40\tprogram\twork\t/work\t@1\t$1\tclaude\n"
        inventory = {"77": {"start_time": None, "argv": self.fx.info[0]}}
        state = d.default_state()
        with patch.object(d, "run_command", side_effect=[(0, pane_line, ""), (0, capture, "")]), \
             patch.object(d, "_pane_claude_info", return_value={"claudePid": "77", "home": str(self.fx.source)}), \
             patch.object(d, "claude_live_uuid", return_value=("argv", fallback.UUID)), \
             patch.object(d, "refresh_forge_registry"), \
             patch.object(d, "CLAUDE_PROC_ROOT", self.proc_stat(900)):
            d.scan_claude_panes(state, 1000.0, Mock(), lambda: inventory)
        self.assertEqual(900.0, state["claudePanes"]["%4313"]["lastFooterAgentStartedAt"])

    def test_recovery_reads_proc_birth_and_refuses_unknown_or_mismatch(self):
        hit = self.fx.hit(drill.CAPTURES.joinpath("dialog.txt").read_text())
        hit["agentStartedAt"] = None
        state = {"claudePanes": {hit["pane"]: {
            "lastFooterPermission": "manual", "lastFooterModel": "claude-opus-5-5",
            "lastFooterObservedAt": 990.0, "lastFooterAgentPid": "77",
            "lastFooterAgentStartedAt": 900.0}}}
        root = self.proc_stat(900)
        with patch.object(d, "CLAUDE_PROC_ROOT", root):
            moved, reservation, _ = self.fx.start(hit, state)
        self.assertTrue(moved)
        self.assertIn("--permission-mode manual", reservation["inplaceCommand"])
        self.proc_stat(901)
        with patch.object(d, "CLAUDE_PROC_ROOT", root):
            moved, reservation, action = self.fx.start(hit, state)
        # 2026-11-10 (d649b7f): the receipt belongs to another birth and argv
        # says bypass, so the dialog is closed with Esc instead of relaunching
        # in default mode; the manual receipt is still never borrowed.
        self.assertFalse(moved)
        self.assertEqual("wall-usage-dialog-dismiss", action.call_args.args[3])
        self.assertNotIn("inplaceCommand", reservation)
        (root / "77" / "stat").unlink()
        with patch.object(d, "CLAUDE_PROC_ROOT", root):
            moved, _, _ = self.fx.start(hit, state)
        self.assertFalse(moved)
        self.assertEqual("source-process-unknown", state["claudePanes"][hit["pane"]]["resumeDeferredReason"])
        state["claudePanes"][hit["pane"]] = {}
        with patch.object(d, "CLAUDE_PROC_ROOT", root):
            moved, _, _ = self.fx.start(hit, state)
        self.assertFalse(moved)
        self.assertEqual("source-process-unknown", state["claudePanes"][hit["pane"]]["resumeDeferredReason"])

    def test_recovery_rechecks_known_scan_birth_against_live_pid(self):
        hit = self.fx.hit(drill.CAPTURES.joinpath("dialog.txt").read_text())
        state = {"claudePanes": {hit["pane"]: {
            "lastFooterPermission": "manual", "lastFooterModel": "claude-opus-5-5",
            "lastFooterObservedAt": 990.0, "lastFooterAgentPid": "77",
            "lastFooterAgentStartedAt": 900.0}}}
        root = self.proc_stat(901)
        with patch.object(d, "CLAUDE_PROC_ROOT", root):
            moved, _, _ = self.fx.start(hit, state)
        self.assertFalse(moved)
        self.assertEqual("source-process-unknown", state["claudePanes"][hit["pane"]]["resumeDeferredReason"])
        (root / "77" / "stat").unlink()
        with patch.object(d, "CLAUDE_PROC_ROOT", root):
            moved, _, _ = self.fx.start(hit, state)
        self.assertFalse(moved)
        self.assertEqual("source-process-unknown", state["claudePanes"][hit["pane"]]["resumeDeferredReason"])

    def test_non_finite_signal_observation_time_is_ignored(self):
        # Review r5 P2: NaN passes every ordered freshness comparison.
        hit = self.fx.hit("busy screen without a wall")
        for observed in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(observed=observed):
                root = fold1.DrillReviewFold1.signal(self, observed=observed)
                with patch.object(d, "CONFIG_ROOT", root):
                    self.assertIsNone(d._claude_signal_wall(hit, 1000.0, d.default_state()))
        root = fold1.DrillReviewFold1.signal(self, observed=990.0)
        with patch.object(d, "CONFIG_ROOT", root):
            self.assertIsNotNone(d._claude_signal_wall(hit, 1000.0, d.default_state()))

    def test_downgrade_leaves_no_separate_alert_state(self):
        # Review r5 P1 race: the old side queue was overwritten by post-lock writes.
        self.assertFalse(hasattr(d, "_queue_permission_downgrade_alert"))
        self.assertFalse(hasattr(d, "_deliver_permission_downgrade_alerts"))
        self.assertNotIn("permissionDowngradeAlerts", d._wall_ledger_persist_view(d.default_state()))

    def test_structured_resets_outside_clock_window_are_ignored(self):
        root = fold1.DrillReviewFold1.signal(self, observed=990.0)
        path = next((root / "signals").glob("*.json"))
        record = json.loads(path.read_text())
        hit = self.fx.hit("busy screen without a wall")
        for reset in (1e20, -1e20, float("nan"), float("inf"), float("-inf"),
                      1000.0 - 8 * 86400 - 1, 1000.0 + 8 * 86400 + 1):
            with self.subTest(reset=reset):
                record["rate_limits"]["five_hour"]["resets_at"] = reset
                path.write_text(json.dumps(record))
                with patch.object(d, "CONFIG_ROOT", root):
                    self.assertIsNone(d._claude_signal_wall(hit, 1000.0, d.default_state()))


if __name__ == "__main__":
    unittest.main()
