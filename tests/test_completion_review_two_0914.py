"""Offline regressions for Linux completion review two."""
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from tests import test_automatic_claude_completion_0914 as automatic
from tests.test_claude_lanes import LaneFixture, InjectedCrash, HandoffStep, DIGESTS, oauth
import claude_lanes
import subswitchd as d


class StructuredClockTests(unittest.TestCase):
    def test_linux_birth_clock_and_exact_generation(self):
        evidence = automatic.NativeQuotaEvidenceTests().read([automatic.NativeQuotaEvidenceTests().event()])
        at = evidence['wallAt']
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / '77').mkdir()
            hit = dict(home='/source', sessionId=automatic.NativeQuotaEvidenceTests.UUID,
                       agentPid='77', agentStartedAt=10000)
            state = {'claudeLaneBindings': {'/source': dict(
                digest='source', accessTokenDigest='a'*64, credentialChangedAt=at-1000)}}
            def stat(ticks):
                (root / '77/stat').write_text('77 (claude worker) S ' + '0 '*18 + str(ticks))
            with patch.object(d, 'CLAUDE_PROC_ROOT', root), patch.object(d.os, 'sysconf', return_value=100):
                for ticks in (10000, 2000000000):
                    hit['agentStartedAt'] = ticks
                    stat(ticks)
                    for offset, expected in ((-10, True), (10, False)):
                        with self.subTest(ticks=ticks, offset=offset):
                            (root / 'stat').write_text('btime %s\n' % (at+offset-ticks/100))
                            self.assertEqual(expected, d._claude_structured_wall_current(hit, evidence, state, at+20))
                (root / 'stat').write_text('btime %s\n' % (at-10-ticks/100))
                stat(ticks+1)
                self.assertFalse(d._claude_structured_wall_current(hit, evidence, state, at+20))
                stat(ticks)
                with patch.object(d, '_linux_process_start_time', side_effect=[ticks, ticks+1]):
                    self.assertFalse(d._claude_structured_wall_current(hit, evidence, state, at+20))
                (root / 'stat').unlink()
                self.assertFalse(d._claude_structured_wall_current(hit, evidence, state, at+20))


class NonLaneBindingTests(LaneFixture):
    def test_configured_nonlane_binding_remains_proved_through_registry_and_late_sync(self):
        home = str(self.lanes[1])
        config = dict(homes=list(map(str,self.lanes)), lanes=[str(self.lanes[0])], laneMode='enforce')
        token = json.loads((self.lanes[1]/'.credentials.json').read_text())['claudeAiOauth']['accessToken']
        profile = dict(self.state['claudeLaneBindings'][home], accessTokenDigest=hashlib.sha256(token.encode()).hexdigest(), at=1000)
        self.state['claudeLaneVerifiedProfiles'] = {'2': profile}
        d.reconcile_claude_lane_registry(config, self.state, 1000)
        self.assertEqual(profile['digest'], self.state['claudeLaneBindings'].get(home, {}).get('digest'))
        self.assertEqual('home', self.state['claudeLaneAccounts'][profile['digest']]['location'])
        self.state['claudeLaneBindings'].pop(home)
        d._sync_claude_lane_bindings(config, self.state, {'accounts':[{'number':2}]}, 1001)
        self.assertEqual(profile['digest'], self.state['claudeLaneBindings'].get(home, {}).get('digest'))
        self.assertEqual('home', self.state['claudeLaneAccounts'][profile['digest']]['location'])


class ReservationRetentionTests(unittest.TestCase):
    def test_unresolved_delivery_cap_is_fail_closed_even_after_age_limit(self):
        statuses = ('reserved', 'sent', 'send-failed', 'delivery-unconfirmed')
        entries = {str(i): dict(home='/source', status=statuses[i % len(statuses)],
                               handoffOperationId='op-'+str(i), reservedAt=1)
                   for i in range(d.CLAUDE_NUDGE_RESERVATIONS_PER_HOME)}
        state = {'claudeNudgeReservations': entries}
        d._prune_claude_nudge_reservations(state, 2*d.CLAUDE_NUDGE_RESERVATION_SECONDS)
        self.assertEqual(d.CLAUDE_NUDGE_RESERVATIONS_PER_HOME, len(entries))
        self.assertFalse(d._make_room_for_nudge_reservation(state, '/source'))
        entries['1']['progressObservedAt'] = 100
        self.assertTrue(d._make_room_for_nudge_reservation(state, '/source'))
        self.assertNotIn('1', entries)
