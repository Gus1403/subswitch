"""A replacement launch/Enter is not proof that the conversation worked."""
import importlib
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'daemon'))
import subswitchd as d


class ReplacementProgressTests(unittest.TestCase):
    UUID = '123e4567-e89b-12d3-a456-426614174000'

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / 'home'
        self.path = self.home / 'projects' / '-work' / (self.UUID + '.jsonl')
        self.path.parent.mkdir(parents=True)
        self.path.write_text('')
        self.log = d.Log(self.root / 'log')
        self.record = {'attemptId': 'one', 'sessionId': self.UUID, 'targetHome': str(self.home),
                       'originalPaneId': '%1', 'paneId': '%2', 'replacementAgentPid': '22',
                       'replacementAgentStartedAt': 50.0, 'replacementPanePid': '11'}
        self.state = {'claudeReplacementReservations': {'one': self.record}}
        self.inventory = {'11': {'argv': ['bash'], 'executable': '/bin/bash', 'parent': '1'},
                          '22': {'argv': ['claude', '--resume', self.UUID], 'executable': '/usr/bin/claude',
                                 'environment': ['CLAUDE_CONFIG_DIR=' + str(self.home)], 'parent': '11', 'start_time': 50.0}}

    def append(self, **overrides):
        e = {'type': 'assistant', 'timestamp': '2026-09-11T15:30:01Z', 'sessionId': self.UUID,
             'message': {'role': 'assistant', 'model': 'claude-fable-5-1', 'id': 'msg_real',
                         'content': [{'type': 'text', 'text': 'Actual completed response.'}]}}
        e.update(overrides)
        with self.path.open('a') as f:f.write(json.dumps(e) + '\n')

    def prepare(self):
        self.assertTrue(d._prepare_claude_replacement_progress(self.record, 1789140600.0))
        self.record['handoffStatus'] = 'sent'

    def confirm(self):
        return d._confirm_claude_replacement_progress(self.record, self.state, 1789140602.0,
                                                     self.log, self.inventory)

    def scan_current_rejection(self, evidence, holder_epoch=1.0):
        listing = '%1\t11\tclaude\t0\twork\t0\t/tmp\t@1\t$1\tclaude\n'
        with patch.object(d, 'run_command', side_effect=[
                (0, listing, ''), (0, 'idle', '')]), \
                patch.object(d, '_pane_claude_info', return_value={
                    'home': str(self.home), 'claudePid': '22',
                    'pids': ['22'], 'directChildPids': [],
                }), \
                patch.object(d, 'claude_live_uuid', return_value=('argv', self.UUID)), \
                patch.object(d, '_claude_exact_transcript', return_value=self.path), \
                patch.object(d, 'refresh_forge_registry'), \
                patch.object(d, '_claude_transcript_evidence', return_value=evidence), \
                patch.object(d, '_proc_start_epoch', return_value=holder_epoch), \
                patch.object(d, '_locked_verified_claude_profile', return_value={'verified': True}):
            return d.scan_claude_panes(
                self.state, 1789140602.0, self.log,
                inventory_source=lambda: self.inventory,
                config={'homes': [str(self.home)]},
            )

    def test_preexisting_reply_and_submit_without_work_are_not_success(self):
        self.append(); self.prepare()
        self.assertFalse(self.confirm())
        self.assertEqual(0, self.state.get('operationalCounters', {}).get('panes_resumed', 0))

    def test_new_real_reply_confirms_once_and_survives_serialization(self):
        self.prepare(); self.append()
        self.state = json.loads(json.dumps(self.state)); self.record = self.state['claudeReplacementReservations']['one']
        self.assertTrue(self.confirm()); self.assertFalse(self.confirm())
        self.assertEqual(1, self.state['operationalCounters']['panes_resumed'])
        self.assertEqual('confirmed', self.record['progressObservation']['status'])

    def test_same_pid_confirmation_reopens_only_a_later_current_rejection(self):
        """The confirmation producer must feed the same-holder rejection gate."""

        old_digest, recovered_digest = 'a' * 64, 'b' * 64
        self.state['claudeLaneBindings'] = {
            str(self.home): {
                'digest': recovered_digest, 'accessTokenDigest': 'c' * 64,
                'credentialChangedAt': 1789140599.0,
            },
        }
        # A credential exchange can retain the PID.  The producer below, not
        # the fixture, creates the resolved/progress-holder receipt.
        self.state['claudePanes'] = {'%1': {
            'boundHome': str(self.home), 'accountDigest': old_digest,
            'wallHome': str(self.home), 'wallFingerprint': 'old-wall',
            'wallSessionId': self.UUID, 'wallAgentPid': '22',
            'wallAgentStartedAt': 50.0,
            'wallRecoveryObligation': {
                'sessionId': self.UUID, 'agentPid': '22', 'agentStartedAt': 50.0,
                'hitAt': 1789140500.0, 'status': 'open',
            },
        }}
        self.prepare(); self.append()
        self.assertTrue(self.confirm())
        obligation = self.state['claudePanes']['%1']['wallRecoveryObligation']
        self.assertEqual('resolved', obligation['status'])
        self.assertEqual(('22', 50.0), (
            obligation['progressAgentPid'], obligation['progressAgentStartedAt'],
        ))

        evidence = {
            'wallAt': 1789140601.5, 'wallTimestamp': '2026-09-11T15:30:01.500000Z',
            'wallModel': '<synthetic>', 'wallKind': 'fable',
            'wallStatus': "You've reached your Fable limit.",
            'structuredQuota': False, 'progress': False,
            'latestUserAt': 1789140601.2,
        }
        # Imported source history precedes the producer's exact progress
        # receipt.  It must remain suppressed even on the same PID.
        self.assertEqual([], self.scan_current_rejection(dict(
            evidence, wallAt=1789140600.5, latestUserAt=1789140600.4,
        )))
        self.assertEqual([], self.scan_current_rejection(
            evidence, holder_epoch=1789140601.8,
        ))
        hits = self.scan_current_rejection(evidence)

        self.assertEqual(1, len(hits))
        self.assertTrue(hits[0]['currentProviderRejection'])
        self.assertEqual(recovered_digest, hits[0]['accountDigest'])

        # A second observed UUID holder makes the shared transcript
        # unattributable.  It must not inherit the first holder's rejection.
        self.state['claudePanes']['%foreign'] = {
            'registryUuid': self.UUID, 'agentPid': '23', 'agentStartedAt': 51.0,
        }
        self.assertEqual([], self.scan_current_rejection(evidence))

    def test_unrelated_linked_tmux_view_does_not_block_original_identity_check(self):
        rows='$1\t@1\t%1\t11\t0\n$2\t@2\t%other\t99\t0\n$3\t@2\t%other\t99\t0\n'
        rec=dict(self.record,originalPanePid='11',originalAgentPid='22',originalAgentStartedAt=50.0)
        ready=d.ClaudeResumeReadiness(prompt_present=True,bare_prompt=True,spinner_absent=True,
            background_pending=False,expected_wall_current=True,pane_pid_pinned=True,agent_pid_pinned=True,
            agent_start_pinned=True,no_direct_children=True,target_home_exact=True,uuid_holder_in_pane_tree=True,pane_alive=True)
        with patch.object(d,'run_command',side_effect=[(0,rows,''),(0,'❯\n','')]), \
             patch.object(d,'_claude_resume_readiness',return_value=ready):
            status,_=d._reverify_original_claude_pane(rec,{'home':str(self.home)},self.UUID,
                                                    lambda:self.inventory,self.log)
        self.assertEqual('alive',status)
        # The ORIGINAL linked pane needs preservation of all views; do not
        # silently choose one container for a destructive cutover.
        with patch.object(d,'run_command',return_value=(0,rows+'$4\t@1\t%1\t11\t0\n','')):
            status,_=d._reverify_original_claude_pane(rec,{'home':str(self.home)},self.UUID,
                                                    lambda:self.inventory,self.log)
        self.assertEqual('unreadable',status)

    def test_reconciliation_persists_progress_and_resolution_atomically(self):
        self.prepare(); self.append()
        self.record['status']='completed'
        self.state['claudePanes']={'%1':{'wallRecoveryObligation':{
            'status':'open','sessionId':self.UUID,'hitAt':1789140500.0}}}
        target=self.root/'state.json';target.write_text(json.dumps(self.state))
        writes=[];real_write=d.atomic_write
        def record_write(path,content):
            if Path(path)==target:
                writes.append(json.loads(content))
            return real_write(path,content)
        with patch.object(d,'STATE_PATH',target), \
             patch.object(d,'acquire_control_lock',return_value=None), \
             patch.object(d,'release_control_lock'), \
             patch.object(d,'atomic_write',side_effect=record_write):
            d.reconcile_claude_replacement_reservations(self.state,self.log,1789140602.0,
                                                      inventory_source=lambda:self.inventory)
        confirmed=[x for x in writes if x['claudeReplacementReservations']['one']
                   ['progressObservation']['status']=='confirmed']
        self.assertTrue(confirmed)
        for saved in confirmed:
            self.assertEqual(1,saved['operationalCounters']['panes_resumed'])
            self.assertEqual(1,saved['claudeAutoResumes'])
            self.assertEqual('resolved',saved['claudePanes']['%1']['wallRecoveryObligation']['status'])

    def test_recovery_resolves_only_its_exact_session_obligation(self):
        self.state['claudePanes'] = {'%1': {'wallRecoveryObligation': {
            'status': 'open', 'sessionId': self.UUID, 'hitAt': 1789140500.0}},
            '%other': {'wallRecoveryObligation': {'status': 'open', 'sessionId': 'other', 'hitAt': 1.0}}}
        self.prepare(); self.append(); self.assertTrue(self.confirm())
        self.assertEqual('resolved',self.state['claudePanes']['%1']['wallRecoveryObligation']['status'])
        self.assertEqual('open',self.state['claudePanes']['%other']['wallRecoveryObligation']['status'])

    def test_rescued_new_process_resolves_persisted_old_pane_obligation(self):
        self.state['claudePanes'] = {'%old': {'wallRecoveryObligation': {
            'status': 'open', 'sessionId': self.UUID, 'hitAt': 1789140500.0,
            'agentPid': 'old', 'agentStartedAt': 1.0}}}
        hit={'sessionId':self.UUID,'agentPid':'22','agentStartedAt':50.0,'jsonlPath':str(self.path)}
        self.append(timestamp='2026-09-10T15:30:01Z')
        d._reconcile_claude_session_progress(self.state,hit,self.inventory,1789140602.0)
        self.assertEqual('open',self.state['claudePanes']['%old']['wallRecoveryObligation']['status'])
        self.append(); self.inventory['23']=dict(self.inventory['22'])
        d._reconcile_claude_session_progress(self.state,hit,self.inventory,1789140602.0)
        self.assertEqual('open',self.state['claudePanes']['%old']['wallRecoveryObligation']['status'])
        del self.inventory['23']
        d._reconcile_claude_session_progress(self.state,hit,self.inventory,1789140602.0)
        self.assertEqual('resolved',self.state['claudePanes']['%old']['wallRecoveryObligation']['status'])

    def test_synthetic_limit_and_thinking_only_do_not_confirm(self):
        self.prepare()
        self.append(isApiErrorMessage=True, message={'role':'assistant', 'model':'<synthetic>', 'content':[{'type':'text','text':"You've reached your Fable limit."}]})
        self.append(message={'role':'assistant', 'model':'claude-fable-5-1','id':'msg_think','content':[{'type':'thinking','thinking':'working'}]})
        self.assertFalse(self.confirm())

    def test_malformed_event_ledger_is_reported_not_healthy_or_crashed(self):
        from health import assess
        issues=assess({'updatedAt':1000.0,'operationalEvents':None},None,1000.0,1000.0)
        self.assertTrue(any(x['kind']=='state-unreadable' and x['owner']=='engineering' for x in issues))

    def test_known_unsent_enter_retries_only_the_owned_draft(self):
        from unittest.mock import Mock
        self.prepare();self.record['handoffStatus']='text-written'
        self.record['progressObservation']['startedAt']=time.time()
        with patch.object(d,'_persist_claude_replacement_reservations'), \
             patch.object(d,'_run_authorized_claude_action',return_value=(None,Mock(reason='draft changed'))) as action:
            self.assertFalse(d._claude_prompt_and_message('%2',self.log,reservation=self.record,
                             state=self.state,inventory_source=lambda:self.inventory))
        self.assertEqual('text-written',self.record['handoffStatus'])
        self.assertEqual('handoff-submit',action.call_args.args[3])
        self.assertEqual(d.CLAUDE_RESUME_MESSAGE,action.call_args.kwargs['expected']['ownedDraft'])
        with patch.object(d,'_persist_claude_replacement_reservations'), \
             patch.object(d,'_run_authorized_claude_action',return_value=((0,'',''),Mock())) as action:
            self.assertTrue(d._claude_prompt_and_message('%2',self.log,reservation=self.record,
                             state=self.state,inventory_source=lambda:self.inventory))
        self.assertEqual(1,action.call_count);self.assertEqual('sent',self.record['handoffStatus'])

    def test_nested_api_error_and_sidechain_are_not_recovery(self):
        self.prepare()
        for field in ('isApiErrorMessage','isSidechain'):
            self.append(message={'role':'assistant','model':'claude-fable-5-1','id':'msg_error',field:True,
                                 'content':[{'type':'text','text':'request failed'}]})
            self.assertFalse(self.confirm())

    def test_global_home_checkpoint_uses_physical_default_home(self):
        global_home=self.root/'.claude';global_home.symlink_to(self.home,target_is_directory=True)
        self.record['targetHome']='active-global'
        with patch.object(d.Path,'home',return_value=self.root):
            self.prepare();self.append();self.assertTrue(self.confirm())

    def test_different_model_output_does_not_confirm_preserved_model(self):
        self.record['expectedModel']='claude-fable-5-1'; self.prepare()
        self.append(message={'role':'assistant','model':'claude-opus-5','id':'msg_other',
                             'content':[{'type':'text','text':'wrong model'}]})
        self.assertFalse(self.confirm())
        self.append(); self.assertTrue(self.confirm())

    def test_process_birth_change_duplicate_and_wrong_uuid_do_not_confirm(self):
        self.prepare(); self.append()
        self.inventory['22']['start_time'] = 51.0
        self.assertFalse(self.confirm()); self.inventory['22']['start_time'] = 50.0
        self.inventory['23'] = dict(self.inventory['22'])
        self.assertFalse(self.confirm()); del self.inventory['23']
        self.path.write_text(''); self.append(sessionId='223e4567-e89b-12d3-a456-426614174000')
        self.assertFalse(self.confirm())

    def test_replaced_transcript_and_historical_timestamp_do_not_confirm(self):
        self.prepare(); self.append(timestamp='2026-09-10T15:30:01Z')
        self.assertFalse(self.confirm())
        old=self.path.with_suffix('.old'); self.path.rename(old); self.path.write_text(''); self.append()
        self.assertFalse(self.confirm())

    def test_resolved_receipt_cannot_hide_a_newer_duplicate_holder(self):
        holder = {'pane': '%new', 'agentPid': '22', 'agentStartedAt': 50.0}
        prior = {'registryUuid': self.UUID, 'agentPid': '99', 'agentStartedAt': 99.0,
                 'wallRecoveryObligation': {'status': 'resolved', 'sessionId': self.UUID,
                                           'progressAgentPid': '22', 'progressAgentStartedAt': 50.0}}
        self.state['claudePanes'] = {'%old': prior}
        self.assertFalse(d._claude_progress_holder_unique(self.state, holder, self.UUID))
        # Original older source metadata is superseded by the recovery receipt.
        prior.update(agentPid='11', agentStartedAt=40.0)
        self.assertTrue(d._claude_progress_holder_unique(self.state, holder, self.UUID))

    def test_missing_transcript_cannot_prepare(self):
        self.path.unlink()
        self.assertFalse(d._prepare_claude_replacement_progress(self.record, 1789140600.0))

    def test_uncertain_submit_is_never_replayed(self):
        self.prepare(); self.record['handoffStatus']='submitting'
        with patch.object(d, '_run_authorized_claude_action') as action:
            self.assertTrue(d._claude_prompt_and_message('%2', self.log, reservation=self.record,
                                                        state=self.state, inventory_source=lambda:self.inventory))
            action.assert_not_called()

    def test_health_keeps_a_completed_handoff_unresolved_until_real_progress(self):
        from health import assess
        self.prepare(); self.record.update(status='completed', completedAt=1789140601.0)
        self.state['updatedAt']=1789141000.0
        issues=assess(self.state,None,1789141000.0,1789141000.0)
        self.assertTrue(any(i['kind']=='continuation-unconfirmed' and i['owner']=='engineering' for i in issues))
        self.append(); self.assertTrue(self.confirm())
        self.assertFalse(assess(self.state,None,1789141000.0,1789141000.0))

    def test_post_checkpoint_output_without_sent_handoff_stays_pending_across_health_ticks(self):
        """Later output cannot prove delivery of a known-unsent handoff."""
        from health import assess
        self.assertTrue(d._prepare_claude_replacement_progress(self.record, 1789140600.0))
        self.record.update(
            status='completed-with-note', completedAt=1789140601.0,
            completionNote='handoff message failed after cutover', handoffPending=True,
        )
        self.append()
        # This is real, correctly bound output after the checkpoint, but the
        # persisted record has no evidence that the daemon sent its handoff.
        self.assertFalse(self.confirm())
        self.assertEqual('prepared', self.record['progressObservation']['status'])

        # Reload-equivalent durable data must retain the pending owner on later
        # health ticks; model output alone cannot establish handoff delivery.
        self.state = json.loads(json.dumps(self.state))
        self.record = self.state['claudeReplacementReservations']['one']
        for now in (1789141000.0, 1789141060.0):
            self.state['updatedAt'] = now
            issues = assess(self.state, None, now, now)
            issue = next(item for item in issues if item['kind'] == 'continuation-unconfirmed')
            self.assertEqual((self.UUID, None), (issue['sessionId'], issue['phase']))

        # Positive fixture control: a separately proven sent handoff admits the
        # same output. No live record is changed by this isolated test.
        self.record['handoffStatus'] = 'sent'
        self.assertTrue(self.confirm())

    def test_failed_precreate_receipt_is_not_an_unfinished_handoff(self):
        from health import assess
        self.prepare(); self.record.pop('handoffStatus'); self.record['status']='cleaned'
        self.state['updatedAt']=1789141000.0
        self.assertFalse(assess(self.state,None,1789141000.0,1789141000.0))
