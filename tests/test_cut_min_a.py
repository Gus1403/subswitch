"""Old cuts cannot accuse a newly started holder's home."""
from test_account_state_decides_1110 import AccountStateDecides, snapshot, weekly, NOW


class OldCut(AccountStateDecides):
    def test_cut_age_and_usage_matrix(self):
        for old in (True, False):
            for fresh in (True, False):
                with self.subTest(old=old, fresh=fresh):
                    cut = NOW - (400 if old else 100)
                    hit = self.hit(screenCapture=weekly.POST_MOVE, accountId="1",
                                   fingerprint="cut", wallKind="usage", scannedAt=NOW,
                                   agentStartEpoch=NOW - 200, transcriptStuckAt=cut,
                                   transcriptRejection={"at": cut})
                    kept, state = self.decide([hit], [], snapshot(
                        observed=NOW - (60 if fresh else 86400)))
                    self.assertEqual(not old, bool(kept))
                    if old and fresh:
                        self.assertEqual(1, state["operationalCounters"][
                            "claude_wall_decisions_structured"])
                        self.assertTrue(any("dismissed by account state" in x for x in self.logged()))
        # r23: a real exhausted home still needs evacuation despite an older cut.
        hit.update(agentStartEpoch=NOW - 200, transcriptStuckAt=NOW - 400,
                   transcriptRejection={"at": NOW - 400})
        kept, _ = self.decide([hit], [], snapshot(week=100))
        self.assertEqual(1, len(kept))
        # Unknown birth and a rejection at birth retain today's attribution.
        for birth, cut in ((None, NOW - 400), (NOW - 200, NOW - 200)):
            hit.update(agentStartEpoch=birth, transcriptStuckAt=cut,
                       transcriptRejection={"at": cut})
            kept, _ = self.decide([hit], [], snapshot())
            self.assertEqual(1, len(kept))

    def test_old_cut_inventory_needs_exhaustion(self):
        cut = NOW - 400
        entry = self.pane(rejected_at=cut, epoch=NOW - 200, transcriptStuckAt=cut)
        kept, _ = self.decide([], [entry], snapshot(observed=NOW - 86400))
        self.assertEqual([], kept)
        kept, _ = self.decide([], [entry], snapshot(week=100))
        self.assertEqual(1, len(kept))
