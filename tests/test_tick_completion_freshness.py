"""Regression: health freshness is the completed tick, not its start."""

import json
import os
from unittest.mock import patch

from tests.test_subswitchd_unit import FakeSchedulerClock, SubswitchdTestCase
import health


class TickCompletionFreshnessTests(SubswitchdTestCase):
    def test_completed_slow_tick_is_fresh_at_its_completion(self):
        state = self.daemon.default_state()
        self.config_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.daemon.STATE_PATH.write_text(json.dumps(state), encoding="utf-8")
        clock = FakeSchedulerClock(1000.0, 100.0)

        def delayed_stuck_scan(*_args, **_kwargs):
            # This offline seam is after collection and before the final write.
            # 301 seconds distinguishes a start timestamp from completion.
            clock.advance(301.0)
            return []

        config = {
            "notify": False,
            "claude": {"enabled": False},
            "codex": {"enabled": False},
        }
        with patch.object(
            self.daemon, "evaluate_stuck_panes", side_effect=delayed_stuck_scan
        ):
            self.daemon.tick(
                config, state, True, self.log, clock=clock,
                notifications_enabled=False,
            )

        saved = json.loads(self.daemon.STATE_PATH.read_text(encoding="utf-8"))
        self.assertEqual(1301.0, saved["updatedAt"])
        issues = health.assess(
            saved, None, 1301.0, os.stat(self.daemon.STATE_PATH).st_mtime,
        )
        self.assertFalse(any(issue["kind"] == "tick-stale" for issue in issues))
