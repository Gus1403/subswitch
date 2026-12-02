"""A new exact-session wall cannot inherit another conversation's tombstone."""
from pathlib import Path
from unittest.mock import patch
from tests.test_subswitchd_unit import SubswitchdTestCase


class TombstoneReceiptTests(SubswitchdTestCase):
    UUID='123e4567-79e7-4422-8d35-53bd67df62bf'

    def fixture(self):
        d=self.daemon
        cap=(Path(__file__).parent/'fixtures/claude-fable-plan-wall-0911.txt').read_text()
        wall=d._claude_wall_match(cap);fp=d.claude_limit_fingerprint(cap,0,300.0)
        home=str(Path(self.tempdir.name)/'home');Path(home).mkdir()
        state=d.default_state();key=d._claude_wall_hit_hash(home,wall.banner)
        state['wallHitTombstones'][key]={'tombstonedAt':100.0,'reason':'pane-truth',
            'consumed':[{'fingerprint':fp,'observedAt':90.0}]}
        return state,home,cap,wall,fp

    def test_new_exact_receipt_unblocks_same_banner_but_old_and_future_do_not(self):
        d=self.daemon;state,home,cap,wall,fp=self.fixture()
        for stamp,blocked in [(200.0,False),(90.0,True),(400.0,True),(None,True)]:
            self.assertEqual(blocked,d._claude_wall_hit_is_tombstoned(
                state,home,wall.banner,fp,300.0,transcript_wall_at=stamp))

    def test_scanner_and_policy_preserve_new_session_wall_after_old_tombstone(self):
        d=self.daemon;state,home,cap,wall,fp=self.fixture()
        evidence={'wallAt':200.0,'wallKind':'fable','wallStatus':wall.banner,
                  'wallModel':'<synthetic>','progress':False}
        line='%1\t77\tclaude\t0\twork\t0\t/tmp\t@1\tclaude\t$1\n'
        def command(argv,**kw):
            return (0,line,'') if argv[1]=='list-panes' else (0,cap,'')
        with patch.object(d,'run_command',side_effect=command), \
             patch.object(d,'_pane_claude_info',return_value={'home':home,'claudePid':'77','pids':['77']}), \
             patch.object(d,'claude_live_uuid',return_value=('argv',self.UUID)), \
             patch.object(d,'_claude_process_birth',return_value=100.0), \
             patch.object(d,'_proc_start_epoch',return_value=100.0), \
             patch.object(d,'_claude_exact_transcript',return_value=Path('/tmp/exact.jsonl')), \
             patch.object(d,'_claude_jsonl_tail_evidence',return_value=evidence), \
             patch.object(d,'refresh_forge_registry'):
            hits=[]
            for now in [300.0,301.0,302.0]:
                hits=d.scan_claude_panes(state,now,self.log,inventory_source=lambda:{},config={'homes':[home]})
        self.assertTrue(hits)
        self.assertEqual(self.UUID,hits[0]['sessionId'])
        snapshot=d.ProviderSnapshot('claude','1',(d.AccountSnapshot('1',(),302.0),))
        d.apply_claude_wall_hits(snapshot,hits,{'homes':[home]},state,302.0,clear_expired=False)
        self.assertEqual(self.UUID,state['claudePanes']['%1']['wallRecoveryObligation']['sessionId'])
