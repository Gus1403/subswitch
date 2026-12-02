"""Coordinator closure wording must distinguish an owed turn from recovery."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'daemon'))
import subswitchd as d


class ClosureWords(unittest.TestCase):
    def test_closed_cut_is_not_reported_resolved(self):
        self.exercise(close=True)

    def test_active_incidents_never_close_at_any_age(self):
        self.exercise(close=False)

    def exercise(self, close):
        with tempfile.TemporaryDirectory() as tmp:
            feed = Path(tmp) / 'feed'
            state = d.default_state()
            records = [dict(provider=p, pane='%' + str(i), sessionId=p,
                            session='synthetic', wallCurrent=True, stuckSince=1,
                            wallFingerprint='cut', home=tmp)
                       for i, p in enumerate(('claude', 'codex'))]
            state['claudeStuckSessions']['claude'] = {'stuckAt': 1}
            with patch.dict(os.environ, SUBSWITCH_COORD_LOG=str(feed)), \
                 patch.object(d, '_coord_feed_reader_panes', return_value=set()), \
                 patch.object(d, '_coord_usable_homes', return_value=[]):
                for at in (3600, 7*3600, 13*3600):
                    d._write_coord_stuck_lines({}, state, records, at, Mock(), {})
                self.assertEqual(2, len(feed.read_text().splitlines()))
                self.assertNotIn('resolved', feed.read_text())
                self.assertNotIn('closed-turn', feed.read_text())
                if close:
                    d._write_coord_stuck_lines({}, state, [], 14*3600, Mock(), {})
                    lines = feed.read_text().splitlines()
                    self.assertEqual(4, len(lines))
                    self.assertIn('closed-turn-still-cut', lines[2])
                    self.assertIn('resolved', lines[3])
                    self.assertEqual(1, state['operationalCounters']['coord_stuck_resolved_lines_written'])
                    self.assertEqual({}, state['coordStuckReported'])
