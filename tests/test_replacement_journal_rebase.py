import copy
import json
from unittest.mock import patch
from tests.test_subswitchd_unit import SubswitchdTestCase

class ReplacementJournalRebaseTests(SubswitchdTestCase):
    def records(self):
        stale = {"attemptId":"canary", "status":"created", "reservedAt":10, "ownerMarker":"owner", "name":"test", "replacementStartedAt":10}
        completed = dict(stale, status="completed", cutoverAt=20, completedAt=25, paneId="%test")
        return stale, completed

    def test_collection_merge_keeps_completed_cutover_and_never_reaps_it(self):
        stale, completed = self.records()
        state = self.daemon.default_state()
        state["claudeReplacementReservations"] = {"canary":stale}
        disk = self.daemon.default_state()
        disk["claudeReplacementReservations"] = {"canary":completed}
        self.daemon.merge_control_owned_state(state,disk)
        self.assertIs(stale,state["claudeReplacementReservations"]["canary"])
        self.assertEqual(completed,stale)
        with patch.object(self.daemon, "_cleanup_named_claude_replacement") as cleanup:
            self.daemon.reconcile_claude_replacement_reservations(state,self.log,now=500,inventory_source=lambda:{})
        cleanup.assert_not_called()

    def test_stale_executor_persistence_cannot_reopen_another_completed_attempt(self):
        stale, completed = self.records()
        disk=self.daemon.default_state();disk["claudeReplacementReservations"]={"canary":completed}
        self.daemon.atomic_write(self.daemon.STATE_PATH,json.dumps(disk))
        state=self.daemon.default_state();state["claudeReplacementReservations"]={"canary":stale}
        self.daemon._persist_claude_replacement_reservations(state,None)
        result=json.loads(self.daemon.STATE_PATH.read_text())
        self.assertEqual(completed,result["claudeReplacementReservations"]["canary"])

    def test_own_new_cutover_and_verified_rollback_are_not_discarded(self):
        stale, completed=self.records()
        cutover=dict(completed,status="cutover");cutover.pop("completedAt")
        memory={"canary":copy.deepcopy(cutover)}
        self.daemon._preserve_committed_claude_replacements(memory,{"canary":stale})
        self.assertEqual("cutover",memory["canary"]["status"])
        rollback=dict(cutover,status="created",rollbackPending=True)
        memory={"canary":rollback}
        self.daemon._preserve_committed_claude_replacements(memory,{"canary":cutover})
        self.assertTrue(memory["canary"]["rollbackPending"])
