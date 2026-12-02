"""A rejected Claude turn remains owed after its dialog and process disappear."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "daemon"))
import limits_seen
import subswitchd as d
from claude_moves import AccountState, MovePolicy, PaneFacts, decide_claude_pane


UUID = "123e4567-a4dd-4e6a-8af4-985ce7ad176e"
NOW = 1_800_000_000.0


def row(at, *, limit):
    return {"type": "assistant", "timestamp": at,
            "sessionId": UUID, "isApiErrorMessage": limit,
            "message": {"role": "assistant",
                        "model": "<synthetic>" if limit else "claude-opus-5-5",
                        "id": "msg_r23fixture", "content": [{"type": "text",
                        "text": "You've hit your weekly limit" if limit else "Continuing work"}]}}


class TranscriptTruth(unittest.TestCase):
    def test_esc_bare_prompt_and_restart_keep_rejection_until_real_turn(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / (UUID + ".jsonl")
            path.write_text(json.dumps(row("2026-11-18T20:33:00Z", limit=True)) + "\n")
            entry = {"pane": "%0", "sessionId": UUID, "jsonlPath": str(path),
                     "screenCapture": "❯ \n· 7 shells, 2 monitors", "home": root}
            state = d.default_state()
            limits_seen.update_session_stuck_truth(state, [entry])
            self.assertIsNotNone(entry.get("transcriptStuckAt"))
            restored = d.merge_state(state)
            bare = dict(entry, screenCapture="❯ ")
            bare.pop("transcriptStuckAt", None)
            limits_seen.update_session_stuck_truth(restored, [bare])
            self.assertEqual(entry["transcriptStuckAt"], bare["transcriptStuckAt"])
            with path.open("a") as handle:
                handle.write(json.dumps(row("2026-11-18T20:33:00Z", limit=False)) + "\n")
            limits_seen.update_session_stuck_truth(restored, [bare])
            self.assertNotIn("transcriptStuckAt", bare)
            self.assertNotIn("transcriptRejection", bare)

    def test_rejected_turn_with_background_work_moves_on_blocked_account(self):
        source = AccountState("spent", usable=False, scope="account",
                              blocked_until=NOW + 900, headroom=0)
        peer = AccountState("peer", usable=True, scope="account", headroom=70)
        pane = PaneFacts("%0", "spent", status="idle", background_work=True,
                         last_rejected=True)
        result = decide_claude_pane(pane, {"spent": source, "peer": peer}, MovePolicy(NOW))
        self.assertEqual(("move", "stuck", True),
                         (result.action, result.kind, result.stop_background))
        healthy = AccountState("spent", usable=True, scope="account", headroom=30)
        self.assertEqual("background-active", decide_claude_pane(
            pane, {"spent": healthy, "peer": peer}, MovePolicy(NOW)).reason)

    def test_adapter_uses_transcript_after_esc_and_footer_but_protects_draft(self):
        spent, peer = "/tmp/r23-spent", "/tmp/r23-peer"
        entry = {"pane": "%0", "sessionId": UUID, "home": spent,
                 "agentPid": "77", "model": "claude-opus-5-5",
                 "transcriptStuckAt": NOW - 200,
                 "backgroundWork": True,
                 "resumeInventory": {"77": {"sessionRecord": {"pid": 77, "status": "idle"}}}}
        footer = "  ⏵⏵ bypass permissions on · 7 shells, 2 monitors · ↓ to manage"
        source_usable = [False]
        source_observed = [NOW - 10]
        def account(_state, _snapshot, _config, home, _now, _model=""):
            return d.ClaudeAccountState(
                True if home == peer else source_usable[0],
                NOW + 7200 if home == spent and not source_usable[0] else None,
                "account", "api", NOW - 10 if home == peer else source_observed[0])
        def windows(_snapshot, _config, home, _now):
            return {"sevenday": d.Window("sevenday", 100 if home == spent else 20,
                                         d.WindowKind.WEEKLY, NOW + 7200)}
        with patch.object(d, "resolve_claude_homes", return_value=[spent, peer]), \
             patch.object(d, "_lifecycle_active_owners", return_value=set()), \
             patch.object(d, "claude_account_state", side_effect=account), \
             patch.object(d, "_claude_fresh_slot_windows", side_effect=windows), \
             patch.object(d, "_claude_home_login_dead", return_value=False):
            for capture in ("❯ \n" + footer,
                            "────────────────────\n❯ \n────────────────────\n" + footer):
                decision = d._one_decision_shadow(
                    [dict(entry, screenCapture=capture)], None, {}, d.default_state(), NOW)["%0"]
                self.assertEqual(("move", "stuck", True),
                                 (decision.action, decision.kind, decision.stop_background))
            typed = d._one_decision_shadow(
                [dict(entry, screenCapture="❯ unfinished\n" + footer)],
                None, {}, d.default_state(), NOW)["%0"]
            self.assertNotEqual("move", typed.action)
            source_usable[0], source_observed[0] = True, NOW - 300
            stale = d._one_decision_shadow(
                [dict(entry, screenCapture="❯ \n" + footer)],
                None, {}, d.default_state(), NOW)["%0"]
            self.assertEqual("move", stale.action)
            source_observed[0] = NOW - 100
            recovered = d._one_decision_shadow(
                [dict(entry, screenCapture="❯ \n" + footer)],
                None, {}, d.default_state(), NOW)["%0"]
            self.assertNotEqual("move", recovered.action)

    def test_stuck_refusal_retries_next_tick_without_decline(self):
        entry = {"pane": "%0", "sessionId": UUID, "home": "spent", "cwd": "/tmp",
                 "screenCapture": "❯ \n· 7 shells, 2 monitors", "transcriptStuckAt": NOW - 90}
        decision = d.ClaudeMoveDecision("move", "stuck", "peer", "stuck", handoff=True)
        state = d.default_state()
        state["claudePanes"]["%0"] = {"oneDecisionDecline": {
            "sessionId": UUID, "reason": "stuck", "target": "peer", "until": NOW + 120}}
        with patch.object(d, "_claude_target_reserved", return_value=False), \
             patch.object(d, "_claude_automatic_replacement_home_ready", return_value=(True, "ok")), \
             patch.object(d, "_claude_permission_settings_match", return_value=True), \
             patch.object(d, "_claude_home_login_dead", return_value=False), \
             patch.object(d, "resolve_claude_homes", return_value=["spent", "peer"]), \
             patch.object(d, "claude_account_state", side_effect=lambda _s, _p, _c, home, *_:
                          d.ClaudeAccountState(home == "peer", NOW + 900, "account", "api")), \
             patch.object(d, "_start_claude_inplace_move", return_value=False) as move:
            d._execute_one_decision_moves([entry], {"%0": decision}, {"homes": ["spent", "peer"]},
                                          d.ProviderSnapshot("claude", "", tuple()), state,
                                          NOW, Mock(), lambda: {}, 0)
        self.assertEqual(1, move.call_count)
        self.assertNotIn("oneDecisionDecline", state["claudePanes"]["%0"])

    def test_persisted_rejection_retries_failed_target_reservation(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "state.json"
            state = d.default_state()
            state["claudeReplacementReservations"]["old"] = {
                "kind": "pane", "originalPaneId": "%0", "sessionId": UUID,
                "targetHome": "peer", "status": "failed",
                "reservedAt": NOW - 60, "sourceUntouched": False}
            d.atomic_write(path, json.dumps(state))
            with patch.object(d, "STATE_PATH", path), \
                 patch.object(d, "acquire_control_lock", return_value=object()), \
                 patch.object(d, "release_control_lock"):
                reservation, reason = d._claim_claude_resume(
                    state, "%0", UUID, "same-fingerprint", "pane", "example",
                    "example", NOW, original={"pane": "%0"}, urgent_wall=True,
                    urgent_target="peer", persistent_stuck=True)
            self.assertIsNotNone(reservation, reason)

    def test_managed_home_autoupdater_setting_is_atomic_and_backed_up_once(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root) / "claude"
            home.mkdir()
            settings = home / "settings.json"
            settings.write_text(json.dumps({"permissions": {"allow": ["Read"]}}))
            state = d.default_state()
            config = {"homes": [str(home)]}
            d.ensure_claude_autoupdater_disabled(config, state, Mock())
            fixed = json.loads(settings.read_text())
            self.assertEqual("1", fixed["env"]["DISABLE_AUTOUPDATER"])
            self.assertEqual(["Read"], fixed["permissions"]["allow"])
            backups = list(home.glob("settings.json.subswitch-backup*"))
            self.assertEqual(1, len(backups))
            d.ensure_claude_autoupdater_disabled(config, state, Mock())
            self.assertEqual(backups, list(home.glob("settings.json.subswitch-backup*")))
            self.assertEqual(1, state["operationalCounters"]["claude_autoupdater_homes_fixed"])

    def test_late_transcript_stuck_counts_and_alerts_once_with_reason(self):
        with tempfile.TemporaryDirectory() as root:
            feed = Path(root) / "coordinator.log"
            config = {"watcher": {"coordLog": str(feed)},
                      "claude": {"homes": ["spent", "peer"]}}
            state = d.default_state()
            state["claudePanes"]["%0"] = {"resumeDeferredReason": "source-binary-unavailable"}
            pane = {"provider": "claude", "pane": "%0", "session": "example",
                    "sessionId": UUID, "home": "spent", "screenCapture": "❯ ",
                    "agentPid": "55", "agentStartedAt": 1.0,
                    "transcriptStuckAt": NOW}
            snapshots = {"claude": d.ProviderSnapshot("claude", "", tuple())}
            with patch.dict(os.environ, {"SUBSWITCH_COORD_LOG": str(feed)}), \
                 patch.object(d, "claude_account_state", return_value=d.ClaudeAccountState(
                     False, NOW + 3600, "account", "api")), \
                 patch.object(d, "_coord_usable_homes", return_value=["peer"]):
                for at in (NOW, NOW + 181, NOW + 241):
                    d.evaluate_stuck_panes(config, state, [pane], at, Mock(), False,
                                           snapshots=snapshots)
                d.evaluate_stuck_panes(config, state, [], NOW + 500, Mock(), False,
                                       snapshots=snapshots)
                d.evaluate_stuck_panes(config, state, [pane], NOW + 700, Mock(), False,
                                       snapshots=snapshots)
            self.assertEqual(1, state["operationalCounters"][
                "claude_stuck_over_3m_with_target_today"])
            lines = feed.read_text().splitlines()
            alerts = [line for line in lines if "[COORD subswitch] stuck " in line]
            self.assertEqual(1, len(alerts), lines)
            self.assertIn("reason=source-binary-unavailable", alerts[0])

    def test_three_minute_clock_starts_when_target_becomes_usable(self):
        with tempfile.TemporaryDirectory() as root:
            feed = Path(root) / "coordinator.log"
            config = {"watcher": {"coordLog": str(feed)},
                      "claude": {"homes": ["spent", "peer"]}}
            state = d.default_state()
            pane = {"provider": "claude", "pane": "%0", "sessionId": UUID,
                    "home": "spent", "screenCapture": "❯ ",
                    "transcriptStuckAt": NOW, "agentPid": "55"}
            snapshots = {"claude": d.ProviderSnapshot("claude", "", tuple())}
            targets = []
            with patch.dict(os.environ, {"SUBSWITCH_COORD_LOG": str(feed)}), \
                 patch.object(d, "claude_account_state", return_value=d.ClaudeAccountState(
                     False, NOW + 3600, "account", "api")), \
                 patch.object(d, "_coord_usable_homes", side_effect=lambda *_: targets):
                d.evaluate_stuck_panes(config, state, [pane], NOW + 200, Mock(), False,
                                       snapshots=snapshots)
                targets.append("peer")
                d.evaluate_stuck_panes(config, state, [pane], NOW + 201, Mock(), False,
                                       snapshots=snapshots)
                d.evaluate_stuck_panes(config, state, [pane], NOW + 379, Mock(), False,
                                       snapshots=snapshots)
                self.assertEqual(0, state["operationalCounters"][
                    "claude_stuck_over_3m_with_target_today"])
                d.evaluate_stuck_panes(config, state, [pane], NOW + 382, Mock(), False,
                                       snapshots=snapshots)
            self.assertEqual(1, state["operationalCounters"][
                "claude_stuck_over_3m_with_target_today"])
            self.assertEqual(1, len([line for line in feed.read_text().splitlines()
                                     if "[COORD subswitch] stuck " in line]))


if __name__ == "__main__":
    unittest.main()
