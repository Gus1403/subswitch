#!/usr/bin/env python3
"""Fold 39: semantic, bounded Claude wall-hit tombstone identities."""

import hashlib
import json

from tests.test_subswitchd_unit import SubswitchdTestCase


class ClaudeWallHitIdentityTests(SubswitchdTestCase):
    HOME = "/claude/one"
    OBSERVED_AT = 1_000.0
    TOMBSTONED_AT = 4_600.0
    BANNER = "You've hit your session limit · resets 2:30 PM (Mars/Olympus)"
    HELPER = "/usage-credits to finish what you're working on."

    def _capture(self, banner=None, prefix=""):
        return "%s%s\n%s%s\n❯\n" % (
            prefix,
            self.BANNER if banner is None else banner,
            prefix,
            self.HELPER,
        )

    def _fingerprint(self, banner=None, prefix="", history=100):
        return self.daemon.claude_limit_fingerprint(
            self._capture(banner, prefix), history, self.OBSERVED_AT,
        )

    def _record(self, state, banner=None, fingerprint=None, observed_at=None):
        self.daemon._record_claude_wall_hit_tombstone(
            state,
            self.HOME,
            {
                "wallStatus": self.BANNER if banner is None else banner,
                "fingerprint": fingerprint,
                "observedAt": (
                    self.OBSERVED_AT if observed_at is None else observed_at
                ),
            },
            self.TOMBSTONED_AT,
            "api-deadline",
        )

    def test_apostrophe_variants_share_semantic_identity_and_are_guarded(self):
        state = self.daemon.default_state()
        straight = self._fingerprint()
        curly_banner = self.BANNER.replace("You've", "You’ve")
        curly = self._fingerprint(curly_banner)

        self.assertEqual(straight, curly)
        self._record(state, fingerprint=straight)
        self.assertTrue(self.daemon._claude_wall_hit_is_tombstoned(
            state, self.HOME, curly_banner, curly, self.OBSERVED_AT,
        ))

    def test_tree_prefix_variants_share_semantic_identity_and_are_guarded(self):
        state = self.daemon.default_state()
        plain = self._fingerprint()
        prefixed = self._fingerprint(prefix="└ ")

        self.assertEqual(plain, prefixed)
        self._record(state, fingerprint=plain)
        self.assertTrue(self.daemon._claude_wall_hit_is_tombstoned(
            state, self.HOME, "╰ " + self.BANNER, prefixed, self.OBSERVED_AT,
        ))

    def test_observed_at_fallback_guards_later_fingerprinted_replay(self):
        state = self.daemon.default_state()
        self._record(state, fingerprint=None)

        self.assertTrue(self.daemon._claude_wall_hit_is_tombstoned(
            state,
            self.HOME,
            self.BANNER,
            self._fingerprint(),
            self.OBSERVED_AT,
        ))

    def test_observation_only_identity_consumes_later_scanner_fingerprint(self):
        state = self.daemon.default_state()
        self._record(state, fingerprint=None)
        later_fingerprint = self._fingerprint(history=101)

        self.assertTrue(self.daemon._claude_wall_hit_is_tombstoned(
            state,
            self.HOME,
            self.BANNER,
            later_fingerprint,
            self.TOMBSTONED_AT + 1.0,
        ))

    def test_hash_fields_are_framed_against_separator_collisions(self):
        first = self.daemon._claude_wall_hit_hash(
            "alpha\nbeta", "gamma", "same-fingerprint", self.OBSERVED_AT,
        )
        second = self.daemon._claude_wall_hit_hash(
            "alpha", "beta\ngamma", "same-fingerprint", self.OBSERVED_AT,
        )

        self.assertNotEqual(first, second)

    def test_sixty_fifth_tombstone_evicts_oldest_for_home(self):
        state = self.daemon.default_state()
        oldest_key = None
        for index in range(65):
            banner = "You've hit your session limit · resets %d:30 PM (UTC)" % index
            fingerprint = "fingerprint-%d" % index
            self.daemon._record_claude_wall_hit_tombstone(
                state,
                self.HOME,
                {
                    "wallStatus": banner,
                    "fingerprint": fingerprint,
                    "observedAt": float(index),
                },
                10_000.0 + index,
                "api-deadline",
            )
            if index == 0:
                oldest_key = self.daemon._claude_wall_hit_hash(
                    self.HOME, banner, fingerprint, float(index),
                )

        self.assertEqual(64, len(state["wallHitTombstones"]))
        self.assertNotIn(oldest_key, state["wallHitTombstones"])
        self.assertEqual(
            1,
            state["operationalCounters"]["wall_hit_tombstones_dropped"],
        )

    def test_fold38_tombstone_migrates_once_and_remains_a_guard(self):
        fingerprint = self._fingerprint()
        old_material = "%s\n%s\n%s" % (
            self.HOME,
            self.BANNER.lower(),
            "fingerprint:%s" % fingerprint,
        )
        old_key = hashlib.sha256(old_material.encode("utf-8")).hexdigest()
        legacy = self.daemon.default_state()
        legacy["wallHitTombstones"] = {
            old_key: {
                "tombstonedAt": self.TOMBSTONED_AT,
                "reason": "api-deadline",
            },
        }

        restored = self.daemon.merge_state(json.loads(json.dumps(legacy)))
        restored_again = self.daemon.merge_state(json.loads(json.dumps(restored)))

        self.assertEqual(restored, restored_again)
        self.assertTrue(all(
            isinstance(entry.get("consumed"), list)
            for entry in restored["wallHitTombstones"].values()
        ))
        self.assertTrue(self.daemon._claude_wall_hit_is_tombstoned(
            restored,
            self.HOME,
            self.BANNER,
            fingerprint,
            self.OBSERVED_AT,
        ))


if __name__ == "__main__":
    import unittest

    unittest.main()
