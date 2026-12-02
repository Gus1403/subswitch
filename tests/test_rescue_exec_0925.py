"""Focused rescue contracts for the September 25 daemon increment."""

import ast
import json
import os
from pathlib import Path
from unittest.mock import patch

from tests.test_subswitchd_unit import SubswitchdTestCase


UUID = "123e4567-e89b-42d3-a456-426614174000"
WALL = "You've hit your weekly limit · resets Sep 28, 10am (Europe/Berlin)"
CAPTURE = ("  ⎿  " + WALL + "\n"
           "     /usage-credits to finish what you're working on.\n"
           "\n────────────────────────────────────────────────────────────────────────────────\n"
           "❯\n────────────────────────────────────────────────────────────────────────────────\n"
           "  Opus 5.5 | ctx: 1k/1000k (1%) | main\n"
           "  ⏵⏵ bypass permissions on\n")
CUSTOMER_CAPTURE = (
    "● Finished the sample CSV parser task.\n"
    "● Goal paused · usage limit reached\n"
    "  ⎿  " + WALL + "\n"
    "     /usage-credits to finish what you're working on.\n"
    "                                     new task? /clear to save your progress\n"
    "                                        ◎ /goal active (6h)\n"
    "────────────────────────────────────────────────────────────────────────────────\n"
    "❯\n────────────────────────────────────────────────────────────────────────────────\n"
    "  Opus 5.5 | ctx: 1k/1000k (1%) | main\n"
    "  ⏵⏵ bypass permissions on\n"
)


class RescueExec0925Tests(SubswitchdTestCase):
    def test_coordinator_default_log_is_never_opened_by_test_process(self):
        state = self.d.default_state()
        record = {
            "pane": "%1", "session": "inc45-agent", "sessionId": UUID,
            "wallFingerprint": "fixture-wall", "provider": "codex",
            "home": "/tmp/codex-home", "wallCurrent": True,
            "stuckSince": 0.0,
        }
        for marker in ("SUBSWITCH_NETWORK_GUARD", "SUBSWITCH_TEST_SUITE"):
            with self.subTest(marker=marker), patch.dict(os.environ, {}, clear=False), \
                 patch.object(self.d.os, "open", side_effect=OSError("blocked")) as opener:
                os.environ.pop("SUBSWITCH_COORD_LOG", None)
                os.environ.pop("SUBSWITCH_NETWORK_GUARD", None)
                os.environ.pop("SUBSWITCH_TEST_SUITE", None)
                os.environ[marker] = "1"
                self.d._write_coord_stuck_lines({}, state, [record], 660.0, self.log, None)
            opener.assert_not_called()
        self.assertEqual(0, state["operationalCounters"]["coord_stuck_lines_written"])

    def test_1_old_transcript_wall_cannot_latch_new_process_and_answer_clears(self):
        d = self.d
        home = "/fixture/new-home"
        state = d.default_state()
        snapshot = d.ProviderSnapshot("claude", "1", (
            d.AccountSnapshot("1", (), 2000.0),
        ))
        hit = {
            "pane": "%9", "home": home, "session": "forge", "sessionId": UUID,
            "agentPid": "77", "agentStartedAt": 456.0,
            "agentStartEpoch": 1100.0,
            "scannedAt": 2000.0, "transcriptWallTimestamp": 1000.0,
            "fingerprint": "rerendered", "wallStatus": WALL,
            "wallKind": "weekly", "resetsAt": 300000.0,
        }
        d.apply_claude_wall_hits(snapshot, [hit], {"homes": [home]},
                                 state, 2000.0, self.log)
        self.assertNotIn(home, state["providers"]["claude"]["walled"])
        no_transcript = dict(hit, wallFirstObservedAt=1000.0)
        no_transcript.pop("transcriptWallTimestamp")
        d.apply_claude_wall_hits(snapshot, [no_transcript], {"homes": [home]},
                                 state, 2000.0, self.log)
        self.assertNotIn(home, state["providers"]["claude"]["walled"])

        latch = dict(accountId="1", observedAt=1000.0, reason="provider-wall",
                     fingerprint="old", wallKind="weekly", wallStatus=WALL,
                     session=UUID, agentPid="55", agentStartedAt=123.0,
                     accountDigest="a" * 64)
        state["claudeLaneBindings"] = {home: {"digest": "a" * 64}}
        state["providers"]["claude"]["walled"][home] = latch
        state["providers"]["claude"]["exhausted"]["1"] = {
            "reason": "provider-wall", "observedAt": 1000.0,
        }
        state["claudePanes"]["%answer"] = {
            "boundHome": home, "wallSessionId": UUID,
            "jsonlPath": "/fixture/transcript.jsonl",
        }
        with patch.object(d, "_claude_jsonl_tail_evidence", return_value={
            "realAnswerAt": 1012.0, "realAnswerModel": "claude-opus-5-5",
        }):
            d._reconcile_claude_wall_latches(snapshot, state, 2000.0, self.log)
        self.assertNotIn(home, state["providers"]["claude"]["walled"])
        self.assertEqual(1, state["operationalCounters"]["claude_wall_latch_auto_cleared_answer"])

    def test_1_answer_from_another_session_clears_home_latch(self):
        d = self.d
        home = "/fixture/shared-home"
        state = d.default_state()
        state["providers"]["claude"]["walled"][home] = {
            "accountId": "1", "observedAt": 1000.0,
            "reason": "provider-wall", "fingerprint": "wall",
            "wallKind": "weekly", "session": UUID, "accountDigest": "a" * 64,
        }
        state["claudeLaneBindings"] = {home: {"digest": "a" * 64}}
        state["providers"]["claude"]["exhausted"]["1"] = {"reason": "provider-wall"}
        other_session = "223e4567-e89b-42d3-a456-426614174000"
        state["claudePanes"]["%other"] = {
            "boundHome": home, "sessionId": other_session,
            "jsonlPath": "/fixture/other-session.jsonl",
        }
        snapshot = d.ProviderSnapshot("claude", "1", (d.AccountSnapshot("1"),))
        with patch.object(d, "_claude_jsonl_tail_evidence", return_value={
            "realAnswerAt": 1012.0, "realAnswerModel": "claude-opus-5-5",
        }) as reader:
            d._reconcile_claude_wall_latches(snapshot, state, 1020.0, self.log)
        reader.assert_called_with("/fixture/other-session.jsonl", expected_session=other_session)
        self.assertNotIn(home, state["providers"]["claude"]["walled"])
        self.assertNotIn("1", state["providers"]["claude"]["exhausted"])
        self.assertEqual(1, state["operationalCounters"]["claude_wall_latch_auto_cleared_answer"])

    def test_1_cross_pane_first_observation_without_jsonl_is_history(self):
        d = self.d
        now = d.iso_epoch("2026-09-25T16:10:00Z")
        state = d.default_state()
        state["claudePanes"]["%old"] = {
            "boundHome": "/fixture/old", "wallSessionId": UUID,
            "wallStatus": WALL, "wallHitAt": now - 43.0,
        }
        listing = "%9\t77\tclaude\t100\tforge\twork\t/work\t@1\t$1\tclaude\n"

        def command(argv, **_kwargs):
            if argv[:2] == ["tmux", "list-panes"]:
                return 0, listing, ""
            if argv[:2] == ["tmux", "capture-pane"]:
                return 0, CAPTURE, ""
            raise AssertionError(argv)

        with patch.object(d, "run_command", side_effect=command), \
             patch.object(d, "_pane_claude_info", return_value={
                 "home": "/fixture/new", "pids": ["77"], "claudePid": "77",
                 "directChildPids": [],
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
        snapshot = d.ProviderSnapshot("claude", "1", (d.AccountSnapshot("1"),))
        d.apply_claude_wall_hits(snapshot, hits, {"homes": ["/fixture/new"]},
                                 state, now, self.log)
        self.assertEqual("current", state["claudePanes"]["%9"].get("wallRecognitionReason"))
        self.assertIn("/fixture/new", state["providers"]["claude"]["walled"])

    def test_2_goal_wall_uses_exact_last_synthetic_turn(self):
        d = self.d
        fixture = Path(__file__).with_name("fixtures") / "claude-customer-a-goal-paused-wall-0925.txt"
        capture = fixture.read_text() if fixture.exists() else CUSTOMER_CAPTURE
        self.assertEqual(CUSTOMER_CAPTURE, capture)
        self.assertEqual("blocked:goal-active",
                         d._claude_tui_status_walk(capture.splitlines()).wall_recognition_reason)
        evidence = {"wallAt": 1000.0, "wallStatus": WALL,
                    "wallModel": "<synthetic>", "latestUserAt": 999.0,
                    "progress": False}
        frame = d._claude_tui_status_walk(capture.splitlines(), transcript=evidence)
        self.assertTrue(frame.wall_is_current)
        self.assertEqual("current", frame.wall_recognition_reason)
        draft = capture.replace("❯\n", "❯ unsent work\n")
        self.assertFalse(d._claude_tui_status_walk(draft.splitlines(), transcript=evidence).wall_is_current)
        self.assertFalse(d._claude_tui_status_walk(capture.splitlines(), transcript={
            **evidence, "latestUserAt": 1001.0,
        }).wall_is_current)

    def test_1_verified_post_hit_usage_clears_only_same_identity(self):
        d = self.d
        home = str(Path(self.tempdir.name) / "claude")
        digest = "a" * 64
        state = d.default_state()
        state.setdefault("claudeLaneBindings", {})[home] = {"digest": digest}
        latch = {"accountId": "1", "accountDigest": digest,
                 "observedAt": 1000.0, "reason": "provider-wall",
                 "fingerprint": "wall", "wallKind": "weekly",
                 "wallStatus": WALL}
        state["providers"]["claude"]["walled"][home] = dict(latch)
        state["providers"]["claude"]["exhausted"]["1"] = {"reason": "provider-wall"}

        def snapshot(at, started=None):
            return d.ProviderSnapshot("claude", "1", (d.AccountSnapshot(
                "1", (d.Window("fiveHour", 2.0, d.WindowKind.FIVE_HOUR, 2000.0),
                      d.Window("sevenDay", 2.0, d.WindowKind.WEEKLY, 3000.0),
                      d.Window("scoped:Fable", 2.0, d.WindowKind.WEEKLY, 3000.0)),
                observed_at=at, probe_succeeded_at=at,
                probe_started_at=at - 1 if started is None else started,
                credential_usable=True, valid_observation=True,
            ),))

        config = {"homes": [home]}
        d._reconcile_claude_wall_latches(snapshot(999.0), state, 1010.0,
                                         self.log, config=config)
        self.assertIn(home, state["providers"]["claude"]["walled"])
        d._reconcile_claude_wall_latches(snapshot(1005.0, started=999.0), state, 1010.0,
                                         self.log, config=config)
        self.assertIn(home, state["providers"]["claude"]["walled"])
        d._reconcile_claude_wall_latches(snapshot(1005.0), state, 1010.0,
                                         self.log, config=config)
        self.assertNotIn(home, state["providers"]["claude"]["walled"])
        self.assertNotIn("1", state["providers"]["claude"]["exhausted"])
        self.assertEqual(1, state["operationalCounters"]["claude_wall_latch_auto_cleared_usage"])
        self.assertEqual(0, state["operationalCounters"]["claude_walled_latches_on_healthy_accounts"])

    def test_2_same_clock_later_user_record_keeps_goal_wall_historical(self):
        d = self.d
        path = Path(self.tempdir.name) / "session.jsonl"
        timestamp = "2026-09-25T16:09:17Z"
        rows = [
            {"type": "assistant", "sessionId": UUID, "timestamp": timestamp,
             "isApiErrorMessage": True,
             "message": {"role": "assistant", "model": "<synthetic>",
                         "content": [{"type": "text", "text": WALL + "\n/usage-credits to finish what you're working on."}]}},
            {"type": "user", "sessionId": UUID, "timestamp": timestamp,
             "message": {"role": "user", "content": "Later typed turn"}},
        ]
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))
        proof = d._claude_jsonl_tail_evidence(str(path), expected_session=UUID)
        self.assertTrue(proof["postWallUserRecord"])
        frame = d._claude_tui_status_walk(CUSTOMER_CAPTURE.splitlines(), transcript=proof)
        self.assertFalse(frame.wall_is_current)

    def test_2_partial_real_model_record_ends_last_synthetic_turn(self):
        d = self.d
        path = Path(self.tempdir.name) / "session.jsonl"
        rows = [
            {"type": "assistant", "sessionId": UUID,
             "timestamp": "2026-09-25T16:09:17Z", "isApiErrorMessage": True,
             "message": {"role": "assistant", "model": "<synthetic>",
                         "content": [{"type": "text", "text": WALL + "\n/usage-credits to finish what you're working on."}]}},
            {"type": "assistant", "sessionId": UUID,
             "timestamp": "2026-09-25T16:10:12Z",
             "message": {"role": "assistant", "model": "claude-opus-5-5",
                         "id": "msg_abc123", "content": [{"type": "thinking", "thinking": "working"}]}},
        ]
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))
        proof = d._claude_jsonl_tail_evidence(str(path), expected_session=UUID)
        self.assertTrue(proof["postWallRealAssistantRecord"])
        self.assertFalse(proof["progress"])
        self.assertEqual(d.iso_epoch("2026-09-25T16:10:12Z"), proof["realAssistantAt"])
        self.assertFalse(d._claude_tui_status_walk(
            CUSTOMER_CAPTURE.splitlines(), transcript=proof,
        ).wall_is_current)

    def test_3_stuck_wall_reaches_coordinator_once_and_resolves_stale_incident(self):
        d = self.d
        state = d.default_state()
        path = Path(self.tempdir.name) / "coord.log"
        pane = {"provider": "claude", "pane": "%9", "session": "forge",
                "sessionId": UUID, "home": "/fixture/source", "agentPid": "77",
                "agentStartedAt": 1.0, "screenCapture": CAPTURE,
                "fingerprint": "current-wall", "wallStatus": WALL}
        state["claudePanes"]["%9"] = {"resumeDeferredReason": "no-target"}
        config = {"watcher": {"coordLog": str(path), "coordExcludeTargets": []},
                  "claude": {"homes": ["/fixture/source"]}, "codex": {"homes": []}}
        with patch.dict(os.environ, {"SUBSWITCH_COORD_LOG": str(path)}):
            for now in (1000.0, 1601.0, 1700.0):
                d.evaluate_stuck_panes(config, state, [pane], now, self.log, False)
        lines = path.read_text().splitlines()
        self.assertEqual(1, len(lines))
        self.assertIn("[COORD subswitch] stuck forge %9 claude " + UUID, lines[0])
        self.assertIn("reason=no-target", lines[0])
        self.assertEqual(1, state["operationalCounters"]["coord_stuck_lines_written"])
        iid = d.incident_id("codex", "%gone", "wall")
        state["incidents"][iid] = {"provider": "codex", "subject": "%gone",
                                    "kind": "wall", "status": "open", "resetAt": 1000.0}
        d.evaluate_wall_incidents(state, [], [], 5000.0, self.log, False)
        self.assertEqual("resolved", state["incidents"][iid]["status"])
        self.assertEqual(1, state["operationalCounters"]["incidents_auto_resolved_stale"])

        home_iid = d.incident_id("claude", "/fixture/gone", "walled-account")
        state["incidents"][home_iid] = {"provider": "claude", "subject": "/fixture/gone",
                                        "kind": "walled-account", "status": "open"}
        state["claudePaneScan"] = {"listed": True, "panes": [], "capturedPanes": []}
        d.evaluate_wall_incidents(state, [], [], 5001.0, self.log, False)
        self.assertEqual("resolved", state["incidents"][home_iid]["status"])
        self.assertEqual(2, state["operationalCounters"]["incidents_auto_resolved_stale"])
        codex_home = "/fixture/codex-gone"
        codex_iid = d.incident_id("codex", codex_home, "wall")
        state["incidents"][codex_iid] = {"provider": "codex", "subject": codex_home,
                                         "kind": "wall", "status": "open"}
        state["codexPaneScan"] = {"listed": True, "panes": []}
        d.evaluate_wall_incidents(state, [], [], 5002.0, self.log, False)
        self.assertEqual("resolved", state["incidents"][codex_iid]["status"])
        self.assertEqual(3, state["operationalCounters"]["incidents_auto_resolved_stale"])

    def test_3b_stuck_alert_dedupe_survives_state_round_trip(self):
        d = self.d
        state = d.default_state()
        path = Path(self.tempdir.name) / "coord-roundtrip.log"
        pane = {"provider": "codex", "pane": "%3878", "session": "forge-shell",
                "sessionId": UUID, "home": "/fixture/codex-3",
                "fingerprint": "codex-wall", "currentWallObserved": True,
                "wallStatus": "Usage limit reached"}
        config = {"watcher": {"coordLog": str(path), "coordExcludeTargets": []},
                  "claude": {"homes": []}, "codex": {"homes": ["/fixture/codex-3"]}}
        with patch.dict(os.environ, {"SUBSWITCH_COORD_LOG": str(path)}):
            for now in (1000.0, 1601.0, 1661.0, 1721.0):
                d.evaluate_stuck_panes(config, state, [pane], now, self.log, False)
                # Every daemon tick reloads persisted state through merge_state.
                state = d.merge_state(json.loads(json.dumps(state)))
        self.assertEqual(1, len(path.read_text().splitlines()))

    def test_4_codex_action_log_follows_dedicated_pane_guard(self):
        source = Path(__file__).resolve().parents[1] / "daemon" / "subswitchd.py"
        tree = ast.parse(source.read_text())
        function = next(node for node in tree.body
                        if isinstance(node, ast.FunctionDef) and node.name == "_resume_panes_impl")
        action_log = next(node for node in ast.walk(function)
                          if isinstance(node, ast.Constant) and isinstance(node.value, str)
                          and "AUTO-RESUME transport=" in node.value)
        guard = next(node for node in ast.walk(function)
                     if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                     and node.func.id == "_codex_identity")
        self.assertGreater(action_log.lineno, guard.lineno)

    def test_3_usable_targets_respect_live_usage_and_exclusions(self):
        d = self.d
        source = str(Path(self.tempdir.name) / "source")
        target = str(Path(self.tempdir.name) / "target")
        state = d.default_state()
        state["providers"]["claude"]["walled"][source] = {"accountId": "1"}
        windows = (d.Window("fiveHour", 2.0, d.WindowKind.FIVE_HOUR, 3000.0),
                   d.Window("sevenDay", 2.0, d.WindowKind.WEEKLY, 3000.0))
        snapshot = d.ProviderSnapshot("claude", "1", (
            d.AccountSnapshot("1", windows, 1500.0),
            d.AccountSnapshot("2", windows, 1500.0,
                              probe_succeeded_at=1500.0, credential_usable=True),
        ))
        config = {"claude": {"homes": [source, target]},
                  "watcher": {"coordExcludeTargets": []}}
        self.assertEqual([target], d._coord_usable_homes(
            "claude", config, state, {"claude": snapshot}, 1600.0,
        ))
        config["watcher"]["coordExcludeTargets"] = [target]
        self.assertEqual([], d._coord_usable_homes(
            "claude", config, state, {"claude": snapshot}, 1600.0,
        ))

    def test_3_historical_capture_does_not_escalate(self):
        d = self.d
        state = d.default_state()
        path = Path(self.tempdir.name) / "coord-history.log"
        pane = {"provider": "claude", "pane": "%9", "session": "forge",
                "sessionId": UUID, "home": "/fixture/source", "agentPid": "77",
                "agentStartedAt": 1.0, "screenCapture": CAPTURE}
        config = {"watcher": {"coordLog": str(path)},
                  "claude": {"homes": ["/fixture/source"]}}
        for now in (1000.0, 1601.0):
            d.evaluate_stuck_panes(config, state, [pane], now, self.log, False)
        self.assertFalse(path.exists())
        self.assertEqual(0, state["operationalCounters"]["coord_stuck_lines_written"])

    def test_4_shell_refusal_is_once_per_fingerprint(self):
        d = self.d
        state = d.default_state()
        pane_state = state.setdefault("panes", {}).setdefault("%9", {})
        hit = {"pane": "%9", "session": "forge"}
        with patch.object(d, "_resume_failed") as failed:
            for fingerprint in ("first", "first", "second", "second"):
                d._codex_refuse_shell_once(
                    state, pane_state, hit, UUID, fingerprint, 1000.0,
                    self.log, False, None,
                )
        self.assertEqual(2, failed.call_count)
