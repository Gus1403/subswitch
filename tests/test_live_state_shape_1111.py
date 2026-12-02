"""A current Forge state shape survives loading when retired fields are pruned."""

import copy
import json
import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "daemon"))
import subswitchd  # noqa: E402


class LiveStateShapeTest(unittest.TestCase):
    def test_current_live_shape_loads_without_retired_allocation(self):
        fixture = json.loads((Path(__file__).parent / "fixtures" /
                              "live-state-shape-20261111.json").read_text())
        expected = copy.deepcopy(fixture)
        expected.pop("allocation")
        expected.pop("proactiveMoveReported")
        dead_counters = ("lane_shadow_would_bootstrap_migrate",
                         "lane_shadow_would_exchange", "lane_shadow_would_keepalive",
                         "lane_shadow_would_swap", "lane_swaps", "lane_migrations",
                         "lane_migrate_refused_live_home", "lane_store_quarantined",
                         "claude_handoff_recoveries", "claude_handoff_target_rejected",
                         "wall_move_cap_deferred", "proactive_move_shadow_would_act",
                         "claude_unmanaged_evacuations", "claude_evacuation_no_target",
                         "one_decision_agree", "one_decision_disagree",
                         "one_decision_disagree_move", "one_decision_disagree_switch_model",
                         "one_decision_disagree_stay", "one_decision_disagree_refuse")
        for counter in dead_counters:
            expected["operationalCounters"].pop(counter, None)
        for counter in ("codex_wall_lane", "codex_wall_dispatched",
                        "codex_wall_refused", "codex_wall_no_target"):
            expected["operationalCounters"][counter] = 0
        expected["limitsSeen"] = {}
        expected["claudeStuckSessions"] = {}
        expected["claudeStuckLateSessions"] = {}
        expected["claudeStuckTargetSince"] = {}
        expected["claudeStuckAlertedSessions"] = {}
        expected["operationalCounters"]["limitsSeenToday"] = 0
        expected["operationalCounters"]["limitsSeenMedianRecoverySeconds"] = None
        expected["operationalCounters"]["claude_autoupdater_homes_fixed"] = 0
        expected["operationalCounters"]["claude_stuck_over_3m_with_target_today"] = 0
        expected["operationalCounters"]["claude_stuck_no_target_minutes_today"] = 0
        expected["codexWallReceipts"] = {}

        loaded = subswitchd.merge_state(fixture)
        self.assertNotIn("allocation", loaded)
        for counter in dead_counters:
            self.assertNotIn(counter, loaded["operationalCounters"])
        for key, value in expected.items():
            self.assertEqual(json.dumps(value, sort_keys=True, separators=(",", ":")),
                             json.dumps(loaded[key], sort_keys=True, separators=(",", ":")), key)

        with tempfile.TemporaryDirectory() as root:
            state_path = Path(root) / "state.json"
            state_path.write_text(json.dumps(fixture))
            seen = []

            def tick(_config, state, *_args, **_kwargs):
                seen.append(copy.deepcopy(state))
                return {}

            config = {"claude": {"enabled": False},
                      "codex": {"enabled": False}, "notify": False}
            with patch.object(subswitchd, "STATE_PATH", state_path), \
                    patch.object(subswitchd, "LOG_PATH", Path(root) / "daemon.log"), \
                    patch.object(subswitchd, "ensure_config", return_value=config), \
                    patch.object(subswitchd, "tick", side_effect=tick), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(0, subswitchd.main(["--once"]))
            self.assertEqual(1, len(seen))
            self.assertNotIn("allocation", seen[0])
            for key, value in expected.items():
                self.assertEqual(json.dumps(value, sort_keys=True, separators=(",", ":")),
                                 json.dumps(seen[0][key], sort_keys=True, separators=(",", ":")), key)


if __name__ == "__main__":
    unittest.main()
