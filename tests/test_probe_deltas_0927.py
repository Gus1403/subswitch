import json
from pathlib import Path
import tempfile
import unittest

from daemon import probe_deltas


class ProbeDeltaTests(unittest.TestCase):
    def test_hour_day_deltas_and_corrupt_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'samples.json'
            first = {'http_429': 2, 'http_429_by_kind': {'direct': 2},
                     'probes_direct': 5, 'probes_skipped_budget': 1}
            now = {'http_429': 9, 'http_429_by_kind': {'direct': 6, 'telemetry': 3},
                   'probes_direct': 20, 'probes_skipped_budget': 4}
            self.assertIn('probe_sample_span_1h_seconds=0',
                          probe_deltas.update(path, first, 1000))
            probe_deltas.update(path, first, 1000 + 23 * 3600)
            line = probe_deltas.update(path, now, 1000 + 25 * 3600)
            self.assertIn('http_429_delta_1h=7', line)
            self.assertIn('http_429_delta_24h=7', line)
            self.assertIn('http_429_by_kind_delta_1h=direct:4,telemetry:3', line)
            self.assertIn('probes_direct_delta_1h=15', line)
            self.assertIn('probes_skipped_budget_delta_24h=3', line)
            self.assertTrue(all(x['at'] >= 1000 + 25 * 3600 - 48 * 3600
                                for x in json.loads(path.read_text())))
            path.write_text('broken')
            self.assertIn('http_429_delta_1h=0', probe_deltas.update(path, now, 1000 + 26 * 3600))

    def test_history_is_bounded_by_age_and_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'samples.json'
            path.write_text(json.dumps([{'at': minute * 60,
                                         'counters': {'http_429': minute}}
                                        for minute in range(0, 3 * 24 * 60)]))
            probe_deltas.update(path, {'http_429': 3 * 24 * 60}, 3 * 24 * 3600)
            rows = json.loads(path.read_text())
            self.assertLessEqual(len(rows), probe_deltas.MAX_SAMPLES)
            self.assertGreaterEqual(rows[0]['at'], 24 * 3600)

    def test_counter_reset_counts_new_activity(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'samples.json'
            probe_deltas.update(path, {'http_429': 10,
                                       'http_429_by_kind': {'direct': 10}}, 1000)
            probe_deltas.update(path, {'http_429': 12,
                                       'http_429_by_kind': {'direct': 12}}, 1100)
            line = probe_deltas.update(path, {'http_429': 3,
                                               'http_429_by_kind': {'direct': 3}}, 1200)
            self.assertIn('http_429_delta_1h=5', line)
            self.assertIn('http_429_by_kind_delta_1h=direct:5', line)


if __name__ == '__main__':
    unittest.main()
