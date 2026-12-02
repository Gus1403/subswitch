"""Verified account reads publish the contract used by the sleeping-session consumer."""
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'daemon'))
import subswitchd as d
NOW=1800000000.
HOME='/fixture/claude'
DIGEST='a'*64


def consumer_allows(state,home,now):
    # lifecycle_host._subswitch_home_health admission rule, copied for offline replay.
    provider=state['providers']['claude']; bindings=state['claudeLaneBindings']
    active=lambda x: isinstance(x,dict) and (not isinstance(x.get('resetAt'),(int,float)) or x['resetAt']>now)
    walls={h:x for h,x in provider['walled'].items() if active(x)}
    digests={x.get('accountDigest') for x in walls.values() if x.get('accountDigest')}
    emails={bindings[h]['email'] for h in walls if h in bindings and bindings[h].get('email')}
    slots={str(slot) for slot,x in provider['exhausted'].items() if active(x)}
    identity=bindings.get(home)
    return not (home in walls or identity and (identity.get('digest') in digests or identity.get('email') in emails or str(identity.get('slot')) in slots))


class ReadLatch(unittest.TestCase):
    def setUp(self):
        self.state=d.default_state(); self.config={'homes':[HOME]}
        self.binding=dict(digest=DIGEST,slot=1,email='synthetic@example.test',organizationUuid='org-fixture',accessTokenDigest='b'*64)
        self.state['claudeLaneBindings']={HOME:self.binding}

    def reconcile(self,week=100,five=20,scoped=20,observed=NOW-1,at=NOW,reset=NOW+3600,verified=True):
        account=d.AccountSnapshot('1',(d.Window('fivehour',five,d.WindowKind.FIVE_HOUR,reset),d.Window('sevenday',week,d.WindowKind.WEEKLY,reset),d.Window('scoped:fable',scoped,d.WindowKind.WEEKLY,reset)),observed_at=observed,probe_succeeded_at=observed,probe_started_at=observed-.5,credential_usable=True)
        if verified:
            d._probe_ledger(self.state,'claude')['1']=dict(observed_at=observed,source='direct',direct_reason='success',cache_identity=d._identity_digest(d._claude_usage_identity(self.binding['organizationUuid'],self.binding['email'])))
        with patch.object(d,'_request_claude_keepalive_refresh'):
            d._reconcile_claude_wall_latches(d.ProviderSnapshot('claude','1',(account,)),self.state,at,Mock(),config=self.config)

    def test_full_account_windows_publish_both_latches(self):
        for week,five in ((100,20),(20,100)):
            self.setUp(); self.reconcile(week=week,five=five)
            self.assertFalse(consumer_allows(self.state,HOME,NOW))
            for kind,key in (('walled',HOME),('exhausted','1')):
                self.assertEqual(DIGEST,self.state['providers']['claude'][kind][key]['accountDigest'])
            self.assertEqual({},self.state['incidents'])
        # A new successful read can move exhaustion to the other account window.
        self.setUp(); self.reconcile()
        self.reconcile(week=20,five=100,observed=NOW+2,at=NOW+3)
        self.assertFalse(consumer_allows(self.state,HOME,NOW+3))
        self.assertEqual('session',self.state['providers']['claude']['walled'][HOME]['wallKind'])

    def test_new_verified_headroom_and_reset_clear(self):
        for reset in (False,True):
            self.setUp(); self.reconcile()
            self.assertFalse(consumer_allows(self.state,HOME,NOW))
            # Policy rebuilds this compact mirror on every evaluation.
            wall = self.state['providers']['claude']['walled'][HOME]
            self.state['providers']['claude']['exhausted']['1'] = {
                k: wall[k] for k in ('observedAt','reason','wallKind','resetAt')}
            if reset: self.reconcile(at=NOW+3600)
            else: self.reconcile(week=20,observed=NOW+2,at=NOW+3)
            self.assertTrue(consumer_allows(self.state,HOME,NOW+3600 if reset else NOW+3))
            self.assertNotIn(HOME,self.state['providers']['claude']['walled'])
            self.assertNotIn('1',self.state['providers']['claude']['exhausted'])

    def test_scoped_or_unverified_reads_do_not_latch(self):
        for kwargs in (dict(week=20,scoped=100),dict(verified=False),dict(observed=NOW-86400),dict(observed=NOW+1),dict(reset=NOW-1)):
            self.setUp(); self.reconcile(**kwargs)
            self.assertTrue(consumer_allows(self.state,HOME,NOW))
