"""Review-fold regressions for account-scoped Claude walls and escalation."""

import json
import inspect
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import patch

from tests.test_subswitchd_unit import SubswitchdTestCase


UUID = "123e4567-e89b-42d3-a456-426614174000"
DIGEST = "a" * 64
OTHER_DIGEST = "b" * 64


class ReviewFold0925Tests(SubswitchdTestCase):
    def latch_state(self, kind="fable"):
        d = self.d
        home = str(Path(self.tempdir.name) / "claude")
        state = d.default_state()
        state["claudeLaneBindings"] = {home: {"digest": DIGEST}}
        state["providers"]["claude"]["walled"][home] = {
            "accountId": "1", "accountDigest": DIGEST, "observedAt": 1000.0,
            "wallKind": kind, "reason": "provider-wall", "fingerprint": "wall",
        }
        state["providers"]["claude"]["exhausted"]["1"] = {"reason": "provider-wall"}
        return home, state, state["providers"]["claude"]["walled"][home]

    def write_answer(self, model):
        path = Path(self.tempdir.name) / "answer.jsonl"
        path.write_text(json.dumps({
            "type": "assistant", "sessionId": UUID,
            "timestamp": "1970-01-01T00:16:50Z",
            "message": {"role": "assistant", "model": model, "id": "msg_answer",
                        "content": [{"type": "text", "text": "Done."}]},
        }) + "\n")
        return str(path)

    def test_b1_fable_wall_requires_fable_answer(self):
        home, state, latch = self.latch_state()
        state["claudePanes"]["%1"] = {"boundHome": home, "sessionId": UUID,
                                       "jsonlPath": self.write_answer("claude-opus-5-5")}
        self.assertFalse(self.d._claude_latch_has_later_home_answer(state, home, latch, 1020.0))
        state["claudePanes"]["%1"]["jsonlPath"] = self.write_answer("claude-fable-5-1")
        self.assertTrue(self.d._claude_latch_has_later_home_answer(state, home, latch, 1020.0))
        latch["wallKind"] = "weekly"
        state["claudePanes"]["%1"]["jsonlPath"] = self.write_answer("claude-opus-5-5")
        self.assertTrue(self.d._claude_latch_has_later_home_answer(state, home, latch, 1020.0))
        latch["wallKind"] = "fable"
        path = Path(self.tempdir.name) / "answer.jsonl"
        rows = []
        for timestamp, model, message_id in (
            ("1970-01-01T00:16:50Z", "claude-fable-5-1", "msg_fable"),
            ("1970-01-01T00:16:51Z", "claude-opus-5-5", "msg_opus"),
        ):
            rows.append({"type": "assistant", "sessionId": UUID, "timestamp": timestamp,
                         "message": {"role": "assistant", "model": model, "id": message_id,
                                     "content": [{"type": "text", "text": "Done."}]}})
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))
        self.assertTrue(self.d._claude_latch_has_later_home_answer(state, home, latch, 1020.0))

    def test_b2_missing_or_different_binding_cannot_clear_latch(self):
        home, state, latch = self.latch_state("weekly")
        state["claudePanes"]["%1"] = {"boundHome": home, "sessionId": UUID,
                                       "jsonlPath": self.write_answer("claude-opus-5-5")}
        snapshot = self.d.ProviderSnapshot("claude", "1", (self.d.AccountSnapshot("1"),))
        for binding in ({}, {"digest": OTHER_DIGEST}):
            state["claudeLaneBindings"][home] = binding
            self.d._reconcile_claude_wall_latches(snapshot, state, 1020.0,
                                                   self.log, config={"homes": [home]})
            self.assertIn(home, state["providers"]["claude"]["walled"])
        state["claudeLaneBindings"][home] = {"digest": DIGEST}
        state["claudePanes"]["%1"]["accountDigest"] = OTHER_DIGEST
        self.assertFalse(self.d._claude_latch_has_later_home_answer(state, home,
            state["providers"]["claude"]["walled"][home], 1020.0))

    def test_b3_usage_checks_only_matching_window_and_fable_floor(self):
        home, state, latch = self.latch_state("weekly")
        def account(five=99.0, weekly=2.0, fable=99.0, at=1010.0, started=1009.0):
            d = self.d
            return d.AccountSnapshot("1", (
                d.Window("fiveHour", five, d.WindowKind.FIVE_HOUR, 2000.0),
                d.Window("sevenDay", weekly, d.WindowKind.WEEKLY, 3000.0),
                d.Window("scoped:Fable", fable, d.WindowKind.WEEKLY, 3000.0),
            ), observed_at=at, probe_succeeded_at=at, probe_started_at=started,
                credential_usable=True, valid_observation=True)
        prove = self.d._claude_latch_has_verified_usage_headroom
        config = {"homes": [home], "fableReserveFloorPct": 20}
        self.assertTrue(prove(state, home, latch, account(), 1020.0, config))
        self.assertFalse(prove(state, home, latch, account(started=999.0), 1020.0, config))
        latch["wallKind"] = "session"
        self.assertFalse(prove(state, home, latch, account(), 1020.0, config))
        self.assertTrue(prove(state, home, latch, account(five=2.0, weekly=99.0), 1020.0, config))
        latch["wallKind"] = "fable"
        self.assertFalse(prove(state, home, latch, account(five=2.0, fable=85.0), 1020.0, config))
        self.assertTrue(prove(state, home, latch, account(five=99.0, weekly=99.0, fable=70.0), 1020.0, config))
        self.assertFalse(prove(state, home, latch, account(fable=70.0, at=999.0), 1020.0, config))

    def test_a1_departed_pane_keeps_incident_while_latch_exists(self):
        home, state, _ = self.latch_state("weekly")
        iid = self.d.incident_id("claude", home, "walled-account")
        state["incidents"][iid] = {"provider": "claude", "subject": home,
                                   "kind": "walled-account", "status": "open",
                                   "resetAt": 2000.0}
        state["claudePaneScan"] = {"listed": True, "panes": []}
        self.d.evaluate_wall_incidents(state, [], [], 1100.0, self.log, False)
        self.assertEqual("open", state["incidents"][iid]["status"])
        state["providers"]["claude"]["walled"].pop(home)
        self.d.evaluate_wall_incidents(state, [], [], 1101.0, self.log, False)
        self.assertEqual("resolved", state["incidents"][iid]["status"])

    def test_a2_prior_process_sighting_is_not_new_process_first_observation(self):
        d = self.d
        now = d.iso_epoch("2026-09-25T16:10:00Z")
        state = d.default_state()
        state["claudePanes"]["%old"] = {
            "wallSessionId": UUID, "wallStatus": "You've hit your weekly limit · resets Sep 28, 10am (Europe/Berlin)",
            "wallHitAt": now - 43.0, "wallAgentPid": "55", "wallAgentStartedAt": 4.0,
        }
        listing = "%9\t77\tclaude\t100\tforge\twork\t/work\t@1\t$1\tclaude\n"
        capture = ("  ⎿  You've hit your weekly limit · resets Sep 28, 10am (Europe/Berlin)\n"
                   "     /usage-credits to finish what you're working on.\n"
                   "────────────────────────────────────────────────────────────────────────────────\n"
                   "❯\n────────────────────────────────────────────────────────────────────────────────\n"
                   "  Opus 5.5 | ctx: 1k/1000k (1%) | main\n"
                   "  ⏵⏵ bypass permissions on\n")
        def command(argv, **_kwargs):
            if argv[:2] == ["tmux", "list-panes"]:
                return 0, listing, ""
            if argv[:2] == ["tmux", "capture-pane"]:
                return 0, capture, ""
            raise AssertionError(argv)
        with patch.object(d, "run_command", side_effect=command), \
             patch.object(d, "_pane_claude_info", return_value={
                 "home": "/fixture/new", "pids": ["77"], "claudePid": "77", "directChildPids": [],
             }), patch.object(d, "claude_live_uuid", return_value=("argv", UUID)), \
             patch.object(d, "refresh_forge_registry"), \
             patch.object(d, "_claude_transcript_evidence", return_value={}):
            hits = d.scan_claude_panes(
                state, now, self.log,
                inventory_source=lambda: {"77": {"start_time": 5.0, "age_seconds": 21.0}},
                config={"homes": ["/fixture/new"]},
            )
        self.assertEqual(1, len(hits))
        self.assertNotIn("wallFirstObservedAt", hits[0])

    def test_a3_counter_counts_latch_with_proven_healthy_account(self):
        home, state, _ = self.latch_state("weekly")
        state["claudePanes"]["%1"] = {"boundHome": home, "sessionId": UUID,
                                       "jsonlPath": self.write_answer("claude-opus-5-5")}
        snapshot = self.d.ProviderSnapshot("claude", "1", (self.d.AccountSnapshot("1"),))
        with patch.object(self.d, "_silently_clear_claude_wall"):
            self.d._reconcile_claude_wall_latches(snapshot, state, 1020.0,
                                                   self.log, config={"homes": [home]})
        self.assertEqual(1, state["operationalCounters"]["claude_walled_latches_on_healthy_accounts"])

    def test_a4_reported_keys_are_pruned_by_presence_and_age(self):
        state = self.d.default_state()
        state["coordStuckReported"] = {"gone|x|old": 1.0, "live|x|wall": 1.0}
        record = {"pane": "live", "sessionId": "x", "wallFingerprint": "wall",
                  "wallCurrent": True, "stuckSince": 2000.0}
        with patch.dict(os.environ, {"SUBSWITCH_COORD_LOG": str(Path(self.tempdir.name) / "coord.log")}):
            self.d._write_coord_stuck_lines({}, state, [record], 2100.0, self.log, None)
        self.assertNotIn("gone|x|old", state["coordStuckReported"])
        self.d._write_coord_stuck_lines({}, state, [record], 8 * 86400.0, self.log, None)
        self.assertNotIn("live|x|wall", state["coordStuckReported"])

    def test_a5_local_slash_command_does_not_count_as_user_turn(self):
        path = Path(self.tempdir.name) / "commands.jsonl"
        wall = {"type": "assistant", "sessionId": UUID,
                "timestamp": "1970-01-01T00:16:40Z", "isApiErrorMessage": True,
                "message": {"role": "assistant", "model": "<synthetic>",
                            "content": [{"type": "text", "text": "You've hit your weekly limit · resets Sep 28, 10am (Europe/Berlin)\n/usage-credits to finish what you're working on."}]}}
        command = {"type": "user", "sessionId": UUID,
                   "timestamp": "1970-01-01T00:16:41Z",
                   "message": {"role": "user", "content": "/usage"}}
        path.write_text("\n".join(json.dumps(row) for row in (wall, command)) + "\n")
        proof = self.d._claude_jsonl_tail_evidence(str(path), expected_session=UUID)
        self.assertFalse(proof["postWallUserRecord"])

    def test_a6_default_feed_open_is_nofollow_and_wrong_owner_is_refused(self):
        state = self.d.default_state()
        record = {"pane": "%1", "sessionId": UUID, "wallFingerprint": "wall",
                  "wallCurrent": True, "stuckSince": 0.0, "provider": "codex"}
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SUBSWITCH_COORD_LOG", None)
            os.environ.pop("SUBSWITCH_NETWORK_GUARD", None)
            os.environ.pop("SUBSWITCH_TEST_SUITE", None)
            with patch.object(self.d.os, "open", return_value=77) as opener, \
                 patch.object(self.d.os, "fstat", return_value=SimpleNamespace(st_uid=os.getuid() + 1)), \
                 patch.object(self.d.os, "close"), patch.object(self.d.os, "write") as writer:
                self.d._write_coord_stuck_lines({}, state, [record], 660.0, self.log, None)
        self.assertTrue(opener.call_args.args[1] & os.O_NOFOLLOW)
        writer.assert_not_called()
        self.assertEqual(1, state["operationalCounters"]["coord_feed_refused"])

    def test_a7_dry_run_log_is_after_dedicated_pane_guard(self):
        # Both the DRY-RUN line and the real AUTO-RESUME line are logged only
        # after every transport guard passed: the pane is a dedicated Codex
        # (direct) or a verified shell successor, and that branch's
        # preconditions produced its source receipt.
        source = inspect.getsource(self.d._resume_panes_impl)
        self.assertEqual(1, source.count("DRY-RUN AUTO-RESUME"))
        self.assertEqual(1, source.count('"AUTO-RESUME transport='))
        refusal = source.index("if not direct and not shell:")
        shell_receipt = source.index("source_meta = {'sourceKind': 'shell'", refusal)
        direct_receipt = source.index("source_meta = {'sourceKind': 'direct'", refusal)
        enforce = source.index("if not enforce:", max(shell_receipt, direct_receipt))
        dry_run = source.index("DRY-RUN AUTO-RESUME")
        real = source.index('"AUTO-RESUME transport=')
        self.assertLess(max(shell_receipt, direct_receipt), enforce)
        self.assertLess(enforce, dry_run)
        self.assertLess(dry_run, real)
        self.assertNotIn("log.write", source[max(shell_receipt, direct_receipt):enforce])

    def test_a8_bootstrap_removes_its_temporary_coordinator_log_at_exit(self):
        script = ("import os; from tests.network_guard_bootstrap import install_test_network_guard; "
                  "install_test_network_guard(); print(os.environ['SUBSWITCH_COORD_LOG'])")
        env = dict(os.environ)
        env.pop("SUBSWITCH_COORD_LOG", None)
        child = subprocess.run([sys.executable, "-c", script], cwd=str(Path(__file__).parents[1]),
                               env=env, capture_output=True, text=True, check=True)
        path = Path(child.stdout.strip().splitlines()[-1])
        try:
            self.assertFalse(path.exists())
        finally:
            path.unlink(missing_ok=True)
