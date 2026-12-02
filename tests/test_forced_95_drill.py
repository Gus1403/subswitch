import importlib.util
import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location(
    "forced_95_drill", ROOT / "bin" / "forced_95_drill.py"
)
assert SPEC and SPEC.loader
DRILL = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = DRILL
SPEC.loader.exec_module(DRILL)


class Forced95DrillTests(unittest.TestCase):
    def snapshot(self):
        now = 1000.0
        return DRILL.policy.ProviderSnapshot(
            "codex",
            "/one",
            (
                DRILL.policy.AccountSnapshot(
                    "/one",
                    (
                        DRILL.policy.Window("five", 12.0, DRILL.policy.WindowKind.FIVE_HOUR),
                        DRILL.policy.Window("week", 34.0, DRILL.policy.WindowKind.WEEKLY),
                    ),
                    now,
                    probe_succeeded_at=now,
                    probe_allowed=True,
                ),
                DRILL.policy.AccountSnapshot(
                    "/two",
                    (
                        DRILL.policy.Window("five", 10.0, DRILL.policy.WindowKind.FIVE_HOUR),
                        DRILL.policy.Window("week", 20.0, DRILL.policy.WindowKind.WEEKLY),
                    ),
                    now,
                    probe_succeeded_at=now,
                    probe_allowed=True,
                ),
            ),
        )

    def test_boundary_replaces_only_active_five_hour_value(self):
        original = self.snapshot()
        forced = DRILL._force_boundary(original)
        self.assertEqual(12.0, original.accounts[0].windows[0].used_percent)
        self.assertEqual(95.0, forced.accounts[0].windows[0].used_percent)
        self.assertEqual(original.accounts[0].windows[1], forced.accounts[0].windows[1])
        self.assertEqual(original.accounts[1], forced.accounts[1])

    def test_forced_boundary_yields_real_switch_decision(self):
        decision = DRILL._switch_decision(
            self.snapshot(),
            {"thresholds": {"fiveHour": 95, "weekly": 95}, "harvest": {"enabled": False}},
            1000.0,
        )
        self.assertIsInstance(decision, DRILL.policy.SwitchDecision)
        self.assertEqual("/one", decision.from_account_id)
        self.assertEqual("/two", decision.to_account_id)


if __name__ == "__main__":
    unittest.main()
