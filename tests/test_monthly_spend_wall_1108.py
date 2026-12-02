"""Monthly-spend wall (live 2026-11-08): banner, spend dialog and promo native wait.

Fixtures are real tmux captures: the banner after Esc, the banner under the
open spend dialog, and the native wait footer carrying promotional clauses.
"""

import re
from pathlib import Path
from unittest.mock import patch

from tests.test_subswitchd_unit import SubswitchdTestCase


FIXTURES = Path(__file__).parent / "fixtures"
BANNER = FIXTURES / "claude-monthly-spend-wall-1108.txt"
DIALOG = FIXTURES / "claude-monthly-spend-dialog-1108.txt"
WRAPPED_DIALOG = FIXTURES / "claude-monthly-spend-wrap-1119.txt"
PROMO_WAIT = FIXTURES / "claude-native-wait-promo-1108.txt"
WALL = ("You've hit your monthly spend limit · your weekly limit resets "
        "Nov 11, 2pm (Europe/Berlin)")
UUID = "123e4567-1da0-42d0-8063-2c07db355a8d"
PANE_PID = "3100"
CLAUDE_PID = "3101"
HOME = "/home/fixture/.claude"
RESET_AT = 1794402000.0  # Nov 11, 2pm Europe/Berlin
NOW = RESET_AT - 3 * 86400


class MonthlySpendWallTests(SubswitchdTestCase):
    def _read(self, path):
        return path.read_text(encoding="utf-8")

    def _banner_row(self, capture):
        return re.search(r"^.*monthly spend limit.*$", capture, re.M).group(0)

    def _inventory(self):
        return {
            PANE_PID: {"parent": "1", "argv": ["zsh"], "executable": "zsh"},
            CLAUDE_PID: {
                "parent": PANE_PID,
                "argv": ["/usr/bin/claude", "--model", "claude-opus-5-5",
                         "--permission-mode", "bypassPermissions", "--resume", UUID],
                "executable": "claude",
                "environment": ["CLAUDE_CONFIG_DIR=" + HOME],
                "start_time": 1234.0,
            },
        }

    def test_banner_alone_is_the_current_weekly_wall_with_its_reset(self):
        capture = self._read(BANNER)
        match = self.daemon._claude_wall_match(capture)
        self.assertIsNotNone(match)
        self.assertEqual((WALL, "usage"), (match.banner, match.kind))
        self.assertTrue(self.daemon._claude_tui_status_walk(capture.splitlines()).wall_is_current)
        # 2pm Europe/Berlin on Nov 11 is 13:00Z.
        self.assertEqual(RESET_AT, self.daemon._claude_post_reset_at(match, NOW))
        self.assertTrue(self.daemon.is_usage_limit_line(self._banner_row(capture)))

    def test_banner_under_the_spend_dialog_stays_the_current_wall(self):
        capture = self._read(DIALOG)
        lines = capture.splitlines()
        self.assertIsNotNone(self.daemon._claude_monthly_spend_dialog_start(lines))
        match = self.daemon._claude_wall_match(capture)
        self.assertIsNotNone(match)
        self.assertEqual(WALL, match.banner)
        self.assertTrue(self.daemon._claude_tui_status_walk(lines).wall_is_current)

    def test_wrapped_spend_dialog_is_a_current_wall_and_allows_only_esc(self):
        # Synthetic narrow-pane dialog; the amount and banner both wrap.
        capture = self._read(WRAPPED_DIALOG)
        self.assertIsNotNone(self.daemon._claude_monthly_spend_dialog_start(capture.splitlines()))
        match = self.daemon._claude_wall_match(capture)
        self.assertIsNotNone(match)
        self.assertEqual("You've hit your monthly spend limit · your weekly limit resets "
                         "Nov 25, 2pm (Europe/Berlin)", match.banner)
        esc = self._authorize("wall-spend-dialog-dismiss", capture,
                              {"modalState": "monthly-spend-dialog"})
        self.assertTrue(esc.authorized, esc.reason)
        self.assertFalse(self._authorize("nudge-submit", capture,
                                         {"ownedDraft": "x"}, match.banner).authorized)
        unknown = capture.replace("  $40", "  $40\n  Unknown option")
        self.assertIsNone(self.daemon._claude_monthly_spend_dialog_start(unknown.splitlines()))
        other_amount = capture.replace("  $40", "  $1,234.50")
        self.assertIsNotNone(self.daemon._claude_monthly_spend_dialog_start(
            other_amount.splitlines()))
        wait_row = next(row for row in capture.splitlines()
                        if "Wait for limit to reset" in row)
        misplaced_amount = capture.replace("  $3.95\n", "").replace(
            wait_row, wait_row + "\n  $3.95")
        self.assertIsNone(self.daemon._claude_monthly_spend_dialog_start(
            misplaced_amount.splitlines()))

    def test_spend_dialog_is_never_the_numbered_usage_limit_dialog(self):
        capture = self._read(DIALOG)
        self.assertIsNone(self.daemon._claude_usage_limit_dialog_match(capture))
        self.assertEqual({}, self.daemon.claude_usage_limit_dialog_options(capture))

    def test_spend_dialog_has_its_own_modal_state_token_and_esc_only_policy(self):
        capture = self._read(DIALOG)
        readiness = self.daemon.ClaudeResumeReadiness(
            prompt_present=False, bare_prompt=False, spinner_absent=True,
            background_pending=False, expected_wall_current=True,
            pane_pid_pinned=True, agent_pid_pinned=True, agent_start_pinned=True,
            no_direct_children=True, target_home_exact=True,
            uuid_holder_in_pane_tree=True, pane_alive=True,
        )
        self.assertEqual("monthly-spend-dialog",
                         self.daemon._claude_action_modal_state(capture, readiness))
        token = self.daemon._claude_action_modal_token(capture, "monthly-spend-dialog")
        self.assertEqual("Enter to confirm · Esc to cancel", token[-1].strip())
        self.assertEqual(frozenset(("identity", "expected-modal")),
                         self.daemon.CLAUDE_ACTION_REQUIRED_PREDICATES["wall-spend-dialog-dismiss"])

    def test_incomplete_or_non_final_dialog_is_not_chrome(self):
        capture = self._read(DIALOG)
        incomplete = capture.replace("   Enter to confirm · Esc to cancel", "")
        self.assertIsNone(self.daemon._claude_monthly_spend_dialog_start(incomplete.splitlines()))
        self.assertIsNone(self.daemon._claude_wall_match(incomplete))
        trailing = capture.rstrip("\n") + "\n\n● Later assistant text after the dialog closed.\n"
        self.assertIsNone(self.daemon._claude_monthly_spend_dialog_start(trailing.splitlines()))

    def test_quoted_prose_and_answered_history_are_not_current(self):
        capture = self._read(BANNER)
        row = self._banner_row(capture)
        prose = capture.replace(row, "● The banner said: " + WALL)
        quoted = capture.replace(row, '    "' + WALL + '"')
        history = capture.replace(row, row + "\n\n❯ continúa\n\n● Listo, seguí con la prueba.\n")
        for sample in (prose, quoted, history):
            self.assertIsNone(self.daemon._claude_wall_match(sample))
            self.assertFalse(self.daemon._claude_tui_status_walk(sample.splitlines()).wall_is_current)

    def test_scan_emits_a_usage_wall_hit_for_the_dialog_capture(self):
        capture = self._read(DIALOG)
        pane_line = f"%210\t{PANE_PID}\tclaude\t42\tprog-llamadas\twork\t/work\t@1\t$1\tclaude\n"
        with patch.object(self.daemon, "run_command",
                          side_effect=[(0, pane_line, ""), (0, capture, "")]), \
                patch.object(self.daemon, "refresh_forge_registry"):
            hits = self.daemon.scan_claude_panes(
                self.daemon.default_state(), NOW, self.log,
                inventory_source=self._inventory, config={"homes": [HOME]},
            )
        self.assertEqual(1, len(hits))
        self.assertEqual(("%210", UUID, "usage"),
                         (hits[0]["pane"], hits[0]["sessionId"], hits[0]["wallKind"]))
        self.assertEqual(WALL, hits[0]["wallStatus"])

    def test_mover_dismisses_the_dialog_with_esc_and_moves_in_the_same_tick(self):
        capture = self._read(DIALOG)
        hit = {
            "pane": "%210", "pid": PANE_PID, "claudePid": CLAUDE_PID,
            "agentStartedAt": 1234.0, "home": HOME, "cwd": "/work",
            "screenCapture": capture, "wallStatus": WALL, "session": "prog-llamadas",
        }
        calls = []

        def authorized(arguments, pane, wall, kind, *, expected, inventory_source, **_):
            calls.append((tuple(arguments), pane, wall, kind, expected.get("modalState")))
            return (0, "", ""), None

        state = self.daemon.default_state()
        original = self.daemon._start_claude_inplace_move
        resumed = []

        def move_after_esc(*args, **kwargs):
            resumed.append(args[0])
            return original(*args, **kwargs) if len(resumed) == 1 else True

        with patch.object(self.daemon, "_run_authorized_claude_action", side_effect=authorized), \
                patch.object(self.daemon, "_start_claude_inplace_move", side_effect=move_after_esc), \
                patch.object(self.daemon, "run_command", return_value=(0, self._read(BANNER), "")), \
                patch.object(self.daemon.time, "sleep"):
            moved = self.daemon._start_claude_inplace_move(
                hit, UUID, "/home/fixture/.claude-5", {}, state, NOW, self.log,
                self._inventory,
            )
        self.assertTrue(moved)
        self.assertEqual(2, len(resumed))
        self.assertTrue(resumed[1]["wallPendingTurn"])
        self.assertTrue(resumed[1]["usageDialogEscaped"])
        self.assertEqual(WALL, resumed[1]["wallStatus"])
        self.assertFalse(resumed[1]["proactiveWalled"])
        self.assertEqual([(tuple(self.daemon.tmux_argv_send_key("%210", "Escape")), "%210", None,
                           "wall-spend-dialog-dismiss", "monthly-spend-dialog")], calls)
        self.assertEqual(1, state["operationalCounters"]["monthly_spend_dialog_dismissed"])

    def test_mover_refuses_when_the_dialog_changed_before_esc(self):
        capture = self._read(DIALOG)
        hit = {
            "pane": "%210", "pid": PANE_PID, "claudePid": CLAUDE_PID,
            "agentStartedAt": 1234.0, "home": HOME, "cwd": "/work",
            "screenCapture": capture, "wallStatus": WALL, "session": "prog-llamadas",
        }
        refused = self.daemon.ClaudeActionAuthorization(
            False, 0.0, "wall-spend-dialog-dismiss", "unknown-modal",
            "owner refused state=unknown-modal predicates=expected-modal", None,
        )
        state = self.daemon.default_state()
        with patch.object(self.daemon, "_run_authorized_claude_action",
                          return_value=(None, refused)):
            moved = self.daemon._start_claude_inplace_move(
                hit, UUID, "/home/fixture/.claude-5", {}, state, NOW, self.log,
                self._inventory,
            )
        self.assertFalse(moved)
        self.assertNotIn("monthly_spend_dialog_dismissed", state.get("operationalCounters") or {})

    def test_native_wait_with_promotional_clauses_is_recognized(self):
        capture = self._read(PROMO_WAIT)
        self.assertTrue(self.daemon._claude_usage_limit_waiting(capture))
        match = self.daemon._claude_native_wait_match(capture)
        self.assertIsNotNone(match)
        self.assertEqual("usage", match.kind)

    def _authorize(self, kind, capture, extra=None, wall=None):
        meta = "%210\t" + PANE_PID + "\tclaude\t100\t0\n"

        def run(args, timeout=10, **_):
            if "capture-pane" not in args and "-p" in args:
                return (0, meta, "")
            return (0, capture, "")

        expected = {"paneId": "%210", "panePid": PANE_PID, "agentPid": CLAUDE_PID,
                    "agentStartedAt": 1234.0, "home": HOME, "sessionId": UUID}
        expected.update(extra or {})
        with patch.object(self.daemon, "run_command", side_effect=run):
            return self.daemon._authorize_claude_action(
                "%210", wall, kind, expected=expected, inventory_source=self._inventory)

    def test_real_owner_allows_only_esc_while_the_spend_dialog_is_up(self):
        capture = self._read(DIALOG)
        esc = self._authorize("wall-spend-dialog-dismiss", capture,
                              {"modalState": "monthly-spend-dialog"})
        self.assertTrue(esc.authorized, esc.reason)
        self.assertEqual("monthly-spend-dialog", esc.modal_state)
        for kind, extra, wall in (
            ("usage-limit-dialog", {"modalState": "usage-limit-dialog"}, WALL),
            ("nudge", {}, WALL), ("nudge-submit", {"ownedDraft": "x"}, WALL),
            ("handoff", {}, None), ("handoff-submit", {"ownedDraft": "x"}, None),
            ("same-pid-nudge-cancel-wait", {}, None),
            ("native-wait-independent-cancel", {}, None),
            ("modal-workspace-trust", {"modalState": "workspace-trust"}, None),
            ("create", {}, None), ("original-kill", {}, None),
        ):
            self.assertFalse(self._authorize(kind, capture, extra, wall).authorized, kind)
        # The same Esc kind is refused once the dialog is gone.
        plain = self._authorize("wall-spend-dialog-dismiss", self._read(BANNER),
                                {"modalState": "monthly-spend-dialog"})
        self.assertFalse(plain.authorized)

    def test_banner_text_outside_a_result_row_is_not_a_wall(self):
        capture = self._read(BANNER)
        row = self._banner_row(capture)
        for replacement in ("  " + WALL, "    " + WALL, "```\n" + WALL + "\n```"):
            sample = capture.replace(row, replacement)
            self.assertIsNone(self.daemon._claude_wall_match(sample), replacement[:12])

    def test_example_config_list_keeps_the_monthly_spend_wall(self):
        import json
        example = json.loads((Path(__file__).parent.parent / "config.example.json").read_text())
        signatures = example["watcher"]["claudeWallSignatures"]
        self.assertIn(self.daemon.DEFAULT_CLAUDE_WALL_SIGNATURES[4], signatures)
        self.assertIsNotNone(self.daemon._claude_wall_match(self._read(DIALOG), signatures))

    def _dialog_hit(self):
        return {
            "pane": "%210", "pid": PANE_PID, "claudePid": CLAUDE_PID,
            "agentStartedAt": 1234.0, "home": HOME, "cwd": "/work",
            "screenCapture": self._read(DIALOG), "wallStatus": WALL, "session": "prog-llamadas",
        }

    def test_dismissal_marks_the_hit_handled_and_stops_after_three_esc(self):
        state = self.daemon.default_state()
        sends = []
        with patch.object(self.daemon, "_run_authorized_claude_action",
                          side_effect=lambda *a, **k: (sends.append(a[3]) or ((0, "", ""), None))), \
                patch.object(self.daemon, "run_command",
                             return_value=(0, self._read(DIALOG), "")), \
                patch.object(self.daemon.time, "sleep"):
            for tick in range(5):
                hit = self._dialog_hit()
                self.assertFalse(self.daemon._start_claude_inplace_move(
                    hit, UUID, "/home/fixture/.claude-5", {}, state, NOW + tick * 60, self.log,
                    self._inventory))
                self.assertTrue(hit["spendDialogHandled"])
        self.assertEqual(["wall-spend-dialog-dismiss"] * 3, sends)
        counters = state["operationalCounters"]
        self.assertEqual((3, 1), (counters["monthly_spend_dialog_dismissed"],
                                  counters["monthly_spend_dialog_stuck"]))

    def test_promotional_countdown_is_not_part_of_the_wait_identity(self):
        capture = self._read(PROMO_WAIT)
        banner = self.daemon._claude_native_wait_match(capture).banner
        self.assertTrue(banner.endswith("/usage-credits to continue now"), banner)
        tomorrow = capture.replace("14 days left", "13 days left")
        self.assertEqual(banner, self.daemon._claude_native_wait_match(tomorrow).banner)
