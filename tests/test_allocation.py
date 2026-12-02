"""Offline allocation contracts, real selectors, and both fetched tick consumers."""
import ast
import copy
import dataclasses
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'daemon'))
import allocation as a
import subswitchd as d
from policy import AccountSnapshot, ProviderSnapshot, Window, WindowKind


def windows(used=20, reset=9000):
    return [{'name': name, 'used_percent': used, 'resets_at': reset}
            for name in ('fiveHour', 'sevenDay', 'scoped:Fable')]




class CapacityTests(unittest.TestCase):
    def test_original_weight_and_complete_dimensions(self):
        self.assertEqual(64., a.capacity(windows(), 1000, 1000)['weight'])
        # A provider response with no five-hour window has complete weekly
        # capacity; losing either the weekly or active model cap still fails.
        weekly_only = windows(); weekly_only.pop(0)
        self.assertEqual({'sevenday', 'scoped:fable'}, set(
            a.capacity(weekly_only, 1000, 1000)['dimensions']))
        for missing in (1, 2):
            rows = windows(); rows.pop(missing)
            self.assertIsNone(a.capacity(rows, 1000, 1000))
        for value in (100, -1, float('nan'), float('inf'), True):
            for index in range(3):
                rows = windows(); rows[index]['used_percent'] = value
                self.assertIsNone(a.capacity(rows, 1000, 1000))

    def test_reset_requires_new_observation_and_all_windows(self):
        self.assertIsNone(a.capacity(windows(reset=1000), 900, 1000))
        self.assertIsNone(a.capacity(windows(reset=None), 1000, 1000))
        self.assertIsNotNone(a.capacity(windows(0, None), 1000, 1000))
        for at in (None, float('nan'), -201, 1001):
            self.assertIsNone(a.capacity(windows(), at, 1000))
        rows = windows(); rows[2]['used_percent'] = 100
        self.assertIsNone(a.capacity(rows, 1000, 1000))

    def test_harvest_is_bounded_and_never_overrides_five_hour(self):
        base = a.capacity(windows(), 1000, 1000)['weight']
        boosted = a.capacity(windows(reset=1001), 1000, 1000)['weight']
        self.assertLess(base, boosted)
        self.assertLess(boosted, 2 * base)
        rows = windows(reset=1001); rows[0]['used_percent'] = 100
        self.assertIsNone(a.capacity(rows, 1000, 1000))

    def test_harvest_horizon_prefers_usable_capacity_that_resets_sooner(self):
        """A reset inside the configured horizon is dispatch value, not a wall.

        Both candidates have the same 70% quota headroom.  The earlier reset
        should receive a higher smooth-round-robin weight, while a reset beyond
        the horizon remains the unboosted baseline.
        """
        sooner = a.capacity(
            windows(30, 1000 + 12 * 3600), 1000, 1000,
            harvest_horizon_seconds=48 * 3600,
        )
        later = a.capacity(
            windows(30, 1000 + 49 * 3600), 1000, 1000,
            harvest_horizon_seconds=48 * 3600,
        )
        self.assertIsNotNone(sooner)
        self.assertIsNotNone(later)
        self.assertGreater(sooner['weight'], later['weight'])
        self.assertEqual(49., later['weight'])

    def test_reset_bonus_still_yields_to_measured_burst_depletion(self):
        previous = a.capacity(
            windows(10, 1000 + 12 * 3600), 900, 900,
            harvest_horizon_seconds=48 * 3600,
        )
        burst = a.capacity(
            windows(20, 1000 + 12 * 3600), 1000, 1000, previous,
            harvest_horizon_seconds=48 * 3600,
        )
        steady = a.capacity(
            windows(20, 1000 + 12 * 3600), 1000, 1000,
            harvest_horizon_seconds=48 * 3600,
        )
        self.assertGreater(burst['depletionPerHour'], 0)
        self.assertLess(burst['weight'], steady['weight'])

    def test_measured_account_depletion_survives_repeat_ticks_and_resets(self):
        old = a.capacity(windows(10), 900, 900)
        fast = a.capacity(windows(20), 1000, 1000, old)
        normal = a.capacity(windows(20), 1000, 1000)
        self.assertEqual(360., fast['depletionPerHour'])
        self.assertEqual(normal['weight'] / 2, fast['weight'])
        self.assertEqual(fast, a.capacity(windows(20), 1000, 1000, fast))
        reset = a.capacity(windows(20, 10000), 1000, 1000, old)
        self.assertEqual(0., reset['depletionPerHour'])

    def test_requested_model_is_required(self):
        self.assertIsNone(a.capacity(windows(), 1000, 1000, model='Other'))










if __name__ == '__main__':
    unittest.main()
