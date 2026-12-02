"""Durable retry boundaries for completed Claude handoff reservations."""
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
import sys


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "daemon"))
import subswitchd as d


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


class ClaudeHandoffLifecycleTests(unittest.TestCase):
    UUID = "123e4567-e89b-12d3-a456-426614174000"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.log = d.Log(Path(self.tmp.name) / "daemon.log")
        self.record = {
            "attemptId": "handoff-r2", "status": "completed-with-note",
            "completedAt": 100.0, "completionNote": "handoff message failed after cutover",
            "handoffPending": True, "sessionId": self.UUID,
            "targetHome": "/claude/target", "originalPaneId": "%old",
            "paneId": "%new", "replacementPanePid": "11",
            "replacementAgentPid": "22", "replacementAgentStartedAt": 50.0,
            "progressObservation": {"status": "prepared"},
        }
        self.transcript=Path(self.tmp.name)/"transcript.jsonl"
        self.transcript.write_text("")
        info=self.transcript.stat()
        self.record["progressObservation"].update(transcriptPath=str(self.transcript),
            device=info.st_dev,inode=info.st_ino,offset=0,startedAt=time.time())
        self.state = {"claudeReplacementReservations": {"handoff-r2": self.record}}
        self.inventory = {}
        self.ready = d.ClaudeResumeReadiness(
            prompt_present=True, bare_prompt=True, spinner_absent=True,
            background_pending=False, expected_wall_current=True,
            pane_pid_pinned=True, agent_pid_pinned=True,
            agent_start_pinned=True, no_direct_children=True,
            target_home_exact=True, uuid_holder_in_pane_tree=True, pane_alive=True,
        )

    def _authorized(self, kind=""):
        return d.ClaudeActionAuthorization(
            True, 0.0, kind, "bare-prompt", "", self.ready,
        )

    def _reconcile(self):
        return d.reconcile_claude_replacement_reservations(
            self.state, self.log, now=200.0, inventory_source=lambda: self.inventory,
        )

    def test_persisted_completed_note_retries_known_unsent_text_then_enter(self):
        # A refused text write used to erase handoffStatus, so persisted records
        # have no status despite being safely retryable through handoffPending.
        self.record.pop("handoffStatus", None)
        self.assertTrue(d._claude_resume_executor_needed([], self.state))
        self.assertEqual(0, d._prune_claude_replacement_reservations(self.state, 10_000.0))
        calls = []

        def action(_argv, _pane, _wall, kind, **_kwargs):
            calls.append(kind)
            return (0, "", ""), self._authorized(kind)

        with patch.object(d, "_persist_claude_replacement_reservations"), \
             patch.object(d, "_authorize_claude_action", return_value=self._authorized("observe")), \
             patch.object(d, "_run_authorized_claude_action", side_effect=action):
            self._reconcile()

        self.assertEqual(["handoff", "handoff-submit"], calls)
        self.assertEqual("sent", self.record["handoffStatus"])
        self.assertNotIn("handoffPending", self.record)
        self.assertEqual("completed", self.record["status"])

    def test_persisted_completed_note_retries_known_unsent_enter_only(self):
        self.record["handoffStatus"] = "text-written"
        calls = []

        def action(_argv, _pane, _wall, kind, **_kwargs):
            calls.append(kind)
            return (0, "", ""), self._authorized(kind)

        with patch.object(d, "_persist_claude_replacement_reservations"), \
             patch.object(d, "_run_authorized_claude_action", side_effect=action):
            self._reconcile()

        self.assertEqual(["handoff-submit"], calls)
        self.assertEqual("sent", self.record["handoffStatus"])
        self.assertNotIn("handoffPending", self.record)
        self.assertEqual("completed", self.record["status"])

    def test_changed_user_identity_refuses_retry_before_any_submit(self):
        self.record["handoffStatus"] = "text-written"
        refused = d.ClaudeActionAuthorization(
            False, 0.0, "handoff-submit", "bare-prompt", "agent identity changed", self.ready,
        )
        with patch.object(d, "run_command", side_effect=AssertionError("must not send keys")), \
             patch.object(d, "_persist_claude_replacement_reservations"), \
             patch.object(d, "_authorize_claude_action", return_value=refused):
            self._reconcile()

        self.assertEqual("text-written", self.record["handoffStatus"])
        self.assertTrue(self.record["handoffPending"])
        self.assertEqual("completed-with-note", self.record["status"])

    def test_uncertain_delivery_is_never_replayed_by_reconciliation(self):
        for status in ("text-prepared", "submitting"):
            with self.subTest(status=status):
                self.record["handoffStatus"] = status
                with patch.object(d, "_claude_prompt_and_message") as handoff:
                    self._reconcile()
                handoff.assert_not_called()
                self.assertEqual(status, self.record["handoffStatus"])
                self.assertTrue(self.record["handoffPending"])
                self.assertEqual("completed-with-note", self.record["status"])

    def test_unproven_legacy_absent_status_cannot_authorize_retry(self):
        self.record.pop("progressObservation")
        with patch.object(d,"_claude_prompt_and_message") as handoff:
            self._reconcile()
        handoff.assert_not_called()

    def test_pending_known_unsent_is_retained_and_reported_after_restart(self):
        from health import assess
        self.state['updatedAt']=1000.0
        self.assertTrue(d._claude_resume_executor_needed([],self.state))
        d._prune_claude_replacement_reservations(self.state,1000000.0)
        self.assertIn('handoff-r2',self.state['claudeReplacementReservations'])
        issue=next(x for x in assess(self.state,None,1000.0,1000.0)
                   if x['kind']=='continuation-unconfirmed')
        self.assertEqual(self.UUID,issue['sessionId'])

    def test_delayed_retry_cannot_continue_after_user_work_or_deadline(self):
        for change in ('new-turn','expired'):
            with self.subTest(change=change):
                self.record['handoffStatus']='text-written'
                self.transcript.write_text('')
                self.record['progressObservation']['startedAt']=time.time()
                if change=='new-turn':
                    self.transcript.write_text('{"type":"user","message":"new work"}\n')
                else:
                    self.record['progressObservation']['startedAt']-=3600
                with patch.object(d,'_run_authorized_claude_action',side_effect=AssertionError('stale retry dispatched')) as dispatch:
                    self._reconcile()
                dispatch.assert_not_called()
                self.assertEqual('text-written',self.record['handoffStatus'])

    def test_shutdown_bookkeeping_does_not_prevent_unsent_handoff(self):
        import json
        self.transcript.write_text("".join(json.dumps({"type": kind, "sessionId": self.UUID})+"\n"
            for kind in ("last-prompt", "bridge-session", "cost-state")))
        self.record["handoffStatus"] = "text-written"
        with patch.object(d, "_persist_claude_replacement_reservations"), \
             patch.object(d, "_run_authorized_claude_action", return_value=((0,"",""),self._authorized())) as dispatch:
            self._reconcile()
        self.assertEqual(1, dispatch.call_count)
        self.assertEqual("sent", self.record["handoffStatus"])

    def test_native_artifact_bookkeeping_allows_first_handoff(self):
        import json
        self.transcript.write_text("".join(
            json.dumps({"type": kind, "sessionId": self.UUID, "v": 1, "artifacts": {}}) + "\n"
            for kind in ("artifact-autoreact-ledger", "artifact-comment-monitor")))
        calls = []
        def action(_argv, _pane, _wall, kind, **_kwargs):
            calls.append(kind)
            return (0, "", ""), self._authorized(kind)
        with patch.object(d, "_persist_claude_replacement_reservations"), \
             patch.object(d, "_authorize_claude_action", return_value=self._authorized("observe")), \
             patch.object(d, "_run_authorized_claude_action", side_effect=action):
            self._reconcile()
        self.assertEqual(["handoff", "handoff-submit"], calls)
        self.assertEqual("sent", self.record["handoffStatus"])

    def test_bookkeeping_exception_rejects_unknown_partial_and_wrong_session(self):
        import json
        rows = [json.dumps({"type":"artifact-comment-monitor","sessionId":"another"})+"\n",
                json.dumps({"type":"artifact-autoreact-ledger","sessionId":self.UUID})+"\n"+json.dumps({"type":"user","sessionId":self.UUID})+"\n",
                json.dumps({"type":"cost-state","sessionId":"another"})+"\n",
                json.dumps({"type":"assistant","sessionId":self.UUID})+"\n",
                json.dumps({"type":"cost-state","sessionId":self.UUID}),
                "{}\n", "broken\n"]
        for row in rows:
            with self.subTest(row=row):
                self.transcript.write_text(row)
                self.record["handoffStatus"] = "text-written"
                with patch.object(d,"_run_authorized_claude_action") as dispatch:
                    self._reconcile()
                dispatch.assert_not_called()
