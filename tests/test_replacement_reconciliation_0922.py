"""Durable, non-automatic disposition of interrupted Claude handoffs."""
import json
import copy
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "daemon"))
import subswitchd as d
from health import assess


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


class ReplacementReconciliation0922Tests(unittest.TestCase):
    UUID = "123e4567-abfa-4038-8765-e5b68cb3536e"

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.home = root / "claude-home"
        self.transcript = self.home / "projects" / "-work" / (self.UUID + ".jsonl")
        self.transcript.parent.mkdir(parents=True)
        self.transcript.write_text("")
        info = self.transcript.stat()
        self.record = {
            "attemptId": "interrupted-handoff",
            "status": "completed-with-note",
            "completionNote": "handoff message failed after cutover",
            "handoffPending": True,
            "sessionId": self.UUID,
            "targetHome": str(self.home),
            "paneId": "%3360",
            "replacementAgentPid": "2301254",
            "replacementAgentStartedAt": 501.0,
            "progressObservation": {
                "status": "prepared",
                "sessionId": self.UUID,
                "transcriptPath": str(self.transcript),
                "offset": 0,
                "device": info.st_dev,
                "inode": info.st_ino,
                "startedAt": 900.0,
            },
        }
        self.state = {"claudeReplacementReservations": {"interrupted-handoff": self.record}}
        self.inventory = {
            "2301254": {
                "argv": ["claude", "--resume", self.UUID],
                "executable": "/usr/bin/claude",
                "environment": ["CLAUDE_CONFIG_DIR=" + str(self.home)],
                "parent": "1",
                "start_time": 501.0,
            },
        }
        self.log = d.Log(root / "subswitchd.log")
        self.state_path = root / "state.json"
        # Some reconciliation branches persist before a test's local mock is
        # entered. Pin every fixture to its private state path from setup.
        state_path_patch = patch.object(d, "STATE_PATH", self.state_path)
        state_path_patch.start()
        self.addCleanup(state_path_patch.stop)

    def append_real_reply(self, *, model="claude-opus-5"):
        self.transcript.write_text(json.dumps({
            "type": "assistant", "timestamp": "1970-01-01T00:15:01Z",
            "sessionId": self.UUID,
            "message": {
                "role": "assistant", "model": model, "id": "msg_external",
                "content": [{"type": "text", "text": "real later work"}],
            },
        }) + "\n")

    def append_partial_reply(self):
        self.transcript.write_text('{"type":"assistant","sessionId":"%s"' % self.UUID)

    def test_exact_later_external_progress_is_persisted_without_automatic_credit(self):
        self.append_real_reply()
        with patch.object(d, "STATE_PATH", self.state_path), \
             patch.object(d, "_persist_claude_replacement_reservations") as persist, \
             patch.object(d, "_claude_prompt_and_message") as replay:
            d.reconcile_claude_replacement_reservations(
                self.state, self.log, 1000.0, inventory_source=lambda: self.inventory,
            )

        observed = self.record["handoffReconciliation"]
        self.assertEqual("external-progress-observed", observed["status"])
        self.assertFalse(observed["automaticRecovery"])
        self.assertEqual((self.UUID, "claude-opus-5", "2301254", 501.0), (
            observed["sessionId"], observed["model"], observed["agentPid"],
            observed["agentStartedAt"],
        ))
        self.assertEqual("msg_external", observed["messageId"])
        self.assertEqual({"path", "device", "inode", "offset"}, set(observed["transcript"]))
        self.assertEqual("prepared", self.record["progressObservation"]["status"])
        self.assertIsNone(self.record.get("handoffStatus"))
        self.assertTrue(self.record["handoffPending"])
        self.assertEqual(0, self.state.get("claudeAutoResumes", 0))
        self.assertEqual(0, self.state.get("operationalCounters", {}).get("panes_resumed", 0))
        replay.assert_not_called()
        persist.assert_called_once()
        self.assertFalse(any(item["kind"] == "continuation-unconfirmed"
                             for item in assess(self.state, None, 1000.0, 1000.0)))

    def test_external_progress_observation_is_idempotent(self):
        self.append_real_reply()
        with patch.object(d, "STATE_PATH", self.state_path), \
             patch.object(d, "_persist_claude_replacement_reservations"):
            d.reconcile_claude_replacement_reservations(
                self.state, self.log, 1000.0, inventory_source=lambda: self.inventory,
            )
        observation = dict(self.record["handoffReconciliation"])
        with patch.object(d, "STATE_PATH", self.state_path), \
             patch.object(d, "_persist_claude_replacement_reservations") as persist:
            d.reconcile_claude_replacement_reservations(
                self.state, self.log, 1001.0, inventory_source=lambda: self.inventory,
            )
        self.assertEqual(observation, self.record["handoffReconciliation"])
        persist.assert_not_called()

    def test_ambiguous_uuid_ownership_keeps_the_handoff_pending(self):
        self.append_real_reply()
        duplicate = dict(self.inventory["2301254"])
        duplicate["start_time"] = 777.0
        self.inventory["2301255"] = duplicate
        with patch.object(d, "STATE_PATH", self.state_path), \
             patch.object(d, "_persist_claude_replacement_reservations"), \
             patch.object(d, "_claude_prompt_and_message") as replay:
            replay.return_value = False
            d.reconcile_claude_replacement_reservations(
                self.state, self.log, 1000.0, inventory_source=lambda: self.inventory,
            )
        self.assertNotIn("handoffReconciliation", self.record)
        replay.assert_called_once()
        issue = next(item for item in assess(self.state, None, 1300.0, 1300.0)
                     if item["kind"] == "continuation-unconfirmed")
        self.assertEqual(self.UUID, issue["sessionId"])

    def test_wrong_model_cannot_be_classified_as_external_progress(self):
        self.record["expectedModel"] = "claude-opus-5"
        self.append_real_reply(model="claude-fable-5-1")
        with patch.object(d, "STATE_PATH", self.state_path), \
             patch.object(d, "_persist_claude_replacement_reservations"), \
             patch.object(d, "_claude_prompt_and_message") as replay:
            replay.return_value = False
            d.reconcile_claude_replacement_reservations(
                self.state, self.log, 1000.0, inventory_source=lambda: self.inventory,
            )
        self.assertNotIn("handoffReconciliation", self.record)
        replay.assert_called_once()

    def test_changed_pid_birth_or_partial_record_stays_pending_without_input(self):
        cases = {
            "changed-pid": lambda: self.inventory.pop("2301254"),
            "changed-birth": lambda: self.inventory["2301254"].update(start_time=502.0),
            "partial-record": self.append_partial_reply,
            "unknown-inventory": lambda: self.inventory.clear(),
        }
        for name, mutate in cases.items():
            with self.subTest(name=name):
                self.setUp()
                self.addCleanup(self.temp.cleanup)
                self.append_real_reply()
                mutate()
                with patch.object(d, "STATE_PATH", self.state_path), \
                     patch.object(d, "_persist_claude_replacement_reservations"), \
                     patch.object(d, "_claude_prompt_and_message") as replay:
                    replay.return_value = False
                    d.reconcile_claude_replacement_reservations(
                        self.state, self.log, 1000.0,
                        inventory_source=lambda: self.inventory,
                    )
                self.assertNotIn("handoffReconciliation", self.record)
                self.assertEqual(0, self.state.get("claudeAutoResumes", 0))
                self.assertEqual(0, self.state.get("operationalCounters", {}).get("panes_resumed", 0))
                replay.assert_called_once()

    def observe(self):
        self.append_real_reply()
        self.assertTrue(d._observe_claude_replacement_external_progress(
            self.record, 1000.0, self.inventory, self.log))
        return copy.deepcopy(self.record["handoffReconciliation"])

    def test_legacy_cutover_observes_external_progress_before_any_input(self):
        self.record.update(status="cutover", kind="session", session="original",
                           objectId="$new", ownerMarker="owner", windowId="@new",
                           originalPaneId="%old", fingerprint="fp", reservedAt=900.0,
                           replacementGeometryReleasePending=True)
        self.state["claudePanes"] = {"%old": {
            "resumeAttemptFingerprint": "fp",
            "resumeAttempts": {self.UUID: {"timestamps": [900.0]}}}}
        self.append_real_reply()
        prepared = copy.deepcopy(self.record["progressObservation"])

        def tmux(argv, **kwargs):
            if argv[1] == "list-sessions":
                return 0, "$new\ttemporary\towner\n", ""
            if argv[1] == "show-options":
                return 0, "owner\n", ""
            if argv[1] == "display-message":
                return 0, "$new\t@new", ""
            raise AssertionError(argv)

        with patch.object(d, "STATE_PATH", self.state_path), \
             patch.object(d, "run_command", side_effect=tmux), \
             patch.object(d, "_run_authorized_claude_action", return_value=((0, "", ""), None)) as action, \
             patch.object(d, "_persist_claude_replacement_reservations"), \
             patch.object(d, "_claude_prompt_and_message") as replay:
            d.reconcile_claude_replacement_reservations(
                self.state, self.log, 1000.0, inventory_source=lambda: self.inventory)
            self.assertEqual("completed-recovered", self.record["status"])
            d.reconcile_claude_replacement_reservations(
                self.state, self.log, 1001.0, inventory_source=lambda: self.inventory)
        self.assertEqual("external-progress-observed", self.record["handoffReconciliation"]["status"])
        self.assertEqual("prepared", self.record["progressObservation"]["status"])
        self.assertEqual(prepared, self.record["progressObservation"])
        for field in ("handoffStatus", "handoffPending", "replacementGeometryReleasePending"):
            self.assertNotIn(field, self.record)
        self.assertNotIn("resumeAttemptFingerprint", self.state["claudePanes"]["%old"])
        self.assertNotIn(self.UUID, self.state["claudePanes"]["%old"]["resumeAttempts"])
        self.assertEqual(self.UUID, self.state["claudePanes"]["%3360"]["sessionId"])
        self.assertEqual(0, self.state.get("claudeAutoResumes", 0))
        self.assertEqual(0, self.state.get("operationalCounters", {}).get("panes_resumed", 0))
        self.assertFalse(self.state.get("operationalCounters"))
        self.assertEqual(["rename-session", "set-option"], [c.args[0][1] for c in action.call_args_list])
        self.assertTrue(all(c.args[3] == "rename" for c in action.call_args_list))
        replay.assert_not_called()

    def test_external_cutover_claim_release_commits_terminal_record_atomically(self):
        self.observe()
        self.record.update(status="cutover", kind="session", session="original",
                           originalPaneId="%old", fingerprint="fp", reservedAt=900.0,
                           handoffStatus="text-written")
        self.state["claudePanes"] = {"%old": {
            "resumeAttemptFingerprint": "fp",
            "resumeAttempts": {self.UUID: {"timestamps": [900.0]}}}}
        self.state_path.write_text(json.dumps(self.state))
        writes = []
        atomic_write = d.atomic_write

        def capture_write(path, text):
            if path == self.state_path:
                writes.append(json.loads(text))
            return atomic_write(path, text)

        with patch.object(d, "STATE_PATH", self.state_path), \
             patch.object(d, "atomic_write", side_effect=capture_write), \
             patch.object(d, "_resolve_claude_replacement", return_value=d.Resolved("found", "$new", name="original")), \
             patch.object(d, "_claude_prompt_and_message") as replay:
            self.assertTrue(d._finalize_cutover_recovery(
                self.record, self.state, self.log, 1000.0,
                inventory_source=lambda: self.inventory))
        self.assertTrue(writes)
        for saved in writes:
            pane = saved["claudePanes"]["%old"]
            if "resumeAttemptFingerprint" not in pane:
                record = saved["claudeReplacementReservations"]["interrupted-handoff"]
                self.assertEqual("completed-recovered", record["status"])
                self.assertNotIn("handoffPending", record)
                self.assertEqual("text-written", record["handoffStatus"])
                self.assertFalse(record["handoffReconciliation"]["automaticRecovery"])
        self.assertNotIn("resumeAttemptFingerprint", writes[-1]["claudePanes"]["%old"])
        replay.assert_not_called()

    def test_refused_external_cutover_and_pending_geometry_remain_owned(self):
        self.observe()
        self.record.update(status="cutover", kind="session", session="original")
        with patch.object(d, "_resolve_claude_replacement", return_value=d.Resolved("found", "$new", name="temporary")), \
             patch.object(d, "_run_authorized_claude_action", return_value=(None, type("Refusal", (), {"reason": "draft/busy"})())) as action, \
             patch.object(d, "_persist_claude_replacement_reservations"), \
             patch.object(d, "_claude_prompt_and_message") as replay:
            d.reconcile_claude_replacement_reservations(
                self.state, self.log, 1000.0, inventory_source=lambda: self.inventory)
        action.assert_called_once()
        self.assertEqual("cutover", self.record["status"])
        replay.assert_not_called()
        for status, geometry in (("cutover", False), ("completed-recovered", True)):
            self.record.update(status=status, replacementGeometryReleasePending=geometry)
            self.assertTrue(d._claude_resume_executor_needed([], self.state))
            self.assertEqual(0, d._prune_claude_replacement_reservations(
                self.state, 1000.0 + d.CLAUDE_REPLACEMENT_RESERVATION_SECONDS + 1))

    def test_cutover_rollback_priority_survives_expired_pending_handoff(self):
        self.record.update(
            status="cutover", rollbackPending=True, originalUnreadable="timeout",
            originalAgentPid="2301200", originalAgentStartedAt=400.0,
        )
        self.record["progressObservation"]["startedAt"] = 1.0
        with patch.object(d, "_reconcile_unreadable_original_cutover", return_value=(True, 1)) as rollback, \
             patch.object(d, "_finalize_cutover_recovery") as finalize, \
             patch.object(d, "_reconcile_completed_claude_handoff") as replay:
            self.assertEqual(1, d.reconcile_claude_replacement_reservations(
                self.state, self.log, 1000.0, inventory_source=lambda: self.inventory,
            ))
        rollback.assert_called_once()
        finalize.assert_not_called()
        replay.assert_not_called()

    def test_nonexternal_cutover_pending_handoff_finalizes_without_replay(self):
        self.record.update(status="cutover", originalAgentPid="2301200", originalAgentStartedAt=400.0)
        with patch.object(d, "_finalize_cutover_recovery", return_value=True) as finalize, \
             patch.object(d, "_reconcile_completed_claude_handoff") as replay:
            d.reconcile_claude_replacement_reservations(
                self.state, self.log, 1000.0, inventory_source=lambda: self.inventory,
            )
        finalize.assert_called_once()
        replay.assert_not_called()

    def test_sent_or_submitting_cutover_finalizes_without_external_replay(self):
        for handoff_status in ("sent", "submitting"):
            with self.subTest(handoff_status=handoff_status):
                self.setUp()
                self.addCleanup(self.temp.cleanup)
                self.record.update(status="cutover", handoffStatus=handoff_status)
                with patch.object(d, "_finalize_cutover_recovery", return_value=True) as finalize, \
                     patch.object(d, "_reconcile_completed_claude_handoff") as replay:
                    d.reconcile_claude_replacement_reservations(
                        self.state, self.log, 1000.0, inventory_source=lambda: self.inventory,
                    )
                finalize.assert_called_once()
                replay.assert_not_called()

    def test_text_written_handoff_with_actual_progress_is_external_not_automatic(self):
        self.record["handoffStatus"] = "text-written"
        self.append_real_reply()
        with patch.object(d, "STATE_PATH", self.state_path), \
             patch.object(d, "_persist_claude_replacement_reservations"), \
             patch.object(d, "_claude_prompt_and_message") as replay:
            d.reconcile_claude_replacement_reservations(
                self.state, self.log, 1000.0, inventory_source=lambda: self.inventory,
            )
        self.assertEqual("external-progress-observed", self.record["handoffReconciliation"]["status"])
        self.assertFalse(self.record["handoffReconciliation"]["automaticRecovery"])
        self.assertEqual(0, self.state.get("claudeAutoResumes", 0))
        replay.assert_not_called()

    def test_malformed_marker_is_repaired_by_exact_new_proof(self):
        self.record["handoffReconciliation"] = {"status": "external-progress-observed"}
        self.observe()
        self.assertTrue(d._claude_external_progress_observed(self.record))

    def test_malformed_marker_without_new_proof_keeps_existing_writer_guards(self):
        self.record["handoffReconciliation"] = {
            "status": "external-progress-observed", "automaticRecovery": False}
        with patch.object(d, "_claude_prompt_and_message", return_value=False) as writer, \
             patch.object(d, "_persist_claude_replacement_reservations"):
            d.reconcile_claude_replacement_reservations(
                self.state, self.log, 1000.0, inventory_source=lambda: self.inventory)
        writer.assert_called_once()
        self.assertTrue(self.record["handoffPending"])
        self.assertEqual("prepared", self.record["progressObservation"]["status"])
        self.assertNotIn("handoffStatus", self.record)
        self.assertTrue(d._claude_resume_executor_needed([], self.state))

    def test_completed_external_receipt_uses_existing_retention_without_churn(self):
        self.observe()
        self.record["completedAt"] = 1000.0
        self.assertFalse(d._claude_resume_executor_needed([], self.state))
        self.assertEqual(0, d._prune_claude_replacement_reservations(self.state, 1001.0))
        self.assertEqual(1, d._prune_claude_replacement_reservations(
            self.state, 1000.0 + d.CLAUDE_REPLACEMENT_RESERVATION_SECONDS + 1))

    def test_external_receipt_survives_exact_attempt_merges_only(self):
        receipt = self.observe()
        observed = copy.deepcopy(self.record)
        stale = copy.deepcopy(observed)
        stale.pop("handoffReconciliation")
        stale["completedAt"] = 1100.0
        key = self.record["attemptId"]
        for merge in (d._preserve_committed_claude_replacements,
                      lambda memory, disk: d.merge_control_owned_state(
                          {"claudeReplacementReservations": memory},
                          {"claudeReplacementReservations": disk})):
            for mem, persisted in ((stale, observed), (observed, stale)):
                memory, disk = {key: copy.deepcopy(mem)}, {key: copy.deepcopy(persisted)}
                merge(memory, disk)
                self.assertEqual(receipt, memory[key]["handoffReconciliation"])
                self.assertEqual("prepared", memory[key]["progressObservation"]["status"])
            for field, value in (("attemptId", "other"), ("sessionId", "other"),
                                 ("replacementAgentPid", "999"),
                                 ("replacementAgentStartedAt", 502.0),
                                 ("targetHome", "/other")):
                with self.subTest(field=field):
                    changed = copy.deepcopy(stale)
                    changed[field] = value
                    memory = {key: copy.deepcopy(observed)}
                    merge(memory, {key: changed})
                    self.assertNotIn("handoffReconciliation", memory[key])
                    memory = {key: copy.deepcopy(changed)}
                    d._preserve_committed_claude_replacements(memory, {key: observed})
                    self.assertNotIn("handoffReconciliation", memory[key])

    def test_persistence_merge_preserves_external_receipt_in_private_root(self):
        receipt = self.observe()
        stale = copy.deepcopy(self.state)
        stale["claudeReplacementReservations"]["interrupted-handoff"].pop("handoffReconciliation")
        stale["claudeReplacementReservations"]["interrupted-handoff"]["completedAt"] = 1100.0
        self.state_path.write_text(json.dumps(stale))
        with patch.object(d, "STATE_PATH", self.state_path):
            d._persist_claude_replacement_reservations(self.state, None)
        persisted = json.loads(self.state_path.read_text())
        self.assertEqual(receipt, persisted["claudeReplacementReservations"]["interrupted-handoff"]["handoffReconciliation"])

    def test_health_binds_external_receipt_to_the_prepared_checkpoint(self):
        self.record["expectedModel"] = "claude-opus-5"
        self.append_real_reply()
        with patch.object(d, "STATE_PATH", self.state_path), \
             patch.object(d, "_persist_claude_replacement_reservations"):
            d.reconcile_claude_replacement_reservations(
                self.state, self.log, 1000.0, inventory_source=lambda: self.inventory,
            )
        self.assertFalse(any(item["kind"] == "continuation-unconfirmed"
                             for item in assess(self.state, None, 1000.0, 1000.0)))
        for name, mutate in (
            ("marker-only", lambda item: item.update(handoffReconciliation={"status": "external-progress-observed", "automaticRecovery": False})),
            ("wrong-uuid", lambda item: item["handoffReconciliation"].update(sessionId="other")),
            ("both-births-missing", lambda item: (
                item.pop("replacementAgentStartedAt", None),
                item["handoffReconciliation"].pop("agentStartedAt", None))),
            ("before-checkpoint", lambda item: item["handoffReconciliation"].update(progressAt=1.0)),
            ("wrong-transcript", lambda item: item["handoffReconciliation"]["transcript"].update(offset=1)),
            ("future-observation", lambda item: item["handoffReconciliation"].update(observedAt=1361.0)),
            ("nan-proof", lambda item: item["progressObservation"].update(startedAt=float("nan"))),
            ("wrong-model", lambda item: item["handoffReconciliation"].update(model="claude-fable-5-1")),
            ("unknown-proof", lambda item: item["progressObservation"].update(device="unknown")),
        ):
            with self.subTest(name=name):
                state = copy.deepcopy(self.state)
                mutate(state["claudeReplacementReservations"]["interrupted-handoff"])
                with patch.object(d.time, "time", return_value=1300.0):
                    self.assertFalse(d._claude_external_progress_observed(state["claudeReplacementReservations"]["interrupted-handoff"]))
                    self.assertTrue(d._claude_resume_executor_needed([], state))
                    self.assertEqual(0, d._prune_claude_replacement_reservations(
                        state, 1000.0 + d.CLAUDE_REPLACEMENT_RESERVATION_SECONDS + 1))
                self.assertTrue(any(item["kind"] == "continuation-unconfirmed"
                                    for item in assess(state, None, 1300.0, 1300.0)))

    def test_departed_pane_without_response_keeps_continuation_unconfirmed(self):
        self.record.update(originalAgentPid="2301200", originalAgentStartedAt=400.0)
        self.state["claudePaneScan"] = {
            "at": 1299.0, "listed": True, "panes": [], "capturedPanes": [],
            "inventoryComplete": True, "processes": [],
        }
        self.assertTrue(any(item["kind"] == "continuation-unconfirmed"
                             for item in assess(self.state, None, 1300.0, 1300.0)))
        self.assertNotIn("handoffReconciliation", self.record)
        self.assertEqual("prepared", self.record["progressObservation"]["status"])

    def test_partial_stale_or_unknown_inventory_cannot_retire_liveness_alert(self):
        for scan in (
            {"at": 1299.0, "listed": True, "panes": ["%3360"], "capturedPanes": []},
            {"at": 600.0, "listed": True, "panes": [], "capturedPanes": []},
            {"at": 1299.0, "listed": False, "panes": [], "capturedPanes": []},
            {"at": 1299.0, "listed": True, "panes": [], "capturedPanes": [],
             "inventoryComplete": True, "processes": [{"pid": "2301200", "startedAt": 400.0,
                                                           "sessionIds": []}]},
        ):
            with self.subTest(scan=scan):
                if "processes" in scan:
                    self.record.update(originalAgentPid="2301200", originalAgentStartedAt=400.0)
                else:
                    self.record.pop("originalAgentPid", None)
                    self.record.pop("originalAgentStartedAt", None)
                self.state["claudePaneScan"] = scan
                self.assertTrue(any(item["kind"] == "continuation-unconfirmed"
                                    for item in assess(self.state, None, 1300.0, 1300.0)))

    def test_malformed_external_observation_cannot_retire_liveness_alert(self):
        self.record["handoffReconciliation"] = {
            "status": "external-progress-observed", "automaticRecovery": False,
            "sessionId": self.UUID, "agentPid": "2301254", "agentStartedAt": 501.0,
            "model": "claude-opus-5", "messageId": "msg_external", "progressAt": 901.0,
            "transcript": {},
        }
        self.assertTrue(any(item["kind"] == "continuation-unconfirmed"
                            for item in assess(self.state, None, 1300.0, 1300.0)))

    def test_exact_progress_does_not_erase_retained_capacity_evidence(self):
        state = {
            "updatedAt": 1000.0,
            "claudePaneScan": {
                "at": 999.0, "listed": True, "panes": ["%old"],
                "capturedPanes": ["%old"],
            },
            "claudePanes": {
                "%old": {"lastCaptureAt": 999.0, "wallRecoveryObligation": {
                    "status": "resolved", "sessionId": self.UUID,
                    "agentPid": "2301200", "agentStartedAt": 400.0,
                    "progressAgentPid": "2301254", "progressAgentStartedAt": 501.0,
                    "progressAt": 950.0,
                }},
            },
            "providers": {"claude": {"walled": {"/claude-a": {
                "pane": "%old", "session": self.UUID, "agentPid": "2301200",
                "agentStartedAt": 400.0, "observedAt": 600.0,
            }}}},
            "claudeReplacementReservations": {"one": {
                "sessionId": self.UUID,
                "originalAgentPid": "2301200", "originalAgentStartedAt": 400.0,
                "replacementAgentPid": "2301254", "replacementAgentStartedAt": 501.0,
                "progressObservation": {
                    "status": "confirmed", "sessionId": self.UUID,
                    "messageId": "msg_verified", "model": "claude-opus-5",
                    "progressObservedAt": 999.0,
                },
            }},
        }
        self.assertIn("claude-wall:/claude-a", {
            issue["key"] for issue in assess(state, None, 1000.0, 1000.0)
        })
        state["claudeReplacementReservations"]["one"]["originalAgentStartedAt"] = 401.0
        self.assertIn("claude-wall:/claude-a", {
            issue["key"] for issue in assess(state, None, 1000.0, 1000.0)
        })
        state["claudeReplacementReservations"]["one"].update(originalAgentStartedAt=400.0)
        state["claudeReplacementReservations"]["one"]["progressObservation"]["sessionId"] = "other"
        self.assertIn("claude-wall:/claude-a", {
            issue["key"] for issue in assess(state, None, 1000.0, 1000.0)
        })


if __name__ == "__main__":
    unittest.main()
