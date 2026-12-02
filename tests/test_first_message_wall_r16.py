"""A first rejected turn may appear before Claude writes its exact transcript."""

from tests.test_weekly_wall_moves_1110 import ResumeHarness, UUID


class FirstMessageHistory(ResumeHarness):
    def test_missing_shared_transcript_waits_and_moves_on_next_scan(self):
        (self.target / "projects").symlink_to(self.source / "projects", target_is_directory=True)
        hit = self.hit(proactiveWalled=True, accountId="1", wallStatus="")
        self.transcript.unlink()
        state = self.walled_state()

        moved, calls = self.resume([hit], state, history_patched=False)
        self.assertEqual(([], []), (moved, calls))
        self.assertEqual("source-session-history-pending",
                         state["claudePanes"][hit["pane"]]["resumeDeferredReason"])
        self.assertFalse(any("wall move refused" in line for line in self.logged()))

        self.transcript.write_text("".join(self.lines))
        moved, calls = self.resume([hit], state, history_patched=False)
        self.assertEqual([("%2457", str(self.target), True)], calls)
        self.assertEqual(["%2457->%2457@" + str(self.target)], moved)
