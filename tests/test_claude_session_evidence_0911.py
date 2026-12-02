"""Regression coverage for durable Claude wall evidence (2026-09-11)."""
import sys
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "daemon"))
import subswitchd  # noqa: E402
from health import assess  # noqa: E402


class ClaudeSessionEvidenceRegressionTests(unittest.TestCase):
    HOME = "/claude/fable"
    UUID = "123e4567-e89b-12d3-a456-426614174000"

    def _latch_state(self):
        state = subswitchd.default_state()
        state["providers"]["claude"]["walled"][self.HOME] = {
            "accountId": "1", "observedAt": 1000.0,
            "reason": "provider-wall", "fingerprint": "wall",
            "wallKind": "fable", "wallStatus": "You've reached your Fable limit.",
            "session": self.UUID, "agentPid": "77", "agentStartedAt": 900.0,
        }
        state["claudePanes"]["%1"] = {
            "boundHome": self.HOME, "wallHome": self.HOME,
            "wallFingerprint": "wall", "wallRecoveryHome": self.HOME,
            "wallSessionId": self.UUID, "wallAgentPid": "77",
            "wallAgentStartedAt": 900.0,
        }
        return state

    @staticmethod
    def _snapshot():
        return subswitchd.ProviderSnapshot("claude", "1", (
            subswitchd.AccountSnapshot("1", (), 1002.0),
        ))

    def _event(self, *, timestamp, content, model="claude-fable-5-1",
               message_id="msg_real", session=None, sidechain=False,
               api_error=False, event_type="assistant"):
        """A Claude JSONL event with the production session/message envelope."""
        return {
            "type": event_type,
            "sessionId": session or self.UUID,
            "timestamp": timestamp,
            "isSidechain": sidechain,
            "isApiErrorMessage": api_error,
            "message": {
                "role": "assistant",
                "model": model,
                "id": message_id,
                "content": content,
            },
        }

    @staticmethod
    def _wall_text():
        return ("You've reached your Fable limit. Run /usage-credits to continue "
                "or switch models with /model.")

    def test_transcript_accepts_only_exact_post_wall_real_assistant_work(self):
        """Thought, synthetic errors, and other sessions are not work."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / (self.UUID + ".jsonl")
            rows = [
                # The provider's wall itself is synthetic; it establishes the
                # current-wall timestamp but cannot be a recovery receipt.
                self._event(timestamp="2026-09-11T10:00:00Z",
                            content=[{"type": "text", "text": self._wall_text()}],
                            model="<synthetic>", message_id="", api_error=True),
                self._event(timestamp="2026-09-11T10:01:00Z",
                            content=[{"type": "thinking", "thinking": "done"}]),
                self._event(timestamp="2026-09-11T10:02:00Z",
                            content=[{"type": "text", "text": "metadata says " + self._wall_text()}],
                            session="aaaaaaaa-aaaa-4aaa-aaaa-aaaaaaaaaaaa"),
                self._event(timestamp="2026-09-11T10:03:00Z",
                            content=[{"type": "text", "text": "sidechain reply"}], sidechain=True),
                self._event(timestamp="2026-09-11T10:04:00Z",
                            content=[{"type": "text", "text": "synthetic auth"}],
                            model="<synthetic>", message_id="", api_error=True),
            ]
            path.write_text("\n".join(json.dumps(row) for row in rows) + "\n")
            evidence = subswitchd._claude_jsonl_tail_evidence(str(path), expected_session=self.UUID)
            self.assertEqual("2026-09-11T10:00:00Z", evidence["wallTimestamp"])
            self.assertEqual("<synthetic>", evidence["wallModel"])
            self.assertFalse(evidence["progress"])
            self.assertIsNone(evidence["progressTimestamp"])

            with path.open("a") as stream:
                # A real model answer may quote the wall; its exact message
                # receipt is progress without manufacturing a new rejection.
                stream.write(json.dumps(self._event(
                    timestamp="2026-09-11T10:04:30Z",
                    content=[{"type": "text", "text": self._wall_text()}],
                )) + "\n")
            evidence = subswitchd._claude_jsonl_tail_evidence(str(path), expected_session=self.UUID)
            self.assertTrue(evidence["progress"])
            self.assertEqual("2026-09-11T10:04:30Z", evidence["progressTimestamp"])

            with path.open("a") as stream:
                stream.write(json.dumps(self._event(
                    timestamp="2026-09-11T10:05:00Z",
                    content=[{"type": "tool_use", "id": "toolu_01", "name": "Bash", "input": {"command": "true"}}],
                )) + "\n")
                # An interrupted write must be ignored, not treated as proof.
                stream.write('{"type":"assistant"')
            evidence = subswitchd._claude_jsonl_tail_evidence(str(path), expected_session=self.UUID)
            self.assertTrue(evidence["progress"])
            self.assertEqual("2026-09-11T10:05:00Z", evidence["progressTimestamp"])

    def test_unicode_text_line_separators_do_not_split_jsonl_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / (self.UUID + ".jsonl")
            for separator in ("\u2028", "\u2029", "\u0085"):
                event = self._event(timestamp="2026-09-11T10:02:00Z",
                    content=[{"type":"text", "text":"First" + separator + "Second"}])
                path.write_text(json.dumps(event, ensure_ascii=False) + "\n")
                proof = subswitchd._claude_jsonl_tail_evidence(str(path), expected_session=self.UUID)
                self.assertTrue(proof.get("progress"))

    def test_progress_requires_later_timestamp_and_unique_live_uuid_holder(self):
        state = self._latch_state()
        pane = state["claudePanes"]["%1"]
        pane.update({
            "wallProgressObservedAt": 1002.0,
            "wallProgressTimestamp": 1000.0,
            "wallProgressSessionId": self.UUID,
            "wallProgressAgentPid": "77",
            "wallProgressAgentStartedAt": 900.0,
        })
        self.assertFalse(subswitchd._claude_wall_has_exact_progress(
            pane, state["providers"]["claude"]["walled"][self.HOME]))

        pane["wallProgressTimestamp"] = 1001.0
        state["claudePanes"]["%other"] = {
            "registryUuid": self.UUID, "agentPid": "88", "agentStartedAt": 901.0,
        }
        self.assertFalse(subswitchd._claude_wall_has_exact_progress(
            pane, state["providers"]["claude"]["walled"][self.HOME], state))
        state["claudePanes"]["%other"].update({"registryUuid":"aaaaaaaa-aaaa-4aaa-aaaa-aaaaaaaaaaaa",
                                              "wallSessionId":self.UUID})
        self.assertFalse(subswitchd._claude_wall_has_exact_progress(
            pane, state["providers"]["claude"]["walled"][self.HOME], state))

    def test_confirmed_wall_keeps_engineering_obligation_across_monitor_restart(self):
        state = self._latch_state()
        pane = state["claudePanes"]["%1"]
        pane["wallRecoveryObligation"] = {
            "sessionId": self.UUID, "agentPid": "77", "agentStartedAt": 900.0,
            "hitAt": 1000.0, "reason": "monitor-prevented-resume", "status": "open",
        }
        pane.update({"label": "Fable100 Sales", "monitorPreventsResume": True,
                     "healthyAdminAlreadyPreferred": True})
        # newHits=0 and a changed/restarted pane never retire a session debt.
        restored = json.loads(json.dumps(state))
        issue = next(item for item in assess(restored, None, 1002.0, 1002.0)
                     if item["kind"] == "claude-wall-recovery-pending")
        self.assertEqual("engineering", issue["owner"])
        self.assertEqual(self.UUID, issue["sessionId"])
        pane["wallRecoveryObligation"]["observedAt"] = 1.0
        stale = next(item for item in assess(state, None, 1002.0, 1002.0)
                     if item["kind"] == "claude-wall-recovery-evidence-stale")
        self.assertEqual("engineering", stale["owner"])

    def test_capacity_only_wall_without_a_live_session_remains_capacity_owned(self):
        state = subswitchd.default_state()
        state["providers"]["claude"]["walled"][self.HOME] = {
            "accountId": "1", "observedAt": 1000.0, "reason": "provider-wall",
        }
        capacity = []
        issues = assess(state, None, 1000.0, 1000.0, capacity=capacity)
        self.assertEqual([], issues)
        self.assertEqual(["capacity"], [item["owner"] for item in capacity])
        state["providers"]["claude"]["walled"][self.HOME]["observedAt"] = 1.0
        self.assertEqual("claude-capacity-evidence-stale",
                         assess(state, None, 1000.0, 1000.0)[0]["kind"])

    def test_confirmed_current_fable_wall_creates_obligation_beside_capacity(self):
        state = subswitchd.default_state()
        hit = {
            "pane": "%1220", "home": self.HOME, "sessionId": self.UUID,
            "agentPid": "77", "agentStartedAt": 900.0, "fingerprint": "fable-wall",
            "wallStatus": self._wall_text(), "wallKind": "fable", "scannedAt": 1000.0,
        }
        subswitchd.apply_claude_wall_hits(
            self._snapshot(), [hit], {"homes": [self.HOME]}, state, 1000.0,
            clear_expired=False,
        )
        obligation = state["claudePanes"]["%1220"]["wallRecoveryObligation"]
        self.assertEqual((self.UUID, "77", 900.0, "open"),
                         (obligation["sessionId"], obligation["agentPid"],
                          obligation["agentStartedAt"], obligation["status"]))
        capacity = []
        owners = {issue["owner"] for issue in assess(
            state, None, 1000.0, 1000.0, capacity=capacity)}
        self.assertEqual({"engineering"}, owners)
        self.assertEqual({"capacity"}, {item["owner"] for item in capacity})

    def test_recovered_holder_later_unstructured_rejection_reopens_current_wall(self):
        """A new user turn/rejection cannot remain attached to the retired holder."""

        old_home = "/claude/old"
        recovered_home = "/claude/gmail"
        old_digest, recovered_digest = "a" * 64, "b" * 64
        recovered_pid, recovered_birth = "88", 900.0
        state = subswitchd.default_state()
        state["claudeLaneBindings"] = {
            recovered_home: {
                "digest": recovered_digest,
                "accessTokenDigest": "c" * 64,
                "credentialChangedAt": 1100.0,
            },
        }
        state["claudePanes"]["%1"] = {
            "boundHome": old_home,
            "accountDigest": old_digest,
            "wallHome": old_home,
            "wallFingerprint": "old-wall",
            "wallSessionId": self.UUID,
            "wallAgentPid": "77",
            "wallAgentStartedAt": 700.0,
            "wallRecoveryObligation": {
                "sessionId": self.UUID, "agentPid": "77", "agentStartedAt": 700.0,
                "hitAt": 1000.0, "status": "resolved", "progressAt": 1200.0,
                "progressAgentPid": recovered_pid,
                "progressAgentStartedAt": recovered_birth,
            },
        }
        listing = "%1\t901\tclaude\t0\twork\t0\t/tmp\t@1\t$1\tclaude\n"
        evidence = {
            "wallAt": 1300.0, "wallTimestamp": "1970-01-01T00:21:40Z",
            "wallModel": "<synthetic>", "wallKind": "fable",
            "wallStatus": self._wall_text(), "structuredQuota": False,
            "progress": False, "latestUserAt": 1299.0,
        }
        self.assertFalse(subswitchd._claude_recovered_holder_rejection_current(
            {"sessionId": self.UUID, "agentPid": recovered_pid,
             "agentStartedAt": recovered_birth, "home": recovered_home},
            dict(evidence, wallAt=1199.0, latestUserAt=None),
            state["claudePanes"]["%1"], state, 1400.0,
        ))

        with patch.object(subswitchd, "run_command", side_effect=[
                (0, listing, ""), (0, "idle", "")]), \
                patch.object(subswitchd, "_pane_claude_info", return_value={
                    "home": recovered_home, "claudePid": recovered_pid,
                    "pids": [recovered_pid], "directChildPids": [],
                }), \
                patch.object(subswitchd, "claude_live_uuid", return_value=("argv", self.UUID)), \
                patch.object(subswitchd, "_claude_exact_transcript", return_value=Path("/tmp/receipt.jsonl")), \
                patch.object(subswitchd, "refresh_forge_registry"), \
                patch.object(subswitchd, "_claude_transcript_evidence", return_value=evidence), \
                patch.object(subswitchd, "_proc_start_epoch", return_value=1150.0), \
                patch.object(subswitchd, "_locked_verified_claude_profile", return_value={"verified": True}):
            hits = subswitchd.scan_claude_panes(
                state, 1400.0, type("Log", (), {"write": lambda *args: None})(),
                inventory_source=lambda: {recovered_pid: {"start_time": recovered_birth}},
                config={"homes": [old_home, recovered_home]},
            )

        self.assertEqual(1, len(hits))
        self.assertEqual(recovered_digest, hits[0]["accountDigest"])
        self.assertEqual(1300.0, hits[0]["transcriptWallTimestamp"])
        subswitchd.apply_claude_wall_hits(
            subswitchd.ProviderSnapshot("claude", "2", (
                subswitchd.AccountSnapshot("1", (), 1400.0),
                subswitchd.AccountSnapshot("2", (), 1400.0),
            )), hits, {"homes": [old_home, recovered_home]}, state, 1400.0,
            clear_expired=False,
        )
        pane = state["claudePanes"]["%1"]
        self.assertEqual(recovered_home, pane["wallHome"])
        self.assertEqual(recovered_pid, pane["wallRecoveryObligation"]["agentPid"])
        self.assertEqual("open", pane["wallRecoveryObligation"]["status"])

    def test_scrolled_wall_is_not_cleared_by_two_changed_nonwall_captures(self):
        """Terminal movement is not a successful response from the walled session."""
        state = self._latch_state()
        state["claudePanes"]["%1"].update(
            wallRecoveryChanged=True, wallRecoverySamples=2,
        )

        subswitchd._reconcile_claude_wall_latches(self._snapshot(), state, 1002.0)

        self.assertIn(self.HOME, state["providers"]["claude"]["walled"])

    def test_unresolved_wall_reemits_after_state_round_trip_and_duplicate_holder(self):
        state = self._latch_state()
        # A second live holder of the UUID is a safety block for recovery, not
        # permission to erase the original capacity incident.
        state["claudePanes"]["%other"] = {
            "boundHome": "/claude/other", "registryUuid": self.UUID,
            "pendingBusy": True,
        }
        restored = json.loads(json.dumps(state))
        hits = subswitchd.claude_wall_incident_hits(restored, [], 1002.0)
        self.assertEqual([self.HOME], [hit["home"] for hit in hits])
        self.assertEqual(self.UUID, hits[0]["session"])

    def test_exact_genuine_progress_clears_but_a_reused_process_cannot(self):
        state = self._latch_state()
        pane = state["claudePanes"]["%1"]
        pane.update({
            "wallProgressObservedAt": 1002.0,
            "wallProgressTimestamp": 1002.0,
            "wallProgressReason": "transcript:real-assistant",
            "wallProgressSessionId": self.UUID,
            "wallProgressAgentPid": "77",
            "wallProgressAgentStartedAt": 900.0,
        })
        subswitchd._reconcile_claude_wall_latches(self._snapshot(), state, 1002.0)
        self.assertNotIn(self.HOME, state["providers"]["claude"]["walled"])

        state = self._latch_state()
        state["claudePanes"]["%1"].update({
            "wallProgressObservedAt": 1002.0,
            "wallProgressSessionId": self.UUID,
            "wallProgressAgentPid": "77",
            "wallProgressAgentStartedAt": 901.0,
        })
        subswitchd._reconcile_claude_wall_latches(self._snapshot(), state, 1002.0)
        self.assertIn(self.HOME, state["providers"]["claude"]["walled"])

    def test_bounded_transcript_tail_keeps_user_model_change_pending_until_real_work(self):
        wall = self._wall_text()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / (self.UUID + ".jsonl")
            path.write_text(json.dumps(self._event(
                timestamp="2026-09-11T10:00:00Z",
                content=[{"type": "text", "text": wall}],
                model="<synthetic>", message_id="", api_error=True,
            )) + "\n")
            synthetic = subswitchd._claude_jsonl_tail_evidence(
                str(path), expected_session=self.UUID)
            self.assertEqual("fable", synthetic["wallKind"])
            self.assertFalse(synthetic["progress"])
            with path.open("a") as stream:
                stream.write(json.dumps({
                    "type": "user", "sessionId": self.UUID,
                    "timestamp": "2026-09-11T10:01:00Z",
                    "message": {"role": "user", "content": "/model use another model"},
                }) + "\n")
            progressed = subswitchd._claude_jsonl_tail_evidence(
                str(path), expected_session=self.UUID)
            self.assertFalse(progressed["progress"])
            with path.open("a") as stream:
                stream.write(json.dumps(self._event(
                    timestamp="2026-09-11T10:02:00Z",
                    content=[{"type": "text", "text": "I finished the requested tool work."}],
                )) + "\n")
            progressed = subswitchd._claude_jsonl_tail_evidence(
                str(path), expected_session=self.UUID)
            self.assertTrue(progressed["progress"])

    def test_hidden_transcript_wall_is_reported_without_becoming_resume_input(self):
        state = subswitchd.default_state()
        state["updatedAt"] = 1000.0
        state["claudePanes"]["%hidden"] = {"boundHome": self.HOME,
            "transcriptWall": {"sessionId": self.UUID, "home": self.HOME,
                               "wallKind": "fable", "wallStatus": "wall",
                               "observedAt": 999.0}}
        hits = subswitchd.claude_wall_incident_hits(state, [], 1000.0)
        self.assertEqual([], hits)
        issue = next(issue for issue in assess(state, None, 1000.0, 1000.0)
                     if issue["kind"] == "claude-wall-unresolved")
        self.assertEqual(self.UUID, issue["sessionId"])

    def test_open_claude_capacity_and_recent_429_are_not_healthy_all_clear(self):
        state = {"updatedAt": 1000.0, "incidents": {
            "wall": {"kind": "walled-account", "provider": "claude",
                     "status": "open", "openedAt": 999.0, "updatedAt": 999.0,
                     "generation": 1},
        }, "operationalEvents": [{"id": "rate", "type": "http_429",
                                   "at": 999.0, "provider": "claude"}]}
        capacity = []
        issues = assess(state, None, 1000.0, 1000.0, capacity=capacity)
        self.assertEqual({"provider-throttled"}, {issue["kind"] for issue in issues})
        self.assertEqual({"claude-capacity-exhausted"},
                         {item["kind"] for item in capacity})


if __name__ == "__main__":
    unittest.main()
