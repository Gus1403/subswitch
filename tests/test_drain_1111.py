"""Outage 2026-11-10 22:30Z - 11-11 00:10Z: a spent account with ~100 sessions.

Stuck panes waited behind the idle queue, ticks took minutes, a stray draft
blocked a stuck pane, and a re-logged home stayed identity-unverified.
"""
from pathlib import Path
import json
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from contextlib import nullcontext

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "daemon"))
sys.path.insert(0, str(ROOT / "tests"))
import subswitchd as d
import test_weekly_wall_moves_1110 as weekly
import test_subswitchd_unit as unit

UUID, NOW, RULE, FOOTER = weekly.UUID, weekly.NOW, weekly.RULE, weekly.FOOTER
REAL_START = d._start_claude_inplace_move  # the harness patches it per test
STRAY = weekly.IDLE.replace("❯ \n", "❯ ›\n")  # %1378: one stray char


class Drain(weekly.ResumeHarness):
    def run_resume(self, hits, state, *, inventory_calls=None, target_ok=True,
                   move_seconds=None, pre_elapsed_seconds=0.0):
        homes = [str(self.source), str(self.target)]
        result = d.PolicyResult((), d.PolicyState(), (
            d.AccountEvaluation("1", False, .1, 100.0, True, five_hour_percent=10.0,
                                weekly_percent=100.0),
            d.AccountEvaluation("2", True, .1, 20.0, False, five_hour_percent=20.0,
                                weekly_percent=20.0)))
        calls = []
        clock = [0.0]

        def source():
            if inventory_calls is not None:
                inventory_calls.append(1)
            return {}

        def action(hit, uuid, target, *_args, **kwargs):
            calls.append((hit["pane"], bool(hit.get("proactiveWalled"))))
            if move_seconds is not None:
                clock[0] += move_seconds
            return True

        with patch.object(d, "reconcile_claude_replacement_reservations"), \
             patch.object(d, "claude_resume_uuid", side_effect=lambda hit, *_: ("argv", hit["sessionId"])), \
             patch.object(d, "_claude_permission_settings_match", return_value=target_ok), \
             patch.object(d, "_claude_automatic_replacement_home_ready", return_value=(True, "ok")), \
             patch.object(d, "_claude_resume_peer_identity", return_value=True), \
             patch.object(d, "_claude_landing_fable_headroom", return_value=(True, "ok", 80.0)), \
             patch.object(d, "_claude_handoff_capacity_refusal", return_value=None), \
             patch.object(d, "_claude_source_process_exited", return_value=False), \
             patch.object(d, "_claude_resume_history_ready", return_value=True), \
             patch.object(d, "_claude_history_transfer_preflight", return_value=True), \
             patch.object(d, "_start_claude_inplace_move", side_effect=action), \
             patch.object(d, "_authorize_claude_resume_observation", return_value=False), \
             (patch.object(d.time, "monotonic", side_effect=lambda: clock[0])
              if move_seconds is not None else nullcontext()):
            d.resume_claude_panes(
                hits, result, {"homes": homes, "watcher": {"autoResume": True,
                                                           "resumeMode": "enforce"}},
                state, NOW, True, self.log, landed_account="2",
                inventory_source=source, selection_snapshot=None,
                tick_started_at=-pre_elapsed_seconds if move_seconds is not None else None)
        return calls

    def idle(self, index, **fields):
        return self.hit(pane="%%%d" % (100 + index), proactiveWalled=True, accountId="1",
                        wallStatus="", sessionId="96131a44-1180-4b5c-a447-%012d" % index, **fields)

    def stuck(self, index):
        hit = self.hit(pane="%%%d" % (900 + index), screenCapture=weekly.NATIVE_WAIT,
                       accountId="1", sessionId="34c387cb-9654-4bb8-994e-%012d" % index)
        hit["wallStatus"] = d._claude_wall_match(weekly.NATIVE_WAIT).banner
        return hit


    def test_quiet_wall_hit_without_proactive_marker_cannot_precede_stuck(self):
        state = self.walled_state()
        quiet = self.idle(1)
        quiet["proactiveWalled"] = False
        state["claudePanes"][quiet["pane"]] = {"wallHitAt": NOW - 3600}
        stuck = self.stuck(1)
        state["claudePanes"][stuck["pane"]] = {"wallHitAt": NOW - 30}
        calls = self.run_resume([quiet, stuck], state)
        self.assertEqual([stuck["pane"], quiet["pane"]], [pane for pane, _ in calls])

    def test_unmovable_panes_cost_one_inventory_and_one_summary_line(self):
        state = self.walled_state()
        hits = [self.stuck(i) for i in range(30)]
        inventory_calls = []
        calls = self.run_resume(hits, state, inventory_calls=inventory_calls, target_ok=False)
        self.assertEqual([], calls)
        self.assertEqual(1, len(inventory_calls))
        per_pane = [line for line in self.logged()
                    if line.startswith("Claude usage-limit pane deferred:")]
        summary = [line for line in self.logged()
                   if line.startswith("Claude usage-limit panes deferred this tick: total=30")]
        self.assertEqual([], per_pane)
        self.assertEqual(1, len(summary))




class CodexNoQuota(unittest.TestCase):
    setUp = unit.SubswitchdTestCase.setUp
    home = unit.CodexControlTests.home
    write_fixture = unit.CodexControlTests.write_fixture
    run_main = unit.CodexControlTests.run_main

    def test_all_exhausted_reports_earliest_reset_and_keeps_pointer(self):
        first = self.home("codex-a", "acct-a")
        second = self.home("codex-b", "acct-b")
        now = d.time.time()
        reset_first, reset_second = now + 7200, now + 3600
        self.write_fixture([first, second], first, usages={str(first): 100.0,
                                                            str(second): 100.0},
                           exhausted={str(first): {"observedAt": now, "reason": "usage-limit",
                                                   "resetAt": reset_first},
                                      str(second): {"observedAt": now, "reason": "usage-limit",
                                                    "resetAt": reset_second}})
        code, stdout, _ = self.run_main("codex-home")
        self.assertEqual(1, code)
        self.assertEqual({"status": "refused", "reason": "no-quota",
                          "nextResetAt": reset_second, "nextResetHome": str(second),
                          "cause": "quota", "loginDeadHomes": []},
                         json.loads(stdout))
        self.assertEqual(str(first) + "\n", (self.config_root / "codex-current").read_text())

    def test_dead_login_precedes_stale_exhaustion(self):
        home = self.home("codex-a", "acct-a")
        now = d.time.time()
        state = self.write_fixture([home], home, exhausted={str(home): {
            "observedAt": now - 50 * 86400, "reason": "usage-limit",
            "resetAt": now - 47 * 86400}})
        state["providers"]["codex"]["auth_dead_accounts"] = {"codex": {str(home): True}}
        d.atomic_write(self.config_root / "state.json", json.dumps(state))
        code, stdout, _ = self.run_main("codex-home", "--check", str(home))
        self.assertEqual(0, code)
        self.assertEqual({"admissible": False, "reason": "login-dead", "resetAt": None},
                         json.loads(stdout))
        code, stdout, _ = self.run_main("codex-home")
        self.assertEqual((1, {"status": "refused", "reason": "no-quota",
                              "nextResetAt": None, "nextResetHome": None,
                              "cause": "login-dead",
                              "loginDeadHomes": [str(home)]}),
                         (code, json.loads(stdout)))

    def test_dead_login_and_quota_exhaustion_reports_both_causes(self):
        dead = self.home("codex-a", "acct-a")
        spent = self.home("codex-b", "acct-b")
        now = d.time.time()
        reset_at = now + 3600
        state = self.write_fixture(
            [dead, spent], dead,
            usages={str(spent): 100.0},
            exhausted={str(spent): {"observedAt": now, "reason": "usage-limit",
                                    "resetAt": reset_at}},
        )
        state["providers"]["codex"]["auth_dead_accounts"] = {"codex": {str(dead): True}}
        d.atomic_write(self.config_root / "state.json", json.dumps(state))
        code, stdout, _ = self.run_main("codex-home")
        self.assertEqual((1, {"status": "refused", "reason": "no-quota",
                              "nextResetAt": reset_at, "nextResetHome": str(spent),
                              "cause": "mixed", "loginDeadHomes": [str(dead)]}),
                         (code, json.loads(stdout)))


class StuckDraft(weekly.ResumeHarness):
    def setUp(self):
        super().setUp()
        from tests.fixture_claude_launcher import assume_claude_launcher
        assume_claude_launcher(self, d)

    def test_one_line_draft_only_counts_for_a_rejected_turn(self):
        rejected = {"transcriptRejection": {"at": NOW - 60}}
        self.assertTrue(d._claude_stuck_draft(rejected, STRAY))
        self.assertFalse(d._claude_stuck_draft({}, STRAY))  # not stuck: never
        self.assertFalse(d._claude_stuck_draft(rejected, weekly.IDLE))  # no draft

    def test_stuck_pane_with_stray_draft_moves_and_keeps_it(self):
        state = self.walled_state()
        hit = self.hit(screenCapture=STRAY, accountId="1", wallStatus="structured usage limit",
                       transcriptRejection={"at": NOW - 60})
        moved, calls = self.resume([hit], state)
        self.assertEqual([("%2457", str(self.target), True)], calls)
        self.assertTrue(self.started[0]["wallPendingTurn"])
        reservation = {"attemptId": "7" * 32, "sessionId": UUID,
                       "originalPaneId": "%2457", "fingerprint": "account-wall"}
        info = (["/usr/bin/claude", "--resume", UUID, "--model", "claude-opus-5-5",
                 "--permission-mode", "bypassPermissions"], str(self.source))
        kinds = []
        with patch.object(d, "_claim_claude_resume", return_value=(reservation, "")), \
             patch.object(d, "_persist_claude_replacement_reservations"), \
             patch.object(d, "_run_authorized_claude_action",
                          side_effect=lambda argv, pane, wall, kind, **_: (
                              kinds.append(kind) or ((0, "", ""), Mock(reason="")))), \
             patch.object(d, "_finish_claude_inplace_move", return_value=True), \
             patch.object(d, "_claude_source_process_exited", return_value=True), \
             patch.object(d, "_live_claude_processes_with_uuid", return_value=[]), \
             patch.object(d, "_inventory_claude_process_argv", return_value=info):
            self.assertTrue(REAL_START(
                dict(self.started[0]), UUID, str(self.target), {}, state, NOW,
                self.log, lambda: {}))
        self.assertEqual(["stuck-cutover"], kinds)
        self.assertEqual("›", reservation["inplaceDraft"])
        self.assertIn("Continue the pending or failed turn", reservation["handoffMessage"])
        self.assertNotIn("bare-prompt", d.CLAUDE_ACTION_REQUIRED_PREDICATES["stuck-cutover"])
        self.assertIn("editor-exact", d.CLAUDE_ACTION_REQUIRED_PREDICATES["stuck-cutover"])

    def test_pane_that_is_not_stuck_with_a_draft_is_not_moved(self):
        state = self.walled_state()
        hit = self.hit(screenCapture=STRAY, accountId="1", wallStatus="structured usage limit")
        moved, calls = self.resume([hit], state)
        self.assertEqual([], calls)


class Clock:
    boot_id = "boot"
    process_clock_id = "proc"

    def __init__(self, at):
        self.at = at

    def now_wall(self):
        return self.at

    def now_mono(self):
        return self.at


class IdentityAfterRelogin(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(patch.object(d, "CONFIG_ROOT", self.root))
        self.enterContext(patch.object(d, "STATE_PATH", self.root / "state.json"))

    def test_new_access_token_gets_its_read_despite_the_slot_interval(self):
        state, key, t0 = d.default_state(), d._provider_key("claude", "1"), 1_800_000_000.0
        d.provider_call(state, key, "direct", t0, {}, Mock(), lambda: "ok",
                        clock=Clock(t0), credential_digest="old-token")
        state["probeLedger"]["claude"]["1"].update(
            source="direct", direct_reason="success", observed_at=t0, last_usage_probe_at=t0,
            windows=[{"name": "fivehour", "used_percent": 10.0, "kind": "five_hour",
                      "resets_at": t0 + 3600}])
        d.atomic_write(d.STATE_PATH, json.dumps(state))
        same = d.provider_call(state, key, "direct", t0 + 60, {}, Mock(), lambda: "ok",
                               clock=Clock(t0 + 60), credential_digest="old-token")
        self.assertEqual((False, "interval"), (same.attempted, same.reason))
        relogged = d.provider_call(state, key, "direct", t0 + 61, {}, Mock(), lambda: "ok",
                                   clock=Clock(t0 + 61), credential_digest="new-token")
        self.assertTrue(relogged.attempted)

    def test_login_dead_resolves_by_home_or_by_its_account_digest(self):
        home = str(self.root / "claude-5")
        state = d.default_state()
        state["claudeLaneBindings"] = {home: {"digest": "a" * 64}}
        self.assertFalse(d._claude_home_login_dead(state, home))
        state["incidents"][d.incident_id("claude", "a" * 64, "token-refresh-login")] = {
            "status": "open"}
        self.assertTrue(d._claude_home_login_dead(state, home))
        state["claudeLaneBindings"][home]["digest"] = "b" * 64  # re-logged elsewhere
        self.assertFalse(d._claude_home_login_dead(state, home))



STUCK_4054 = (ROOT / "tests" / "fixtures" / "weekly-wall-1110" / "stuck-draft-4054.txt").read_text()


class StuckDraftReplay4054(weekly.ResumeHarness):
    """Drill %4054: structured weekly wall, Esc, and a one-character draft."""

    def setUp(self):
        super().setUp()
        from tests.fixture_claude_launcher import assume_claude_launcher
        assume_claude_launcher(self, d)


    def test_first_tick_dispatches_through_stuck_cutover_and_restores_the_draft(self):
        self.assertIsNone(d._claude_wall_match(STUCK_4054))  # the 00:38:02 grammar miss
        state = self.walled_state()
        hit = self.hit(screenCapture=STUCK_4054, accountId="1", structuredWall=True,
                       wallStatus="structured usage limit: seven_day", wallKind="usage",
                       transcriptRejection={"at": NOW - 60})
        signal = ("seven_day", weekly.RESET, NOW - 60)
        with patch.object(d, "_claude_signal_wall", return_value=signal), \
             patch.object(d, "_claude_signal_progress_after", return_value=False):
            moved, calls = self.resume([hit], state)
        self.assertEqual([("%2457", str(self.target), True)], calls)  # first tick
        move = self.started[0]
        self.assertTrue(move["wallPendingTurn"])
        self.assertEqual(weekly.RESET, move["usageWallResetAt"])
        self.assertFalse(any("stuck pane not moved" in line for line in self.logged()))
        reservation = {"attemptId": "5" * 32, "sessionId": UUID,
                       "originalPaneId": "%2457", "fingerprint": "signal"}
        info = (["/usr/bin/claude", "--resume", UUID, "--model", "claude-opus-5-5",
                 "--permission-mode", "bypassPermissions"], str(self.source))
        kinds = []
        with patch.object(d, "_claim_claude_resume", return_value=(reservation, "")), \
             patch.object(d, "_persist_claude_replacement_reservations"), \
             patch.object(d, "_run_authorized_claude_action",
                          side_effect=lambda argv, pane, wall, kind, **_: (
                              kinds.append(kind) or ((0, "", ""), Mock(reason="")))), \
             patch.object(d, "_finish_claude_inplace_move", return_value=True), \
             patch.object(d, "_claude_source_process_exited", return_value=True), \
             patch.object(d, "_live_claude_processes_with_uuid", return_value=[]), \
             patch.object(d, "_inventory_claude_process_argv", return_value=info):
            self.assertTrue(REAL_START(dict(move), UUID, str(self.target), {}, state,
                                       NOW, self.log, lambda: {}))
        self.assertEqual(["stuck-cutover"], kinds)
        self.assertEqual("test_csv", reservation["inplaceDraft"])
        self.assertIn("--permission-mode bypassPermissions", reservation["inplaceCommand"])
        self.assertIn("Continue the pending or failed turn", reservation["handoffMessage"])

    def test_draft_is_typed_back_even_after_a_long_handoff_answer(self):
        reservation = {"status": "inplace-draft-pending", "inplaceDraft": "test_csv",
                       "originalPaneId": "%9", "sessionId": UUID, "targetHome": str(self.target),
                       "completedAt": NOW - 600,  # the old window gave up after 180 s
                       "inplaceSourceHit": self.hit(), "replacementPanePid": "123",
                       "replacementAgentPid": "456", "replacementAgentStartedAt": 1.0}
        typed = []

        def action(argv, pane, wall, kind, **_kwargs):
            typed.append((kind, argv[-1]))
            return (0, "", ""), Mock(reason="")

        busy = lambda *_args, **_kwargs: (None, Mock(reason="owner refused state=busy"))
        with patch.object(d, "run_command", return_value=(0, "%9\t123\t0\n", "")), \
             patch.object(d, "_persist_claude_replacement_reservations"), \
             patch.object(d.time, "time", return_value=NOW), \
             patch.object(d, "_run_authorized_claude_action", side_effect=busy):
            # Ten minutes after the handoff the session is still answering it.
            self.assertFalse(d._finish_claude_inplace_move(reservation, {}, self.log, lambda: {}))
        self.assertEqual("inplace-draft-pending", reservation["status"])  # not given up
        reservation.pop("inplaceDraftStatus", None)
        with patch.object(d, "run_command", return_value=(0, "%9\t123\t0\n", "")), \
             patch.object(d, "_persist_claude_replacement_reservations"), \
             patch.object(d.time, "time", return_value=NOW), \
             patch.object(d, "_run_authorized_claude_action", side_effect=action):
            self.assertTrue(d._finish_claude_inplace_move(reservation, {}, self.log, lambda: {}))
        self.assertEqual([("handoff", "test_csv")], typed)  # typed, never submitted
        self.assertEqual("inplace-completed", reservation["status"])

    def test_a_950_second_old_read_is_fresh_for_targets(self):
        # Freshness = directMinIntervalSeconds (900) + 300 = 1200 s; a read is due at
        # 900 s, so a target's read is never stale when the next one is allowed.
        snap = d.ProviderSnapshot("claude", "2", (d.AccountSnapshot("2", (
            d.Window("fivehour", 10.0, d.WindowKind.FIVE_HOUR, NOW + 3600),
            d.Window("sevenday", 20.0, d.WindowKind.WEEKLY, weekly.RESET)),
            observed_at=NOW - 950),))
        account = d.claude_account_state(d.default_state(), snap,
                                         {"homes": [str(self.source), str(self.target)]},
                                         str(self.target), NOW)
        self.assertEqual((True, "api"), (account.usable, account.evidence))
        self.assertEqual(1200.0, d.observation_freshness_seconds({}, "claude"))


if __name__ == "__main__":
    unittest.main()
